"""Unit tests for Japanese punctuation marks and number normalization."""

from __future__ import annotations

import pytest

from galgame2voice.utils.japanese_marks import drop_quote_marks, read_middle_dots, read_wave_dash
from galgame2voice.utils.japanese_numbers import spell_out_japanese_numbers


class TestReadWaveDash:
    def test_no_wave_dash_returns_unchanged(self) -> None:
        assert read_wave_dash("おはようございます。") == "おはようございます。"

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("おはよ〜", "おはよー"),
            ("もう～", "もうー"),
            ("好き~~", "好きー"),
            ("えー〜", "えーー"),
            ("様々〜", "様々ー"),
            ("〇〇〜", "〇〇ー"),
        ],
    )
    def test_drawn_out_vowel_after_japanese(self, text: str, expected: str) -> None:
        assert read_wave_dash(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("A~B", "A、B"),
            ("1〜2", "1、2"),
            ("Ａ～Ｂ", "Ａ、Ｂ"),
        ],
    )
    def test_wave_dash_between_non_japanese_vocals_becomes_pause(self, text: str, expected: str) -> None:
        assert read_wave_dash(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("〜", ""),
            ("〜！", "！"),
            ("！〜", "！"),
            ("〜おはよ〜", "おはよー"),
        ],
    )
    def test_wave_dash_at_boundary_or_next_to_punctuation_removed(self, text: str, expected: str) -> None:
        assert read_wave_dash(text) == expected


class TestDropQuoteMarks:
    def test_removes_japanese_and_western_quotes(self) -> None:
        assert drop_quote_marks("「おはよう」って言ったでしょ！") == "おはようって言ったでしょ！"
        assert drop_quote_marks("『真実』と“嘘”と〝強調〟") == "真実と嘘と強調"
        assert drop_quote_marks('"Hello" and ＂World＂') == "Hello and World"

    def test_preserves_english_apostrophes_and_normalizes_curly(self) -> None:
        assert drop_quote_marks("It's don't") == "It's don't"
        assert drop_quote_marks("It’s don’t") == "It's don't"

    def test_removes_curly_apostrophe_outside_english_words(self) -> None:
        assert drop_quote_marks("‘hello’") == "hello"
        assert drop_quote_marks("あ’い") == "あい"


class TestReadMiddleDots:
    def test_no_middle_dot_returns_unchanged(self) -> None:
        assert read_middle_dots("普通の日記") == "普通の日記"

    def test_multiple_middle_dots_become_ellipsis(self) -> None:
        assert read_middle_dots("えっと・・・") == "えっと…"
        assert read_middle_dots("・・") == "…"

    def test_single_middle_dot_between_vocals_becomes_pause(self) -> None:
        assert read_middle_dots("アリス・マーガトロイド") == "アリス、マーガトロイド"
        assert read_middle_dots("A・B") == "A、B"

    def test_single_middle_dot_at_boundary_or_punctuation_removed(self) -> None:
        assert read_middle_dots("・") == ""
        assert read_middle_dots("・！") == "！"
        assert read_middle_dots("！・") == "！"


class TestSpellOutJapaneseNumbers:
    @pytest.mark.parametrize("text", ["", "こんにちは", "abc!"])
    def test_empty_or_no_digits_unchanged(self, text: str) -> None:
        assert spell_out_japanese_numbers(text) == text

    def test_no_kana_normalizes_digits_and_commas_only(self) -> None:
        assert spell_out_japanese_numbers("１，０００ 90% -3℃ 10:30") == "1000 90% -3℃ 10:30"

    def test_thousands_commas_and_fullwidth_digits(self) -> None:
        assert spell_out_japanese_numbers("１，０００円です") == "1000円です"
        assert spell_out_japanese_numbers("10,000,000円です") == "10000000円です"
        assert spell_out_japanese_numbers("1,00円です") == "1,00円です"

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("10:30です", "10時30分です"),
            ("9:00です", "9時です"),
            ("０９：０５です", "9時5分です"),
            ("24:59です", "24時59分です"),
            ("25:00です", "25:00です"),
            ("10:60です", "10:60です"),
            ("1:2:3です", "1:2:3です"),
        ],
    )
    def test_clock_time(self, text: str, expected: str) -> None:
        assert spell_out_japanese_numbers(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("1.5倍です", "1点5倍です"),
            ("１．５倍です", "1点5倍です"),
            ("3.2.15倍です", "3.2.15倍です"),
        ],
    )
    def test_decimal(self, text: str, expected: str) -> None:
        assert spell_out_japanese_numbers(text) == expected

    def test_percent(self) -> None:
        assert spell_out_japanese_numbers("50%です") == "50パーセントです"
        assert spell_out_japanese_numbers("50 ％です") == "50パーセントです"

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("-5℃です", "マイナス5度です"),
            ("−3°Cです", "マイナス3度です"),
            ("－3°ｃです", "マイナス3度です"),
            ("-3度です", "マイナス3度です"),
            ("-3度目です", "-3度目です"),
            ("25°です", "25度です"),
        ],
    )
    def test_degrees_and_minus_degrees(self, text: str, expected: str) -> None:
        assert spell_out_japanese_numbers(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("3〜5人です", "3から5人です"),
            ("10時～12時です", "10時から12時です"),
            ("3キロ〜5キロです", "3キロから5キロです"),
            ("1か月〜2か月です", "1か月から2か月です"),
            ("第1話〜第3話です", "第1話から第3話です"),
            ("-5℃〜-1℃です", "マイナス5度からマイナス1度です"),
            ("3時か〜5時です", "3時か〜5時です"),
        ],
    )
    def test_number_range(self, text: str, expected: str) -> None:
        assert spell_out_japanese_numbers(text) == expected
