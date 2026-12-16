"""Unit tests for Japanese TTS readings normalization and adaptive prosody."""

from __future__ import annotations

import pytest

from galgame2voice.utils.japanese_tts_readings import (
    _drop_unspoken_decoration,
    normalize_galgame_names_and_readings,
    normalize_japanese_furigana,
)
from galgame2voice.utils.prosody import (
    DYNAMIC_BATCH_SIZE_MAX,
    DYNAMIC_BATCH_SIZE_MIN,
    DYNAMIC_FRAGMENT_INTERVAL_MAX,
    DYNAMIC_FRAGMENT_INTERVAL_MIN,
    DYNAMIC_SPEED_MAX,
    DYNAMIC_SPEED_MIN,
    DYNAMIC_TEMP_MAX,
    DYNAMIC_TEMP_MIN,
    DYNAMIC_TOP_K_MAX,
    DYNAMIC_TOP_K_MIN,
    DYNAMIC_TOP_P_MAX,
    DYNAMIC_TOP_P_MIN,
    EMOTION_PROSODY_MATRIX,
    calculate_adaptive_prosody,
    clamp_dynamic_batch_size,
    clamp_dynamic_fragment_interval,
    clamp_dynamic_speed,
    clamp_dynamic_temperature,
    clamp_dynamic_top_k,
    clamp_dynamic_top_p,
)


# ============================================================================
# japanese_tts_readings.py
# ============================================================================


def test_normalize_japanese_furigana_empty() -> None:
    assert normalize_japanese_furigana("") == ""


def test_normalize_japanese_furigana_inline_and_ascii_parens() -> None:
    assert normalize_japanese_furigana("乃愛（のあ）") == "のあ"
    assert normalize_japanese_furigana("李空(りく)") == "りく"
    assert normalize_japanese_furigana("王小明（ワン・シャオミン）") == "ワン・シャオミン"


def test_normalize_japanese_furigana_ruby_with_and_without_pipe() -> None:
    assert normalize_japanese_furigana("乃愛《のあ》") == "のあ"
    assert normalize_japanese_furigana("｜本気《マジ》") == "マジ"
    assert normalize_japanese_furigana("|本気《マジ》") == "マジ"
    # Shorter reading than kanji run preserves kanji
    assert normalize_japanese_furigana("生徒会長白雪《しらゆき》") == "生徒会長白雪"


def test_normalize_japanese_furigana_okurigana_and_particles() -> None:
    assert normalize_japanese_furigana("待って（まって）") == "まって"
    assert normalize_japanese_furigana("行こう(いこう)") == "いこう"
    # Particle after kanji must not be treated as okurigana
    assert normalize_japanese_furigana("私は（わたしは）") == "私は（わたしは）"


def test_normalize_japanese_furigana_preserves_non_spoken_or_short_reading() -> None:
    # Stage cue / laugh inside brackets: preserve preceding kanji
    assert normalize_japanese_furigana("先生（ふふっ）") == "先生"
    # Reading shorter than preceding kanji run
    assert normalize_japanese_furigana("生徒会長白雪（しらゆき）") == "生徒会長白雪"


def test_normalize_galgame_names_and_readings() -> None:
    assert normalize_galgame_names_and_readings("") == ""
    assert normalize_galgame_names_and_readings("白雪乃愛と谷風天音") == "しらゆきのあとたにかぜあまね"
    assert normalize_galgame_names_and_readings("在原七海") == "ありはらななみ"
    # Compound exclusion: 将来海外 should not turn 来海 into くるみ
    assert normalize_galgame_names_and_readings("将来海外へ行く") == "将来海外へ行く"
    # Kinship vocatives
    assert normalize_galgame_names_and_readings("お兄様、お姉ちゃん") == "おにいさま、お姉ちゃん"
    assert normalize_galgame_names_and_readings("お兄のバカ") == "おにいのバカ"
    assert normalize_galgame_names_and_readings("DRACU-RIOT!") == "どらくりおっと"


def test_drop_unspoken_decoration() -> None:
    # Between two vocal words -> becomes "、"
    assert _drop_unspoken_decoration("好き///だよ") == "好き、だよ"
    assert _drop_unspoken_decoration("やった♪すごい") == "やった、すごい"
    # At edges -> dropped completely
    assert _drop_unspoken_decoration("すごい♪") == "すごい"
    assert _drop_unspoken_decoration("///えっと") == "えっと"


# ============================================================================
# prosody.py clamping & adaptive prosody
# ============================================================================


@pytest.mark.parametrize(
    ("fn", "low", "high", "fallback"),
    [
        (clamp_dynamic_speed, DYNAMIC_SPEED_MIN, DYNAMIC_SPEED_MAX, 1.0),
        (clamp_dynamic_temperature, DYNAMIC_TEMP_MIN, DYNAMIC_TEMP_MAX, 1.0),
        (clamp_dynamic_top_p, DYNAMIC_TOP_P_MIN, DYNAMIC_TOP_P_MAX, 1.0),
        (clamp_dynamic_fragment_interval, DYNAMIC_FRAGMENT_INTERVAL_MIN, DYNAMIC_FRAGMENT_INTERVAL_MAX, 0.3),
    ],
)
def test_clamp_float_bounds_and_invalid(fn, low, high, fallback) -> None:
    assert fn(low - 10.0) == low
    assert fn(high + 10.0) == high
    assert fn("not-a-number", fallback=fallback) == fallback
    assert fn(float("nan"), fallback=fallback) == fallback
    assert fn(float("inf"), fallback=fallback) == fallback
    assert fn(None, fallback=fallback) == fallback


def test_clamp_int_bounds_and_invalid() -> None:
    assert clamp_dynamic_top_k(0) == DYNAMIC_TOP_K_MIN
    assert clamp_dynamic_top_k(999) == DYNAMIC_TOP_K_MAX
    assert clamp_dynamic_top_k("bad", fallback=15) == 15

    assert clamp_dynamic_batch_size(0) == DYNAMIC_BATCH_SIZE_MIN
    assert clamp_dynamic_batch_size(99) == DYNAMIC_BATCH_SIZE_MAX
    assert clamp_dynamic_batch_size(None, fallback=2) == 2


def test_calculate_adaptive_prosody_emotion_normalization_and_fallback() -> None:
    res_zh = calculate_adaptive_prosody("こんにちは", emotion="傲娇")
    assert res_zh["emotion"] == "tsundere"
    assert res_zh["speed"] == res_zh["speed_factor"]
    assert res_zh["temperature"] == res_zh["temp"]

    res_unknown = calculate_adaptive_prosody("こんにちは", emotion="unknown_emo")
    assert res_unknown["emotion"] == "gentle"


def test_calculate_adaptive_prosody_punctuation_and_overrides() -> None:
    base = EMOTION_PROSODY_MATRIX["gentle"]
    hesitation = calculate_adaptive_prosody("あの……えっと……", emotion="gentle")
    assert hesitation["fragment_interval"] > base["fragment_interval"]
    assert hesitation["speed"] < base["speed"]

    exclaim = calculate_adaptive_prosody("すごい！！", emotion="gentle")
    assert exclaim["top_k"] > base["top_k"]
    assert exclaim["temperature"] > base["temperature"]

    # Explicit base_params override should be respected and clamped
    overridden = calculate_adaptive_prosody(
        "あの……すごい！！",
        emotion="happy",
        base_params={"speed": 9.9, "top_k": 999},
    )
    assert overridden["speed"] == DYNAMIC_SPEED_MAX
    assert overridden["top_k"] == DYNAMIC_TOP_K_MAX
