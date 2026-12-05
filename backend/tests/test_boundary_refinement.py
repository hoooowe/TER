"""Regression tests and an equal-frame comparison using synthetic images."""

import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from core import aliyun_vl, dual_coder
from core.coding_framework import normalize_codes


LEFT_TEXT = "先讲解。"
RIGHT_TEXT = "再演示。"
PARENT_TEXT = LEFT_TEXT + RIGHT_TEXT
LEFT_CODE = normalize_codes("B1", "U1", confidence=0.96)
RIGHT_CODE = normalize_codes("B1", "E2", confidence=0.96)
PARENT_CODE = normalize_codes("B1", "U1", confidence=0.45, needs_review=True)


def synthetic_candidates(_video_path, start, end, target_count, out_dir, *, scene="change"):
    count = min(24, max(target_count * 2, target_count + 4))
    candidates = []
    for index in range(count):
        is_second_half = index >= count // 2
        horizontal = (scene == "change" and is_second_half) or (
            scene == "transient" and index == count // 2
        )
        brightness = 40 if scene == "brightness" and is_second_half else 0
        rectangle = (0, 0, 64, 18) if horizontal else (0, 0, 32, 36)
        frame_path = str(Path(out_dir) / f"{index:02}.jpg")
        with Image.new("L", (64, 36), 35 + brightness) as frame:
            frame.paste(175 + brightness, rectangle)
            frame.save(frame_path, quality=95)
        timestamp = start + (end - start) * (index + 0.5) / count
        candidates.append((timestamp, frame_path))
    return candidates


def simulated_model(_text, _context_prev, _context_next, frame_paths):
    """Classify the synthetic cue, requesting review when both cues are present."""
    horizontal = set()
    for path in frame_paths:
        with Image.open(path) as frame:
            horizontal.add(frame.getpixel((56, 4)) > frame.getpixel((8, 30)))
    if horizontal == {False}:
        return LEFT_CODE.copy()
    if horizontal == {True}:
        return RIGHT_CODE.copy()
    return PARENT_CODE.copy()


def frame_counts(model):
    return [len(call.args[3]) for call in model.call_args_list]


