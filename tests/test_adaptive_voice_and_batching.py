import json
import struct
from pathlib import Path

import pytest

from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.dynamic_batcher import DynamicBatchScheduler, SynthesisSpeedTracker
from galgame2voice.services.gpt_sovits_client import resolve_tts_options
from galgame2voice.services.streaming_parser import StreamingBilingualParser
from galgame2voice.utils.prosody import (
    DYNAMIC_BATCH_SIZE_MAX,
    DYNAMIC_BATCH_SIZE_MIN,
    DYNAMIC_FRAGMENT_INTERVAL_MAX,
    DYNAMIC_FRAGMENT_INTERVAL_MIN,
    DYNAMIC_SPEED_MAX,
    DYNAMIC_TEMP_MIN,
    DYNAMIC_TOP_K_MAX,
    DYNAMIC_TOP_K_MIN,
    DYNAMIC_TOP_P_MAX,
    DYNAMIC_TOP_P_MIN,
    EMOTION_PROSODY_MATRIX,
    calculate_adaptive_prosody,
    clamp_dynamic_batch_size,
    clamp_dynamic_fragment_interval,
    clamp_dynamic_top_k,
    clamp_dynamic_top_p,
)


@pytest.mark.parametrize(
    "clamp,value,kwargs,expected",
    [
        (clamp_dynamic_top_k, 15, {}, 15),
        (clamp_dynamic_top_k, 1, {}, DYNAMIC_TOP_K_MIN),
        (clamp_dynamic_top_k, 50, {}, DYNAMIC_TOP_K_MAX),
        (clamp_dynamic_top_k, 0, {}, DYNAMIC_TOP_K_MIN),
        (clamp_dynamic_top_k, -10, {}, DYNAMIC_TOP_K_MIN),
        (clamp_dynamic_top_k, 999, {}, DYNAMIC_TOP_K_MAX),
        (clamp_dynamic_top_k, "20", {}, 20),
        (clamp_dynamic_top_k, None, {"fallback": 12}, 12),
        (clamp_dynamic_top_k, "invalid", {"fallback": 15}, 15),
        (clamp_dynamic_top_p, 0.85, {}, 0.85),
        (clamp_dynamic_top_p, 0.50, {}, DYNAMIC_TOP_P_MIN),
        (clamp_dynamic_top_p, 1.00, {}, DYNAMIC_TOP_P_MAX),
        (clamp_dynamic_top_p, 0.1, {}, DYNAMIC_TOP_P_MIN),
        (clamp_dynamic_top_p, 1.5, {}, DYNAMIC_TOP_P_MAX),
        (clamp_dynamic_top_p, "0.92", {}, 0.92),
        (clamp_dynamic_top_p, float("nan"), {"fallback": 0.8}, 0.8),
        (clamp_dynamic_top_p, None, {"fallback": 0.85}, 0.85),
        (clamp_dynamic_fragment_interval, 0.3, {}, 0.3),
        (clamp_dynamic_fragment_interval, 0.10, {}, DYNAMIC_FRAGMENT_INTERVAL_MIN),
        (clamp_dynamic_fragment_interval, 1.00, {}, DYNAMIC_FRAGMENT_INTERVAL_MAX),
        (clamp_dynamic_fragment_interval, 0.01, {}, DYNAMIC_FRAGMENT_INTERVAL_MIN),
        (clamp_dynamic_fragment_interval, 5.0, {}, DYNAMIC_FRAGMENT_INTERVAL_MAX),
        (clamp_dynamic_fragment_interval, "0.45", {}, 0.45),
        (clamp_dynamic_fragment_interval, None, {"fallback": 0.3}, 0.3),
        (clamp_dynamic_batch_size, 4, {}, 4),
        (clamp_dynamic_batch_size, 1, {}, DYNAMIC_BATCH_SIZE_MIN),
        (clamp_dynamic_batch_size, 16, {}, DYNAMIC_BATCH_SIZE_MAX),
        (clamp_dynamic_batch_size, 0, {}, DYNAMIC_BATCH_SIZE_MIN),
        (clamp_dynamic_batch_size, 64, {}, DYNAMIC_BATCH_SIZE_MAX),
        (clamp_dynamic_batch_size, "8", {}, 8),
        (clamp_dynamic_batch_size, None, {"fallback": 1}, 1),
    ],
)
def test_prosody_clamp_boundaries(clamp, value, kwargs, expected):
    assert clamp(value, **kwargs) == expected


PROSODY_KEYS = ("speed", "temperature", "top_k", "top_p", "fragment_interval")


def test_all_seven_emotion_archetypes_exist():
    for emo in ("gentle", "happy", "tsundere", "shy", "sad", "angry", "cool"):
        for key in PROSODY_KEYS:
            assert key in EMOTION_PROSODY_MATRIX[emo]


