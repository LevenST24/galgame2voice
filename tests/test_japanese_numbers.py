"""Number notation the voice engine would split apart is spelled out before synthesis."""

from __future__ import annotations

import pytest

from galgame2voice.utils.japanese_numbers import spell_out_japanese_numbers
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
        # 1 and 5, not 1.5 (half-width and full-width decimal point).
        ("身長の1.5倍だよ。", "身長の1点5倍だよ。"),
        ("身長の１．５倍だよ。", "身長の1点5倍だよ。"),
        # The wave dash between two numbers is read as nothing: 3 and 5人.
        ("3〜5分だけ待って。", "3から5分だけ待って。"),
        ("10時～12時なら空いてるよ。", "10時から12時なら空いてるよ。"),
        ("気温は20℃〜25℃だって。", "気温は20度から25度だって。"),
        ("今夜は-10℃〜-2℃だって。", "今夜はマイナス10度からマイナス2度だって。"),
        ("気温は-5〜5℃だって。", "気温はマイナス5から5度だって。"),
        ("確率は30%〜50%だよ。", "確率は30パーセントから50パーセントだよ。"),
        # A half-width % and a ℃ are dropped by the engine.
        ("50%オフだよ！", "50パーセントオフだよ！"),
        ("気温は-5℃だって。", "気温はマイナス5度だって。"),
        ("気温は－５．５°Ｃだって。", "気温はマイナス5点5度だって。"),
        # Hyphen between digits before ℃ is a range, not a minus sign.
        ("気温は5-10℃くらい。", "気温は5-10度くらい。"),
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
    ],
)
def test_other_text_is_left_as_written(text):
    assert normalize_japanese_for_tts(text) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # The engine drops the hyphen before 3度 as well as before 3℃, so -3度 was read as plus three degrees.
        ("気温は-3度だって。", "気温はマイナス3度だって。"),
        ("明日は－５度まで下がるよ。", "明日はマイナス5度まで下がるよ。"),
        ("今夜は-10度〜-2度だって。", "今夜はマイナス10度からマイナス2度だって。"),
        ("気温は-0.5度だよ。", "気温はマイナス0点5度だよ。"),
    ],
)
def test_minus_before_degrees_written_in_kanji_is_read(text, expected):
    assert normalize_japanese_for_tts(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        # A hyphen between numbers is a range, and 3度目 is the third time, not a temperature.
        "気温は5-10度くらい。",
        "これで-3度目の正直だね。",
    ],
)
def test_hyphen_before_kanji_degrees_that_is_not_a_minus_stays(text):
    assert normalize_japanese_for_tts(text) == text


def test_wave_dash_after_word_is_not_read_as_kara():
    assert spell_out_japanese_numbers("待って〜！") == "待って〜！"
    assert normalize_japanese_for_tts("待って〜！") == "待ってー！"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # After a counter the wave dash was read as a drawn-out vowel: 3キロー5キロ, 1時間ー2時間.
        ("3キロ〜5キロ走ったよ。", "3キロから5キロ走ったよ。"),
        ("1時間〜2時間かかるよ。", "1時間から2時間かかるよ。"),
        ("2週間～3週間だね。", "2週間から3週間だね。"),
        ("1か月〜2か月くらいかな。", "1か月から2か月くらいかな。"),
        ("3ヶ月〜6ヶ月だよ。", "3ヶ月から6ヶ月だよ。"),
        ("1万〜2万円くらいだよ。", "1万から2万円くらいだよ。"),
        ("3本〜5本ちょうだい。", "3本から5本ちょうだい。"),
        ("3つ〜5つ選んでね。", "3つから5つ選んでね。"),
        ("3メートル〜5メートルだよ。", "3メートルから5メートルだよ。"),
        ("第1話〜第3話を見たよ。", "第1話から第3話を見たよ。"),
    ],
)
def test_range_between_counted_numbers_is_read_as_kara(text, expected):
    assert normalize_japanese_for_tts(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Not a range: the wave dash after a word is still a drawn-out vowel.
        ("3人で〜すごいね！", "3人でーすごいね！"),
        ("3時だよ〜5時まで待ってね。", "3時だよー5時まで待ってね。"),
        ("3キロだよ〜！", "3キロだよー！"),
        # A sentence-final か before the wave dash is not part of a counter such as か月.
        ("3時か〜5時まで待ってね。", "3時かー5時まで待ってね。"),
        ("100円か〜200円あれば足りるよ。", "100円かー200円あれば足りるよ。"),
    ],
)
def test_wave_dash_after_word_near_numbers_is_still_drawn_out(text, expected):
    assert normalize_japanese_for_tts(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("3か月〜5か月だよ。", "3か月から5か月だよ。"),
        ("2か国〜3か国を回ったよ。", "2か国から3か国を回ったよ。"),
        ("1か所〜2か所見てきたよ。", "1か所から2か所見てきたよ。"),
    ],
)
def test_ka_before_counter_kanji_is_part_of_the_range(text, expected):
    assert normalize_japanese_for_tts(text) == expected
