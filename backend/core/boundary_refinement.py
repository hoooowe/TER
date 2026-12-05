"""Find visual boundaries worth verifying with the dual coder."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Sequence
from typing import Optional

from PIL import Image


def _centered_pixels(path: str) -> Optional[list[float]]:
    try:
        with Image.open(path) as image:
            pixels = image.convert("L").resize((32, 18)).tobytes()
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    mean = sum(pixels) / len(pixels)
    return [pixel - mean for pixel in pixels]


def _distance(a: list[float], b: list[float]) -> float:
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def propose_boundary(
    candidates: Sequence[tuple[float, str]],
    start: float,
    end: float,
    *,
    allowed_boundaries: Optional[Sequence[float]],
    side_frame_count: int,
    min_side_seconds: float = 1.0,
    min_score: float = 8.0,
) -> Optional[float]:
    """Prefer persistent visual change over within-side motion and brightness shifts.

    Compare the two closest usable frames on each side. Score the weakest
    cross-boundary difference minus the strongest same-side difference.
    """
    if allowed_boundaries is not None and not allowed_boundaries:
        return None

    required_frames = max(2, side_frame_count)
    times: list[float] = []
    frames: list[list[float]] = []
    for timestamp, path in candidates:
        if start <= timestamp <= end:
            pixels = _centered_pixels(path)
            if pixels is not None:
                times.append(timestamp)
                frames.append(pixels)
    if len(times) < 2 * required_frames:
        return None

    boundaries = allowed_boundaries
    if boundaries is None:
        boundaries = [(a + b) / 2 for a, b in zip(times, times[1:])]

    midpoint = (start + end) / 2
    best_boundary = None
    best_key = None
    for boundary in boundaries:
        if not start + min_side_seconds <= boundary <= end - min_side_seconds:
            continue
        index = bisect_left(times, boundary)
        if index < required_frames or len(times) - index < required_frames:
            continue

        left = frames[index - 2:index]
        right = frames[index:index + 2]
        between = min(_distance(a, b) for a in left for b in right)
        within = max(_distance(*left), _distance(*right))
        score = between - within
        key = (score, -abs(boundary - midpoint), -boundary)
        if score >= min_score and (best_key is None or key > best_key):
            best_key = key
            best_boundary = boundary
    return best_boundary
