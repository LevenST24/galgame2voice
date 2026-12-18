"""Unit tests for galgame2voice.services.dynamic_batcher."""

from __future__ import annotations

import pytest

from galgame2voice.services.dynamic_batcher import (
    DynamicBatchScheduler,
    SynthesisSpeedRecord,
    SynthesisSpeedTracker,
    get_batch_scheduler,
    get_speed_tracker,
)


def test_synthesis_speed_record_clamping_and_estimation() -> None:
    rec = SynthesisSpeedRecord(char_count=0, elapsed_s=0.0, audio_dur_s=None)
    assert rec.char_count == 1
    assert rec.elapsed_s == 0.001
    assert rec.audio_dur_s == pytest.approx(max(0.05, 1 / 7.0))
    assert rec.rtf == pytest.approx(rec.elapsed_s / rec.audio_dur_s)
    assert rec.chars_per_sec == pytest.approx(1000.0)

    rec2 = SynthesisSpeedRecord(char_count=20, elapsed_s=2.0, audio_dur_s=4.0)
    assert rec2.audio_dur_s == 4.0
    assert rec2.rtf == pytest.approx(0.5)
    assert rec2.chars_per_sec == pytest.approx(10.0)


def test_synthesis_speed_tracker_empty_and_clear() -> None:
    tracker = SynthesisSpeedTracker(max_history=3)
    assert tracker.get_metrics() == {
        "sample_count": 0,
        "avg_rtf": 1.0,
        "avg_chars_per_sec": 15.0,
        "is_resource_constrained": False,
        "is_high_throughput": False,
    }

    tracker.record(char_count=30, elapsed_s=1.0, audio_dur_s=3.0)
    tracker.record(char_count=30, elapsed_s=1.0, audio_dur_s=3.0)
    tracker.record(char_count=30, elapsed_s=1.0, audio_dur_s=3.0)
    tracker.record(char_count=30, elapsed_s=1.0, audio_dur_s=3.0)
    metrics = tracker.get_metrics()
    assert metrics["sample_count"] == 3
    assert metrics["is_high_throughput"] is True
    assert metrics["is_resource_constrained"] is False

    tracker.clear()
    assert tracker.get_metrics()["sample_count"] == 0


def test_synthesis_speed_tracker_resource_constrained() -> None:
    tracker = SynthesisSpeedTracker()
    tracker.record(char_count=10, elapsed_s=2.0, audio_dur_s=1.0)
    tracker.record(char_count=10, elapsed_s=2.0, audio_dur_s=1.0)
    metrics = tracker.get_metrics()
    assert metrics["avg_rtf"] == 2.0
    assert metrics["is_resource_constrained"] is True
    assert metrics["is_high_throughput"] is False


@pytest.mark.parametrize(
    ("text", "split_method", "expected"),
    [
        ("", "cut2", 1),
        ("   ", "cut5", 1),
        ("你好。世界！", "cut0", 1),
        ("你好，世界。再见！", "cut2", 3),
        ("你好，世界。再见！", "cut5", 3),
        ("你好，世界。再见！", "cut1", 2),
        ("你好，世界。再见！", "cut3", 2),
        ("a" * 65, "cut4", 3),
    ],
)
def test_estimate_slice_count(text: str, split_method: str, expected: int) -> None:
    assert DynamicBatchScheduler.estimate_slice_count(text, split_method=split_method) == expected


def test_compute_batch_size_overrides_and_streaming() -> None:
    tracker = SynthesisSpeedTracker()
    scheduler = DynamicBatchScheduler(tracker=tracker)

    # Positive user_batch_size is clamped (max 16 in prosody.clamp_dynamic_batch_size)
    assert scheduler.compute_batch_size("a", is_streaming=True, user_batch_size=4) == 4
    assert scheduler.compute_batch_size("a", is_streaming=True, user_batch_size=999) == 16

    # Invalid/zero/negative user_batch_size falls through
    assert scheduler.compute_batch_size("你好，世界。", is_streaming=True, user_batch_size=0) == 1
    assert scheduler.compute_batch_size("你好，世界。", is_streaming=True, user_batch_size="bad") == 1
    assert scheduler.compute_batch_size("你好，世界。", is_streaming=True, user_batch_size=-2) == 1


def test_compute_batch_size_scaling_tiers() -> None:
    tracker = SynthesisSpeedTracker()
    scheduler = DynamicBatchScheduler(tracker=tracker)
    ten_slices = "。".join(f"句子{i}" for i in range(10))

    # Cold start (< 2 samples): capped at 2
    assert scheduler.compute_batch_size(ten_slices, split_method="cut3") == 2
    tracker.record(char_count=20, elapsed_s=1.0, audio_dur_s=1.5)
    assert scheduler.compute_batch_size(ten_slices, split_method="cut3") == 2

    # Normal throughput (2+ samples, rtf ~0.67, cps=20 -> not high throughput because rtf >= 0.5)
    tracker.record(char_count=20, elapsed_s=1.0, audio_dur_s=1.5)
    assert scheduler.compute_batch_size(ten_slices, split_method="cut3") == 4
    assert scheduler.compute_batch_size("一。二。三。", split_method="cut3") == 3
    assert scheduler.compute_batch_size("一。二。", split_method="cut3") == 2

    # High throughput (rtf < 0.5 and cps >= 20)
    tracker.clear()
    tracker.record(char_count=30, elapsed_s=1.0, audio_dur_s=3.0)
    tracker.record(char_count=30, elapsed_s=1.0, audio_dur_s=3.0)
    assert scheduler.compute_batch_size(ten_slices, split_method="cut3") == 8
    assert scheduler.compute_batch_size("一。二。三。四。", split_method="cut3") == 4
    assert scheduler.compute_batch_size("一。二。", split_method="cut3") == 2

    # Resource constrained: capped at 2
    tracker.clear()
    tracker.record(char_count=5, elapsed_s=2.0, audio_dur_s=1.0)
    tracker.record(char_count=5, elapsed_s=2.0, audio_dur_s=1.0)
    assert scheduler.compute_batch_size(ten_slices, split_method="cut3") == 2


def test_global_singletons() -> None:
    assert get_speed_tracker() is get_speed_tracker()
    assert get_batch_scheduler() is get_batch_scheduler()
