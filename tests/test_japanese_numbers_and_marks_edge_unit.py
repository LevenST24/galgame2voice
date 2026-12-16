"""Edge-case unit tests for japanese_numbers and japanese_marks."""

from __future__ import annotations

import pytest

from galgame2voice.utils.japanese_marks import (
    drop_quote_marks,
    read_middle_dots,
    read_wave_dash,
)
from galgame2voice.utils.japanese_numbers import spell_out_japanese_numbers


class TestSpellOutJapaneseNumbersEdgeCases:
    @pytest.mark.parametrize(
        "text",
        [
            "",
            "こんにちは",
            "🌸✨🎵",
            "   \t\n  ",
        ],
    )
    def test_no_digits_returns_unchanged(self, text: str) -> None:
        assert spell_out_japanese_numbers(text) == text

    def test_chinese_only_without_kana_skips_japanese_words(self) -> None:
        # Fullwidth digits and thousands commas still normalize, but no パーセント/マイナス/時
        assert spell_out_japanese_numbers("90% -3℃ 10:30") == "90% -3℃ 10:30"
        assert spell_out_japanese_numbers("１，０００") == "1000"

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("1,000,000円です", "1000000円です"),
            ("１，２３４，５６７円です", "1234567円です"),
            ("1,23円です", "1,23円です"),
        ],
    )
    def test_large_and_malformed_thousands_commas(self, text: str, expected: str) -> None:
        assert spell_out_japanese_numbers(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("1.5倍だよ", "1点5倍だよ"),
            ("０．０５秒だよ", "0点05秒だよ"),
            ("バージョン3.2.15です", "バージョン3.2.15です"),
        ],
    )
    def test_decimals_and_dotted_versions(self, text: str, expected: str) -> None:
        assert spell_out_japanese_numbers(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("0:00だよ", "0時だよ"),
            ("24:00だよ", "24時だよ"),
            ("９：０５だよ", "9時5分だよ"),
            ("25:00だよ", "25:00だよ"),
            ("12:60だよ", "12:60だよ"),
            ("1:2:3だよ", "1:2:3だよ"),
        ],
    )
    def test_clock_time_boundaries(self, text: str, expected: str) -> None:
        assert spell_out_japanese_numbers(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("50%だよ", "50パーセントだよ"),
            ("１００％だよ", "100パーセントだよ"),
            ("12.5 %だよ", "12点5パーセントだよ"),
        ],
    )
    def test_percent_halfwidth_fullwidth_and_decimal(self, text: str, expected: str) -> None:
        assert spell_out_japanese_numbers(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("-3℃だよ", "マイナス3度だよ"),
            ("−3.5°Cだよ", "マイナス3点5度だよ"),
            ("－10°だよ", "マイナス10度だよ"),
            ("-3度だよ", "マイナス3度だよ"),
            ("-3度目だよ", "-3度目だよ"),
        ],
    )
    def test_negative_and_positive_degrees(self, text: str, expected: str) -> None:
        assert spell_out_japanese_numbers(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("3〜5人いる", "3から5人いる"),
            ("10時～12時だよ", "10時から12時だよ"),
            ("3キロ〜5キロある", "3キロから5キロある"),
            ("1か月〜2か月かかる", "1か月から2か月かかる"),
            ("第1話〜第3話まで", "第1話から第3話まで"),
            ("3時か〜5時だよ", "3時か〜5時だよ"),
        ],
    )
    def test_number_ranges_and_counters(self, text: str, expected: str) -> None:
        assert spell_out_japanese_numbers(text) == expected


class TestJapaneseMarksEdgeCases:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("", ""),
            ("こんにちは", "こんにちは"),
            ("おはよ〜", "おはよー"),
            ("もう～", "もうー"),
            ("好き~~", "好きー"),
            ("A〜B", "A、B"),
            ("1〜2", "1、2"),
            ("〜", ""),
            ("！〜！", "！！"),
        ],
    )
    def test_read_wave_dash(self, text: str, expected: str) -> None:
        assert read_wave_dash(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("", ""),
            ("「おはよう」って言った", "おはようって言った"),
            ("『秘密』“テスト”〝引用〟", "秘密テスト引用"),
            ("don’t stop", "don't stop"),
            ("it’s fine", "it's fine"),
            ("’hello’", "hello"),
        ],
    )
    def test_drop_quote_marks(self, text: str, expected: str) -> None:
        assert drop_quote_marks(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("", ""),
            ("こんにちは", "こんにちは"),
            ("えっと・・・", "えっと…"),
            ("・・", "…"),
            ("アリス・マーガトロイド", "アリス、マーガトロイド"),
            ("A・B", "A、B"),
            ("・", ""),
            ("！・！", "！！"),
        ],
    )
    def test_read_middle_dots(self, text: str, expected: str) -> None:
        assert read_middle_dots(text) == expected