def test_baseline_calculation_without_punctuation():
    result = calculate_adaptive_prosody(text="普通の発言です", emotion="happy")
    base = EMOTION_PROSODY_MATRIX["happy"]
    for key in PROSODY_KEYS:
        assert result[key] == base[key]


@pytest.mark.parametrize(
    "hesitant", ["あの……本は……どこですか〜……", "あの…本は…どこですか", "あの‥本はどこですか", "あの・・・本はどこですか", "那个。。。书在哪里"]
)
def test_hesitation_and_ellipsis_slow_down_and_lengthen_pauses(hesitant):
    neutral_res = calculate_adaptive_prosody("あの本はどこですか", emotion="shy")
    hesitant_res = calculate_adaptive_prosody(hesitant, emotion="shy")
    assert hesitant_res["speed"] < neutral_res["speed"]
    assert hesitant_res["fragment_interval"] > neutral_res["fragment_interval"]


def test_punctuation_and_length_micro_prosody():
    neutral = calculate_adaptive_prosody("行きます", emotion="angry")
    exclaimed = calculate_adaptive_prosody("行きます！！！絶対に許さない！", emotion="angry")
    assert exclaimed["speed"] > neutral["speed"]
    assert exclaimed["temperature"] >= neutral["temperature"]
    assert exclaimed["top_k"] >= neutral["top_k"]
    assert exclaimed["fragment_interval"] <= neutral["fragment_interval"]

    neutral = calculate_adaptive_prosody("君がやったの", emotion="gentle")
    question = calculate_adaptive_prosody("本当に君がやったの？？", emotion="gentle")
    assert question["top_k"] >= neutral["top_k"]
    assert question["temperature"] >= neutral["temperature"]

    # Very short utterances slow down; long monologues speed up.
    assert (calculate_adaptive_prosody("はい。", emotion="gentle")["speed"]
            < calculate_adaptive_prosody("今日はどこかへ行こうか", emotion="gentle")["speed"])
    long_text = "これはとても長くて詳細な説明文であり、リスナーが退屈しないようにテンポよく発話されるべき独白のテキストです。"
    assert (calculate_adaptive_prosody(long_text, emotion="cool")["speed"]
            > calculate_adaptive_prosody("普通の長さのセリフです。", emotion="cool")["speed"])

    neutral = calculate_adaptive_prosody("あんたのことが好きじゃない", emotion="tsundere")
    stutter = calculate_adaptive_prosody("べ、別に！あんたのことが好きじゃないんだから！", emotion="tsundere")
    assert stutter["top_k"] >= neutral["top_k"]


def test_parser_extracts_all_fine_grained_parameters():
    parser = StreamingBilingualParser()
    parser.feed_chunk(
        '{"tts": {"speed": 1.12, "temp": 0.88, "top_k": 22, "top_p": 0.92, '
        '"fragment_interval": 0.45, "emotion": "happy"}, '
        '"chinese": "今天天气真好！", "japanese": "今日は本当にいい天気ですね！"}'
    )
    zh, ja, _ = parser.finalize()
    assert (zh, ja) == ("今天天气真好！", "今日は本当にいい天気ですね！")
    expected = (1.12, 0.88, 22, 0.92, 0.45, "happy")
    assert (parser.tts_speed, parser.tts_temperature, parser.tts_top_k, parser.tts_top_p,
            parser.tts_fragment_interval, parser.tts_emotion) == expected
    opts = parser.get_dynamic_tts_options()
    assert tuple(opts[k] for k in (*PROSODY_KEYS, "emotion")) == expected


def test_parser_clamps_out_of_bounds_parameters():
    parser = StreamingBilingualParser()
    parser.feed_chunk(
        '{"tts": {"speed": 5.0, "temp": -1.0, "top_k": 999, "top_p": 0.05, '
        '"fragment_interval": 10.0, "emotion": "angry"}, '
        '"chinese": "气死我了！", "japanese": "頭にきたわ！"}'
    )
    parser.finalize()
    assert (parser.tts_speed, parser.tts_temperature, parser.tts_top_k, parser.tts_top_p,
            parser.tts_fragment_interval) == (
        DYNAMIC_SPEED_MAX, DYNAMIC_TEMP_MIN, DYNAMIC_TOP_K_MAX, DYNAMIC_TOP_P_MIN, DYNAMIC_FRAGMENT_INTERVAL_MAX
    )


def test_parser_keyword_fallback_when_emotion_missing_in_json():
    parser = StreamingBilingualParser()
    parser.feed_chunk(json.dumps(
        {"chinese": "哇！今天好开心呀，太好了！", "japanese": "わーい！やったー！すごく嬉しい！"}, ensure_ascii=False
    ))
    full_zh, _, _ = parser.finalize()
    assert full_zh == "哇！今天好开心呀，太好了！"
    assert parser.get_emotion() == "happy"


