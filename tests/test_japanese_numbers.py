"""Number notation the voice engine would split apart is spelled out before synthesis."""

from __future__ import annotations

import pytest

from galgame2voice.utils.japanese_phonetics import normalize_japanese_for_tts


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # The engine splits at the comma and reads 1, then 000円.
        ("1,000円ちょうだい。", "1000円ちょうだい。"),
        ("１０,０００円だよ。", "10000円だよ。"),
        # 10 and 30 read as two numbers; 9:00 has no minutes to say.
        ("10:30に駅で待ってるね。", "10時30分に駅で待ってるね。"),
        ("９：００に起こしてね。", "9時に起こしてね。"),
        ("7:05に出発！", "7時5分に出発！"),
        # 1 and 5, not 1.5.
        ("身長の1.5倍だよ。", "身長の1点5倍だよ。"),
        # The wave dash between two numbers is read as nothing: 3 and 5人.
        ("3〜5分だけ待って。", "3から5分だけ待って。"),
        ("10時～12時なら空いてるよ。", "10時から12時なら空いてるよ。"),
        # A half-width % and a ℃ are dropped by the engine.
        ("50%オフだよ！", "50パーセントオフだよ！"),
        ("気温は-5℃だって。", "気温はマイナス5度だって。"),
    ],
)
def test_number_notation_is_spelled_out_for_the_voice(text, expected):
    assert normalize_japanese_for_tts(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "1、2、3、はい！",
        "お茶を1,2杯どう？",
        "バージョン3.2.15だよ。",
        "スコアは25:61だった。",
        "もう、知らない！",
        "待って〜！",
    ],
)
def test_other_text_is_left_as_written(text):
    assert normalize_japanese_for_tts(text) == text
