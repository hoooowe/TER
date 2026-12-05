"""
多模态教学双维编码客户端（OpenAI Chat Completions 兼容）。

模型、地址、密钥和请求参数由 .env 中的 VL_* 配置决定。
输入：视频抽帧（base64 image_url）+ 转写文本 + 编码手册提示词
输出：行为编码 + 可观察情绪编码 + 依据 + 置信度（JSON）
"""

from __future__ import annotations

import base64
import json
import logging
import os
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Mapping, Optional

from core import aliyun_config as acfg
from core.boundary_refinement import propose_boundary
from core.coding_framework import build_coding_prompt, normalize_codes, parse_vl_json

logger = logging.getLogger(__name__)


class AliyunVLError(RuntimeError):
    pass


def _require_key() -> str:
    if not acfg.has_vl_api_key():
        raise AliyunVLError(
            "缺少多模态模型密钥 VL_API_KEY。"
            "请在 backend/.env 或环境变量中设置后重启服务。"
        )
    return acfg.VL_API_KEY


def plan_frame_count(duration: float) -> int:
    """
    高精度 8 帧方案（按时长自适应）：
    ≤3s → 4 帧；3～8s → 8 帧；>8s → 12 帧。
    可用 n_frames 显式覆盖。
    """
    d = float(duration or 0)
    if d <= 3.0:
        return 4
    if d <= 8.0:
        return 8
    return 12


def _grab_frame(video_path: str, t: float, out_path: str) -> bool:
    import subprocess

    cmd = [
        "ffmpeg", "-y",
        "-ss", f"{t:.3f}",
        "-i", video_path,
        "-frames:v", "1",
        "-q:v", "3",
        "-vf", "scale='min(720,iw)':-2",
        out_path,
    ]
    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        return (
            result.returncode == 0
            and os.path.isfile(out_path)
            and os.path.getsize(out_path) > 0
        )
    except Exception as e:
        logger.warning("frame extract failed at t=%.2f: %s", t, e)
        return False


def _frame_diff_score(path_a: str, path_b: str) -> float:
    """两帧差异分（越大表示动作/表情变化越大）。失败返回 0。"""
    try:
        from PIL import Image, ImageChops, ImageStat

        with Image.open(path_a) as image_a, Image.open(path_b) as image_b:
            a = image_a.convert("L").resize((64, 36))
            b = image_b.convert("L").resize((64, 36))
        diff = ImageChops.difference(a, b)
        return float(ImageStat.Stat(diff).mean[0])
    except Exception:
        return 0.0


def _extract_candidates(
    video_path: str,
    start: float,
    end: float,
    target_count: int,
    out_dir: str,
) -> List[tuple[float, str]]:
    duration = end - start
    if duration <= 0:
        return []

    cand_n = min(24, max(target_count * 2, target_count + 4))
    candidates: List[tuple[float, str]] = []
    for i in range(cand_n):
        t = start + duration * (i + 0.5) / cand_n
        out_path = os.path.join(out_dir, f"c{i:02d}_{int(t * 1000)}.jpg")
        if _grab_frame(video_path, t, out_path):
            candidates.append((t, out_path))
    return candidates


