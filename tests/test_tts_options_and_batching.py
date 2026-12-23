"""Voice settings sent with a line, how much is decoded at once, and a turn's timings."""
import pytest

from galgame2voice.services import dynamic_batcher
from galgame2voice.services.tts_options import resolve_tts_options, validate_user_tts_options
from galgame2voice.utils import profiler as profiler_module
from galgame2voice.utils.profiler import ChatTurnProfiler

HUGE = int("1" * 400)  # too big to turn into a float


@pytest.mark.parametrize("options,error", [
    (None, None), ({}, None), ({"speed_factor": 1.2, "top_k": 20, "top_p": 0.9, "temperature": 0.8, "batch_size": 4,
                                "seed": -1, "voice_profile_id": 10, "text_lang": "ja", "preset": "balanced"}, None),
    (["not", "a", "dict"], "必须是对象"), ({f"k{index}": 1 for index in range(26)}, "参数数量超限"),
    ({"unknown_param": 1}, "禁止未知"), ({"speed_factor": "abc"}, "必须是数字"), ({"speed_factor": 0.05}, "超出允许范围"),
    ({"speed_factor": 3.5}, "超出允许范围"), ({"temp": HUGE}, "temp"), ({"temp": float("inf")}, "temp"),
    ({"top_k": 0}, "超出允许范围"), ({"voice_profile_id": "bad"}, "必须是整数"), ({"voice_profile_id": 0}, "超出允许范围"),
    ({"text_lang": "x" * 33}, "长度超限"), ({"prompt_text": "hello\x00world"}, "非法控制字符"),
])
def test_only_sensible_voice_settings_are_accepted(options, error):
    if error is None:
        assert validate_user_tts_options(options) == (options or {})
    else:
        with pytest.raises(ValueError, match=error):
            validate_user_tts_options(options)


DEFAULTS = {"speed_factor": 1.0, "text_lang": "ja", "text_split_method": "cut5", "ai_adaptive_voice": False}


@pytest.mark.parametrize("options,expected", [
    (None, DEFAULTS), ({"text_split_method": None, "cut_option": "  "}, DEFAULTS),
    ({"speed": "bad", "temp": None, "preset": "no such preset"}, DEFAULTS),
    ({"speed": 2.5, "temp": 0.2, "how_to_cut": "cut1", "cut_option": " CUT3 ", "stream_mode": 2},
     {"speed_factor": 2.5, "temperature": 0.2, "text_split_method": "cut3", "streaming_mode": 2}),
    ({"preset": "Low Latency"}, {"speed_factor": 1.2, "top_k": 5, "top_p": 0.9, "temperature": 0.5}),
    ({"refer_audio_path": "ref.wav", "refer_text": "hello", "refer_language": "zh", "text_language": "en"},
     {"ref_audio_path": "ref.wav", "prompt_text": "hello", "prompt_lang": "zh", "text_lang": "en"}),
    # A voice shaped by the story stays closer to natural speech than one set by hand.
    ({"aiAdaptiveVoice": True, "speed": 5.0, "temp": 0.1, "top_k": 99, "top_p": 0.1, "fragment_interval": 4.0,
      "batch_size": 99},
     {"speed_factor": 1.5, "temperature": 0.6, "top_k": 50, "top_p": 0.5, "fragment_interval": 1.0,
      "batch_size": 16}),
    ({"speed": HUGE, "temp": HUGE, "top_k": float("inf"), "top_p": float("-inf"), "batch_size": -HUGE},
     {"top_p": 0.0, "batch_size": 1}),
])
def test_settings_are_translated_for_the_engine_and_kept_in_range(options, expected):
    resolved = resolve_tts_options(options)
    assert {key: resolved[key] for key in expected} == expected
    assert 0.1 <= resolved["speed_factor"] <= 3 and 0.1 <= resolved["temperature"] <= 2
    assert 1 <= resolved["top_k"] <= 100 and 1 <= resolved["batch_size"] <= 16