class BoundaryRefinementTests(unittest.TestCase):
    def setUp(self):
        config = patch.multiple(
            aliyun_vl.acfg,
            DUAL_BOUNDARY_REFINEMENT=True,
            DUAL_FRAMES_MODE="adaptive",
            DUAL_FRAMES_PER_UNIT=8,
            DUAL_CONFIDENCE_THRESHOLD=0.7,
            DUAL_MAX_UNIT_SEC=12.0,
            DUAL_MIN_UNIT_SEC=0.8,
            DUAL_MERGE_GAP_SEC=0.45,
        )
        config.start()
        self.addCleanup(config.stop)

    def code_speech(self, **kwargs):
        kwargs.setdefault("split_texts", {3.0: (LEFT_TEXT, RIGHT_TEXT)})
        return aliyun_vl.code_event("synthetic.mp4", 0.0, 6.0, PARENT_TEXT, **kwargs)

    def test_equal_budget_pipeline_recovers_synthetic_boundary(self):
        sentences = [
            {"start": 0.0, "end": 2.9, "text": LEFT_TEXT},
            {"start": 3.1, "end": 6.0, "text": RIGHT_TEXT},
        ]
        with (
            patch.object(aliyun_vl, "_extract_candidates", side_effect=synthetic_candidates) as decode,
            patch.object(aliyun_vl, "_code_with_frames", side_effect=simulated_model) as model,
        ):
            with patch.object(aliyun_vl.acfg, "DUAL_BOUNDARY_REFINEMENT", False):
                baseline = dual_coder.run_dual_coding_pipeline(
                    "synthetic.mp4", total_duration=6.0, sentences=sentences,
                )
            self.assertEqual(frame_counts(model), [8])
            decode.assert_called_once()
            decode.reset_mock()
            model.reset_mock()
            emitted = []
            refined = dual_coder.run_dual_coding_pipeline(
                "synthetic.mp4", total_duration=6.0, sentences=sentences,
                unit_cb=lambda unit: emitted.append((unit.index, unit.end_time)),
            )
            self.assertEqual(frame_counts(model), [4, 2, 2])
            decode.assert_called_once()

        self.assertEqual([(u.start_time, u.end_time, u.text) for u in baseline], [
            (0.0, 6.0, PARENT_TEXT),
        ])
        self.assertEqual([(u.start_time, u.end_time, u.text) for u in refined], [
            (0.0, 3.0, LEFT_TEXT),
            (3.0, 6.0, RIGHT_TEXT),
        ])
        self.assertEqual([(u.behavior_code, u.emotion_code) for u in refined], [
            ("B1", "U1"), ("B1", "E2"),
        ])
        self.assertEqual(emitted[:2], [(0, 3.0), (1, 6.0)])

    def test_ineligible_speech_keeps_the_single_full_budget_result(self):
        for boundaries in ({}, {0.5: (LEFT_TEXT, RIGHT_TEXT)}, {1.5: (LEFT_TEXT, RIGHT_TEXT)}):
            with (
                self.subTest(boundaries=boundaries),
                patch.object(aliyun_vl, "_extract_candidates", side_effect=synthetic_candidates),
                patch.object(aliyun_vl, "_code_with_frames", side_effect=simulated_model) as model,
            ):
                self.assertEqual(self.code_speech(split_texts=boundaries), [
                    (0.0, 6.0, PARENT_TEXT, PARENT_CODE),
                ])
                self.assertEqual(frame_counts(model), [8])

    def test_silence_uses_visual_boundaries_but_rejects_brightness_or_transient_changes(self):
        for scene, ranges, expected_counts in (
            ("change", [(0.0, 3.0), (3.0, 6.0)], [4, 2, 2]),
            ("brightness", [(0.0, 6.0)], [8]),
            ("transient", [(0.0, 6.0)], [8]),
        ):
            with (
                self.subTest(scene=scene),
                patch.object(
                    aliyun_vl, "_extract_candidates",
                    side_effect=lambda *args: synthetic_candidates(*args, scene=scene),
                ),
                patch.object(aliyun_vl, "_code_with_frames", side_effect=simulated_model) as model,
            ):
                output = aliyun_vl.code_event("synthetic.mp4", 0.0, 6.0, "")
                self.assertEqual([(start, end) for start, end, _, _ in output], ranges)
                self.assertTrue(all(text == "" for _, _, text, _ in output))
                self.assertEqual(frame_counts(model), expected_counts)

    def test_refinement_keeps_the_parent_if_child_is_unreliable_or_labels_agree(self):
        low_confidence = {**RIGHT_CODE, "confidence": 0.3}
        unobservable = {**RIGHT_CODE, "emotion_code": "X0"}
        flagged = {**RIGHT_CODE, "needs_review": True}
        for right_code in (LEFT_CODE, low_confidence, unobservable, flagged):
            with (
                self.subTest(right_code=right_code),
                patch.object(aliyun_vl, "_extract_candidates", side_effect=synthetic_candidates),
                patch.object(
                    aliyun_vl, "_code_with_frames",
                    side_effect=[PARENT_CODE, LEFT_CODE, right_code],
                ) as model,
            ):
                self.assertEqual(self.code_speech(), [(0.0, 6.0, PARENT_TEXT, PARENT_CODE)])
                self.assertEqual(frame_counts(model), [4, 2, 2])

    def test_reliable_parent_skips_child_calls(self):
        with (
            patch.object(aliyun_vl, "_extract_candidates", side_effect=synthetic_candidates),
            patch.object(aliyun_vl, "_code_with_frames", return_value=LEFT_CODE) as model,
        ):
            self.assertEqual(self.code_speech(), [(0.0, 6.0, PARENT_TEXT, LEFT_CODE)])
            self.assertEqual(frame_counts(model), [4])

    def test_short_adaptive_event_and_other_frame_budgets(self):
        for mode, requested, duration, counts in (
            ("adaptive", 8, 2.0, [4]),
            ("adaptive", 8, 10.0, [6, 3, 3]),
            ("fixed", 9, 6.0, [5, 2, 2]),
            ("fixed", 24, 6.0, [8, 4, 4]),
        ):
            with (
                self.subTest(mode=mode, requested=requested, duration=duration),
                patch.multiple(
                    aliyun_vl.acfg, DUAL_FRAMES_MODE=mode, DUAL_FRAMES_PER_UNIT=requested,
                ),
                patch.object(aliyun_vl, "_extract_candidates", side_effect=synthetic_candidates) as decode,
                patch.object(aliyun_vl, "_code_with_frames", side_effect=simulated_model) as model,
            ):
                midpoint = duration / 2
                output = aliyun_vl.code_event(
                    "synthetic.mp4", 0.0, duration, PARENT_TEXT,
                    split_texts={midpoint: (LEFT_TEXT, RIGHT_TEXT)},
                )
                self.assertEqual(frame_counts(model), counts)
                self.assertEqual(len(output), 1 if len(counts) == 1 else 2)
                decode.assert_called_once()
                self.assertEqual(decode.call_args.args[3], sum(counts))

    def test_invalid_model_output_cannot_be_a_reliable_child(self):
        for response in (
            "not JSON",
            '{"behavior_code":"unknown","emotion_code":"unknown","confidence":"invalid"}',
        ):
            with (
                self.subTest(response=response),
                patch.object(aliyun_vl, "call_qwen_vl", return_value=response),
            ):
                result = aliyun_vl._code_with_frames(LEFT_TEXT, "", "", [])
                self.assertEqual(result["emotion_code"], "X0")
                self.assertTrue(result["needs_review"])