def test_speed_tracker_metrics_calculation():
    tracker = SynthesisSpeedTracker(max_history=10)
    tracker.record(char_count=100, elapsed_s=2.0, audio_dur_s=5.0)
    tracker.record(char_count=50, elapsed_s=1.0, audio_dur_s=2.5)
    metrics = tracker.get_metrics()
    assert metrics["sample_count"] == 2
    assert metrics["avg_rtf"] == 0.4
    assert metrics["avg_chars_per_sec"] == 50.0
    assert metrics["is_high_throughput"] is True
    assert metrics["is_resource_constrained"] is False

    slow = SynthesisSpeedTracker(max_history=10)
    slow.record(char_count=10, elapsed_s=3.0, audio_dur_s=2.0)
    metrics = slow.get_metrics()
    assert metrics["is_resource_constrained"] is True
    assert metrics["is_high_throughput"] is False


def test_scheduler_slice_count_estimation():
    text = "第一句。第二句！第三句？第四句、第五句"
    assert DynamicBatchScheduler.estimate_slice_count(text, "cut0") == 1
    assert DynamicBatchScheduler.estimate_slice_count(text, "cut2") >= 4
    assert DynamicBatchScheduler.estimate_slice_count(text, "cut3") >= 3


def _compute_batch(text, *, records=(), is_streaming=False, split_method="cut2", user_batch_size=None):
    if records:
        tracker = SynthesisSpeedTracker()
        for char_count, elapsed_s, audio_dur_s in records:
            tracker.record(char_count=char_count, elapsed_s=elapsed_s, audio_dur_s=audio_dur_s)
        scheduler = DynamicBatchScheduler(tracker=tracker)
    else:
        scheduler = DynamicBatchScheduler()
    return scheduler.compute_batch_size(
        text=text, is_streaming=is_streaming, split_method=split_method, user_batch_size=user_batch_size,
    )


def test_scheduler_batch_size_regimes():
    # Streaming keeps batch_size 1 for the first audio, whatever the text.
    assert _compute_batch("文1。文2。文3。文4。文5。文6。", is_streaming=True) == 1
    assert _compute_batch("短いテキストです。", split_method="cut0") == 1
    assert _compute_batch("長い文。たくさんの文。分割される文。", user_batch_size=6) == 6
    assert _compute_batch("句1。句2。句3。句4。句5。句6。句7。句8。", records=((10, 3.0, 2.0), (10, 3.0, 2.0))) <= 2
    assert _compute_batch(
        "句1。句2。句3。句4。句5。句6。句7。句8。句9。句10。", records=((200, 1.0, 5.0), (200, 1.0, 5.0))
    ) >= 4


def test_resolve_emotion_audio_path_returns_voice_params(tmp_path):
    pkg_dir = tmp_path / "test_char"
    (pkg_dir / "audio").mkdir(parents=True)
    pcm_bytes = b"\x00\x7f" * 64000  # 16 kHz, 16-bit mono, 4 seconds
    (pkg_dir / "audio" / "happy.wav").write_bytes(
        b"RIFF" + struct.pack("<I", 36 + len(pcm_bytes))
        + b"WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80>\x00\x00\x00}\x00\x00\x02\x00\x10\x00data"
        + struct.pack("<I", len(pcm_bytes)) + pcm_bytes
    )
    (pkg_dir / "manifest.json").write_text(json.dumps({
        "id": "test_char",
        "name": "TestChar",
        "version": "1.0.0",
        "weights": {"gpt": "gpt.ckpt", "sovits": "sovits.pth"},
        "emotions": {"happy": {
            "audio": "audio/happy.wav", "text": "こんにちは！", "lang": "ja",
            "voice_params": {"speed": 1.20, "temperature": 0.95, "top_k": 18},
        }},
    }), encoding="utf-8")

    res = CharacterManager(characters_dir=tmp_path).resolve_emotion_audio_path("TestChar", "happy")
    assert Path(res["ref_audio_path"]).is_file()
    assert res["prompt_text"] == "こんにちは！"
    params = res["voice_params"]
    assert (params["speed"], params["temperature"], params["top_k"]) == (1.20, 0.95, 18)


def test_resolve_tts_options_full_prosody_enrichment():
    resolved = resolve_tts_options({"ai_adaptive_voice": True, "emotion": "tsundere"})
    assert resolved["top_k"] in range(DYNAMIC_TOP_K_MIN, DYNAMIC_TOP_K_MAX + 1)
    assert DYNAMIC_TOP_P_MIN <= resolved["top_p"] <= DYNAMIC_TOP_P_MAX
    assert DYNAMIC_FRAGMENT_INTERVAL_MIN <= resolved["fragment_interval"] <= DYNAMIC_FRAGMENT_INTERVAL_MAX