def _select_frame_paths(candidates: List[tuple[float, str]], n: int) -> List[str]:
    """按时间返回首尾、帧差峰值与均匀补齐后的关键帧。"""
    if len(candidates) <= n:
        return [path for _, path in candidates]

    # 与前一候选帧的差异 → 动作/表情变化峰值
    diffs = [0.0]
    for i in range(1, len(candidates)):
        diffs.append(_frame_diff_score(candidates[i - 1][1], candidates[i][1]))

    picked_idx = {0, len(candidates) - 1}  # 必含首、尾

    # 峰值（按 diff 从大到小，且与已选保持最小间隔）
    ranked = sorted(range(1, len(candidates) - 1), key=lambda i: diffs[i], reverse=True)
    min_gap = max(1, len(candidates) // (n * 2))
    for i in ranked:
        if len(picked_idx) >= n:
            break
        if any(abs(i - j) < min_gap for j in picked_idx):
            continue
        picked_idx.add(i)

    # 均匀补齐到 n
    if len(picked_idx) < n:
        step = (len(candidates) - 1) / max(1, n - 1)
        for k in range(n):
            idx = int(round(k * step))
            idx = max(0, min(len(candidates) - 1, idx))
            if len(picked_idx) >= n:
                break
            picked_idx.add(idx)

    return [candidates[i][1] for i in sorted(picked_idx)[:n]]


def extract_keyframes(
    video_path: str,
    start: float,
    end: float,
    n_frames: Optional[int] = None,
    out_dir: Optional[str] = None,
) -> List[str]:
    """抽取按时间排序的 JPEG 关键帧，返回文件由调用方清理。"""
    if end <= start:
        return []
    if out_dir is None:
        out_dir = tempfile.mkdtemp(prefix="dual_frames_")
    os.makedirs(out_dir, exist_ok=True)

    n = max(2, min(16, int(n_frames) if n_frames else plan_frame_count(end - start)))
    candidates = _extract_candidates(video_path, start, end, n, out_dir)
    paths = _select_frame_paths(candidates, n)

    # 清理未选中的候选文件，减小临时目录
    keep = set(paths)
    for _, p in candidates:
        if p not in keep:
            try:
                os.remove(p)
            except OSError:
                pass

    logger.debug(
        "keyframes %s [%.2f-%.2f]: n=%s from %s candidates",
        video_path, start, end, len(paths), len(candidates),
    )
    return paths


def image_to_base64_url(path: str) -> str:
    with open(path, "rb") as f:
        data = f.read()
    return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")


def call_qwen_vl(
    prompt: str,
    image_paths: Optional[List[str]] = None,
    temperature: Optional[float] = None,
    max_tokens: Optional[int] = None,
) -> str:
    """调用配置中的多模态模型；保留函数名以兼容现有调用方。"""
    api_key = _require_key()
    content: List[Dict[str, Any]] = []
    for p in image_paths or []:
        if os.path.isfile(p):
            content.append({"type": "image_url", "image_url": {"url": image_to_base64_url(p)}})
    content.append({"type": "text", "text": prompt})

    payload = {
        "model": acfg.VL_MODEL,
        "messages": [{"role": "user", "content": content}],
        "max_tokens": max_tokens if max_tokens is not None else acfg.VL_MAX_TOKENS,
        "stream": False,
    }
    resolved_temperature = temperature if temperature is not None else acfg.VL_TEMPERATURE
    if resolved_temperature is not None:
        payload["temperature"] = resolved_temperature
    if acfg.VL_MODALITIES:
        payload["modalities"] = acfg.VL_MODALITIES
    if acfg.VL_THINKING:
        if acfg.VL_PROVIDER == "aliyun" and acfg.VL_MODEL == "deepseek-v4.1-flash":
            payload["enable_thinking"] = acfg.VL_THINKING == "enabled"
        else:
            payload["thinking"] = {"type": acfg.VL_THINKING}
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    url = acfg.vl_chat_completions_url()
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    last_err: Optional[Exception] = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                url,
                data=body,
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=acfg.VL_TIMEOUT_SEC) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            choices = data.get("choices") or []
            if not choices:
                raise AliyunVLError(f"模型返回为空: {str(data)[:300]}")
            if choices[0].get("finish_reason") == "length":
                raise AliyunVLError(
                    "模型输出达到 token 上限，无法确认编码结果完整。"
                    "请增大 VL_MAX_TOKENS，或在支持时配置 VL_THINKING=disabled。"
                )
            message = choices[0].get("message") or {}
            text = message.get("content") or ""
            if isinstance(text, list):
                text = "".join(
                    (part.get("text") or "") if isinstance(part, dict) else str(part)
                    for part in text
                )
            if not text.strip():
                raise AliyunVLError("模型未返回最终文本 content，请检查思考模式和 VL_MAX_TOKENS")
            return text.strip()
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="ignore")[:400]
            except Exception:
                pass
            if e.code == 429 or e.code >= 500:
                last_err = AliyunVLError(f"HTTP {e.code}: {err_body}")
                time.sleep(1.5 * (attempt + 1))
                continue
            raise AliyunVLError(f"多模态模型调用失败 HTTP {e.code}: {err_body}") from e
        except urllib.error.URLError as e:
            last_err = e
            time.sleep(1.5 * (attempt + 1))
        except AliyunVLError:
            raise
        except Exception as e:
            raise AliyunVLError(f"多模态模型调用异常: {e}") from e
    raise AliyunVLError(f"多模态模型重试后仍失败: {last_err}")


def code_segment(
    video_path: str,
    start: float,
    end: float,
    text: str,
    *,
    context_prev: str = "",
    context_next: str = "",
    n_frames: Optional[int] = None,
) -> Dict[str, Any]:
    """对单个编码单元调用配置中的多模态模型，返回规范化双维编码。"""
    # 高精度：默认按时长自适应 4/8/12 帧；n_frames 可强制覆盖
    if n_frames is None:
        n_frames = _frame_budget(end - start)
    with tempfile.TemporaryDirectory(prefix="dual_frames_") as out_dir:
        frame_paths = extract_keyframes(video_path, start, end, n_frames, out_dir)
        return _code_with_frames(text, context_prev, context_next, frame_paths)


