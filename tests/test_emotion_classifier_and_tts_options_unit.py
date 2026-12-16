"""Unit tests for emotion classifier and TTS options validation/resolution."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from galgame2voice.services.emotion_classifier import (
    classify_emotion,
    detect_emotion_cue,
    extract_bracketed_emotion,
    strip_leading_emotion_tag,
)
from galgame2voice.services.tts_options import (
    DEFAULT_PRESET,
    TTS_PRESETS,
    VoiceProfileWeightSpec,
    _extract_weight_spec,
    resolve_default_text_split_method,
    resolve_tts_options,
    validate_user_tts_options,
)


# ============================================================================
# emotion_classifier.py
# ============================================================================


def test_extract_bracketed_emotion_variants() -> None:
    assert extract_bracketed_emotion("") == (None, "")
    assert extract_bracketed_emotion("【傲娇】才不是因为喜欢你呢！") == (
        "tsundere",
        "才不是因为喜欢你呢！",
    )
    assert extract_bracketed_emotion("「【傲娇】才不是！」") == (
        "tsundere",
        "「才不是！」",
    )
    assert extract_bracketed_emotion("*blushes* べ、別に！") == ("shy", "べ、別に！")
    assert extract_bracketed_emotion("那个……【害羞】手をつないでもいい？") == (
        "shy",
        "那个……手をつないでもいい？",
    )
    assert extract_bracketed_emotion("普通的句子") == (None, "普通的句子")


def test_strip_leading_emotion_tag() -> None:
    assert strip_leading_emotion_tag("【恥ずかしい】あの……") == ("shy", "あの……")
    # Non-emotion bracketed name stays
    assert strip_leading_emotion_tag("【芳乃】こんにちは") == (None, "【芳乃】こんにちは")
    # Round-parenthesis inner thought stays
    assert strip_leading_emotion_tag("（寂しい…）") == (None, "（寂しい…）")


def test_classify_emotion_priority_and_fallback() -> None:
    # Explicit emotion wins over text cues
    assert classify_emotion(chinese="【生气】哼", explicit_emotion="开心") == "happy"
    # Unknown explicit emotion falls through to text cue, then gentle fallback
    assert classify_emotion(chinese="【害羞】那个", explicit_emotion="unknown") == "shy"
    assert classify_emotion(chinese="今天天气真好", japanese="いい天気ですね") == "gentle"


def test_detect_emotion_cue_keyword_and_none() -> None:
    assert detect_emotion_cue(chinese="才不是特意等你的") == "tsundere"
    assert detect_emotion_cue(japanese="うるさい！") == "angry"
    assert detect_emotion_cue(chinese="今天去图书馆", japanese="図書館に行く") is None


# ============================================================================
# tts_options.py
# ============================================================================


def test_validate_user_tts_options_valid_and_empty() -> None:
    assert validate_user_tts_options(None) == {}
    assert validate_user_tts_options({}) == {}
    valid = {"speed_factor": 1.1, "top_k": 20, "text_lang": "ja", "voice_profile_id": 1}
    assert validate_user_tts_options(valid) == valid


def test_validate_user_tts_options_rejects_invalid() -> None:
    with pytest.raises(ValueError, match="必须是对象"):
        validate_user_tts_options(["not", "dict"])  # type: ignore[arg-type]

    too_many = {f"k{i}": i for i in range(26)}
    with pytest.raises(ValueError, match="参数数量超限"):
        validate_user_tts_options(too_many)

    with pytest.raises(ValueError, match="禁止未知或非法的 TTS 参数"):
        validate_user_tts_options({"unknown_param": 1})

    with pytest.raises(ValueError, match="必须是数字"):
        validate_user_tts_options({"speed_factor": "fast"})

    with pytest.raises(ValueError, match="超出允许范围"):
        validate_user_tts_options({"top_k": 999})

    with pytest.raises(ValueError, match="必须是整数"):
        validate_user_tts_options({"voice_profile_id": "abc"})

    with pytest.raises(ValueError, match="超出允许范围"):
        validate_user_tts_options({"voice_profile_id": 0})

    with pytest.raises(ValueError, match="长度超限"):
        validate_user_tts_options({"text_lang": "a" * 33})

    with pytest.raises(ValueError, match="非法控制字符"):
        validate_user_tts_options({"prompt_text": "hello\x00world"})


def test_resolve_default_text_split_method() -> None:
    assert resolve_default_text_split_method("短い文", {"how_to_cut": "  CUT3  "}) == "cut3"
    assert resolve_default_text_split_method("短い文") == "cut0"
    assert resolve_default_text_split_method("あ" * 85) == "cut2"
    assert resolve_default_text_split_method(None) == "cut5"


def test_resolve_tts_options_presets_and_adaptive_clamping() -> None:
    defaults = resolve_tts_options()
    assert defaults["speed_factor"] == TTS_PRESETS[DEFAULT_PRESET]["speed_factor"]
    assert defaults["ai_adaptive_voice"] is False

    # Non-adaptive clamps to _TTS_NUMERIC_RANGES
    clamped = resolve_tts_options({"preset": "high_quality", "speed": 5.0, "temp": -1.0})
    assert clamped["speed_factor"] == 3.0
    assert clamped["temperature"] == 0.0

    # Adaptive clamps to tighter prosody bounds
    adaptive = resolve_tts_options(
        {
            "aiAdaptiveVoice": True,
            "speed_factor": 2.9,
            "temperature": 1.9,
            "top_k": 90,
            "top_p": 0.1,
            "fragment_interval": 4.0,
            "batch_size": 8,
            "streaming_mode": True,
        }
    )
    assert adaptive["ai_adaptive_voice"] is True
    assert adaptive["speed_factor"] == 1.5
    assert adaptive["temperature"] == 1.2
    assert adaptive["top_k"] == 50
    assert adaptive["top_p"] == 0.5
    assert adaptive["fragment_interval"] == 1.0
    assert adaptive["batch_size"] == 8
    assert adaptive["streaming_mode"] is True


def test_extract_weight_spec_from_dict_and_object() -> None:
    spec_dict = _extract_weight_spec(
        {
            "name": "Noa",
            "gpt_weights_path": "weights/noa.ckpt",
            "sovits_weights_path": "weights/noa.pth",
            "ref_audio_path": "ref/noa.wav",
            "prompt_text": "おはよう",
            "prompt_lang": "ja",
            "text_lang": "ja",
        }
    )
    assert isinstance(spec_dict, VoiceProfileWeightSpec)
    assert spec_dict.name == "Noa"
    assert spec_dict.gpt_weights_path == "weights/noa.ckpt"
    assert spec_dict.refer_audio_path == "ref/noa.wav"

    obj = SimpleNamespace(
        name="Amane",
        gpt_weights_path="weights/amane.ckpt",
        sovits_weights_path="weights/amane.pth",
        refer_audio_path="ref/amane.wav",
        refer_text="こんにちは",
    )
    spec_obj = _extract_weight_spec(obj)
    assert spec_obj.name == "Amane"
    assert spec_obj.sovits_weights_path == "weights/amane.pth"

    with pytest.raises(ValueError, match="Cannot extract weight spec"):
        _extract_weight_spec(123)
