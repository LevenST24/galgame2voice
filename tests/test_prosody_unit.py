"""Unit tests for galgame2voice.utils.prosody."""

from __future__ import annotations

import math

import pytest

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


@pytest.mark.parametrize(
    ("fn", "low", "high", "fallback"),
    [
        (clamp_dynamic_speed, DYNAMIC_SPEED_MIN, DYNAMIC_SPEED_MAX, 1.0),
        (clamp_dynamic_temperature, DYNAMIC_TEMP_MIN, DYNAMIC_TEMP_MAX, 1.0),
        (clamp_dynamic_top_p, DYNAMIC_TOP_P_MIN, DYNAMIC_TOP_P_MAX, 1.0),
        (clamp_dynamic_fragment_interval, DYNAMIC_FRAGMENT_INTERVAL_MIN, DYNAMIC_FRAGMENT_INTERVAL_MAX, 0.3),
    ],
)
def test_float_clamping_boundaries_and_invalid_inputs(fn, low: float, high: float, fallback: float) -> None:
    assert fn(low - 10.0) == low
    assert fn(high + 10.0) == high
    assert fn(str((low + high) / 2)) == pytest.approx((low + high) / 2, abs=1e-4)
    for bad in (None, "not-a-number", float("nan"), float("inf"), float("-inf"), 10**400):
        assert fn(bad, fallback=fallback) == fallback


@pytest.mark.parametrize(
    ("fn", "low", "high", "fallback"),
    [
        (clamp_dynamic_top_k, DYNAMIC_TOP_K_MIN, DYNAMIC_TOP_K_MAX, 15),
        (clamp_dynamic_batch_size, DYNAMIC_BATCH_SIZE_MIN, DYNAMIC_BATCH_SIZE_MAX, 1),
    ],
)
def test_int_clamping_boundaries_and_invalid_inputs(fn, low: int, high: int, fallback: int) -> None:
    assert fn(low - 5) == low
    assert fn(high + 50) == high
    assert fn("7") == 7
    for bad in (None, "abc", float("nan"), float("inf"), 1e400):
        assert fn(bad, fallback=fallback) == fallback


def test_calculate_adaptive_prosody_emotion_normalization_and_fallback() -> None:
    res_jp = calculate_adaptive_prosody("", emotion="  ツンデレ  ")
    assert res_jp["emotion"] == "tsundere"
    assert res_jp["speed"] == EMOTION_PROSODY_MATRIX["tsundere"]["speed"]
    assert res_jp["speed_factor"] == res_jp["speed"]
    assert res_jp["temp"] == res_jp["temperature"]

    res_unknown = calculate_adaptive_prosody("", emotion="nonexistent_emotion")
    assert res_unknown["emotion"] == "gentle"
    assert res_unknown["speed"] == EMOTION_PROSODY_MATRIX["gentle"]["speed"]


def test_calculate_adaptive_prosody_punctuation_length_and_stutter_cues() -> None:
    base = EMOTION_PROSODY_MATRIX["gentle"]

    # Hesitation: '…'
    hes = calculate_adaptive_prosody("そういえば…忘れてた", emotion="gentle")
    assert hes["speed"] < base["speed"]
    assert hes["fragment_interval"] > base["fragment_interval"]

    # Exclamation + Question: '!?'
    exc_q = calculate_adaptive_prosody("本当ですか！？信じられない！", emotion="gentle")
    assert exc_q["top_k"] == base["top_k"] + 5
    assert exc_q["temperature"] > base["temperature"]

    # Short utterance (< 6 vocal chars) slows down when speed > 0.90
    short = calculate_adaptive_prosody("うん。", emotion="gentle")
    assert short["speed"] == pytest.approx(base["speed"] - 0.05, abs=1e-4)

    # Long utterance (> 45 vocal chars) speeds up when speed < 1.15
    long_text = "これはとても長い文章のテストであり、音声合成の速度がわずかに上がることを確認するためのものです。"
    long_res = calculate_adaptive_prosody(long_text, emotion="gentle")
    assert long_res["speed"] == pytest.approx(base["speed"] + 0.03, abs=1e-4)

    # Stutter start / repeat
    stutter = calculate_adaptive_prosody("あ、あの、べ、別にそんなことないから", emotion="gentle")
    assert stutter["temperature"] > base["temperature"]
    assert stutter["speed"] > base["speed"]


def test_calculate_adaptive_prosody_respects_explicit_base_params() -> None:
    res = calculate_adaptive_prosody(
        "本当ですか！？…あ、あの！",
        emotion="angry",
        base_params={
            "speed_factor": 1.05,
            "temp": 0.77,
            "top_k": 25,
            "top_p": 0.88,
            "fragment_interval": 0.45,
        },
    )
    assert res["speed"] == 1.05
    assert res["temperature"] == 0.77
    assert res["top_k"] == 25
    assert res["top_p"] == 0.88
    assert res["fragment_interval"] == 0.45
    assert not math.isnan(res["speed"])