@pytest.mark.parametrize("text,method,parts", [
    ("  ", "cut5", 1), ("你好。世界！", "cut0", 1), ("你好，世界。再见！", "cut2", 3), ("你好，世界。再见！", "cut5", 3),
    ("你好，世界。再见！", "cut1", 2), ("你好，世界。再见！", "cut3", 2), ("a" * 65, "cut4", 3),
])
def test_text_is_counted_in_the_parts_the_engine_cuts_it_into(text, method, parts):
    assert dynamic_batcher.DynamicBatchScheduler.estimate_slice_count(text, split_method=method) == parts


@pytest.mark.parametrize("speed,sizes", [
    # (characters, seconds taken, seconds of audio) -> parts decoded together for 10, 4, 3 and 2 parts
    (None, (2, 2, 2, 2)), ((20, 1.0, 1.5), (4, 3, 3, 2)), ((30, 1.0, 3.0), (8, 4, 2, 2)), ((5, 2.0, 1.0), (2, 2, 2, 2)),
])
def test_faster_computers_decode_more_at_once(speed, sizes):
    tracker = dynamic_batcher.SynthesisSpeedTracker(max_history=3)
    batches = dynamic_batcher.DynamicBatchScheduler(tracker=tracker)
    for _ in range(5 if speed else 0):
        tracker.record(char_count=speed[0], elapsed_s=speed[1], audio_dur_s=speed[2])
    assert tracker.get_metrics()["sample_count"] == (3 if speed else 0)
    assert tuple(batches.compute_batch_size("句子。" * parts, split_method="cut3") for parts in (10, 4, 3, 2)) == sizes
    assert batches.compute_batch_size("一句。", split_method="cut3") == 1
    # A streamed line comes one part at a time unless the player set a size.
    assert [batches.compute_batch_size("句子。" * 9, is_streaming=True, user_batch_size=size)
            for size in (None, 0, "bad", 4, 999)] == [1, 1, 1, 4, 16]
    tracker.clear()
    assert tracker.get_metrics()["sample_count"] == 0
    assert dynamic_batcher.get_batch_scheduler().tracker is dynamic_batcher.get_speed_tracker() is not None


def test_turn_timings_report_only_what_happened(monkeypatch, capsys):
    clock = iter(range(100))
    monkeypatch.setattr(profiler_module.time, "perf_counter", lambda: next(clock) / 10)
    turn = ChatTurnProfiler(turn_id="t", enabled=True)
    empty = turn.to_dict()
    assert empty["t1_ttft_ms"] is empty["t5_app_ttfa_ms"] is empty["passed_target"] is None
    assert "no audio this turn" in turn.generate_report()
    for step in (turn.record_thinking, turn.record_llm_first_token, turn.record_first_sentence,
                 turn.record_tts_dispatch, turn.record_upstream_first_byte, turn.record_app_first_chunk,
                 turn.record_frontend_delivered, turn.record_playback_started) * 2:
        step()
    turn.record_tts_inference(0, cached=False, queue_wait_ms=5)
    turn.record_tts_inference(1, cached=True)
    data = turn.to_dict()
    assert [data[key] for key in (
        "llm_thinking_ms", "t1_ttft_ms", "t2_first_sentence_ms", "t3_tts_dispatch_ms", "t4_upstream_first_byte_ms",
        "t5_app_ttfa_ms", "t6_frontend_delivered_ms", "t7_playback_ms",
    )] == [100, 200, 300, 400, 500, 600, 700, 800]
    assert (data["passed_target"], data["first_tts_cached"], data["first_tts_queue_wait_ms"]) == (True, False, 5)
    assert (data["cache_hits"], data["generated_chunks"], data["cache_hit_rate"]) == ([1], 1, 0.5)
    turn.print_waterfall()
    shown = capsys.readouterr().out
    assert "T5 App Chunk 0 Emitted:  600.0ms" in shown and "PASS" in shown
    assert "T4 Upstream" in shown and "T6 SSE Delivered" in shown and "T7 Playback Start" in shown
    turn.t_first_audio = turn.t_start + 1.5
    assert turn.to_dict()["passed_target"] is False and "WARN" in turn.generate_report()
    monkeypatch.delenv("GALGAME2VOICE_PROFILE", raising=False)
    assert ChatTurnProfiler().generate_report() == ""