def _frame_budget(duration: float) -> int:
    if acfg.DUAL_FRAMES_MODE == "fixed" and acfg.DUAL_FRAMES_PER_UNIT:
        return max(2, min(16, acfg.DUAL_FRAMES_PER_UNIT))
    return plan_frame_count(duration)


def _needs_boundary_review(coded: Dict[str, Any]) -> bool:
    return (
        coded["needs_review"]
        or coded["confidence"] < acfg.DUAL_CONFIDENCE_THRESHOLD
        or coded["emotion_code"] == "X0"
    )


def code_event(
    video_path: str,
    start: float,
    end: float,
    text: str,
    *,
    context_prev: str = "",
    context_next: str = "",
    split_texts: Optional[Mapping[float, tuple[str, str]]] = None,
) -> List[tuple[float, float, str, Dict[str, Any]]]:
    """在单个事件的图像预算内确认边界，返回父单元或两个子单元。"""
    budget = _frame_budget(end - start)
    if not acfg.DUAL_BOUNDARY_REFINEMENT or budget < 8 or split_texts == {}:
        coded = code_segment(
            video_path, start, end, text, context_prev=context_prev, context_next=context_next,
        )
        return [(start, end, text, coded)]

    side_count = budget // 4
    with tempfile.TemporaryDirectory(prefix="dual_frames_") as out_dir:
        candidates = _extract_candidates(video_path, start, end, budget, out_dir)
        boundary = propose_boundary(
            candidates, start, end,
            allowed_boundaries=None if split_texts is None else tuple(split_texts),
            side_frame_count=side_count,
        )
        parent_count = budget if boundary is None else budget - 2 * side_count
        parent = _code_with_frames(
            text, context_prev, context_next, _select_frame_paths(candidates, parent_count),
        )
        original = [(start, end, text, parent)]
        if boundary is None or not _needs_boundary_review(parent):
            return original

        left_text, right_text = ("", "") if split_texts is None else split_texts[boundary]
        left_frames = [frame for frame in candidates if frame[0] < boundary]
        right_frames = [frame for frame in candidates if frame[0] >= boundary]
        left = _code_with_frames(
            left_text, context_prev, right_text or context_next,
            _select_frame_paths(left_frames, side_count),
        )
        right = _code_with_frames(
            right_text, left_text or context_prev, context_next,
            _select_frame_paths(right_frames, side_count),
        )
        if _needs_boundary_review(left) or _needs_boundary_review(right):
            return original
        if (left["behavior_code"], left["emotion_code"]) == (
            right["behavior_code"], right["emotion_code"],
        ):
            return original
        return [(start, boundary, left_text, left), (boundary, end, right_text, right)]


def _code_with_frames(
    text: str,
    context_prev: str,
    context_next: str,
    frame_paths: List[str],
) -> Dict[str, Any]:
    prompt = build_coding_prompt(
        text=text,
        context_prev=context_prev,
        context_next=context_next,
        has_visual=bool(frame_paths),
    )

    try:
        raw = call_qwen_vl(prompt, image_paths=frame_paths)
    except AliyunVLError as e:
        logger.error("VL coding failed: %s", e)
        return normalize_codes(
            "B1",
            "X0",
            behavior_reason="多模态调用失败，默认不可观测",
            emotion_evidence=str(e),
            confidence=0.0,
            needs_review=True,
        )

    parsed = parse_vl_json(raw)
    if not parsed:
        logger.warning("VL JSON parse failed, raw=%.200s", raw)
        return normalize_codes(
            "B1",
            "X0",
            behavior_reason="模型输出无法解析",
            emotion_evidence=(raw or "")[:200],
            confidence=0.0,
            needs_review=True,
        )

    return normalize_codes(
        behavior_code=str(parsed.get("behavior_code") or ""),
        emotion_code=str(parsed.get("emotion_code") or ""),
        behavior_reason=str(parsed.get("behavior_reason") or ""),
        emotion_evidence=str(parsed.get("emotion_evidence") or ""),
        confidence=parsed.get("confidence"),
        needs_review=parsed.get("needs_review"),
        confidence_threshold=acfg.DUAL_CONFIDENCE_THRESHOLD,
    )
