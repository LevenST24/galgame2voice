import pytest

from galgame2voice.utils.japanese_phonetics import normalize_japanese_for_tts


@pytest.mark.parametrize(
    ("line", "spoken"),
    [
        ("おはよ〜！", "おはよー！"),
        ("もう～、知らないっ！", "もうー、知らないっ！"),
        ("ありがと〜〜！！", "ありがとー！！"),
        ("好き~", "好きー"),
        ("えへへ～ありがと", "えへへーありがと"),
    ],
)
def test_wave_dash_after_a_word_is_a_drawn_out_vowel(line, spoken):
    assert normalize_japanese_for_tts(line) == spoken


def test_wave_dash_with_no_word_before_it_is_not_sent_to_the_voice():
    assert "〜" not in normalize_japanese_for_tts("〜だよね")


@pytest.mark.parametrize(
    ("line", "spoken"),
    [
        ("「おはよう」って言ったでしょ！", "おはようって言ったでしょ！"),
        ("『秘密』だよ", "秘密だよ"),
        ("“大好き”だよ", "大好きだよ"),
        ('"引用"だよ', "引用だよ"),
    ],
)
def test_quote_marks_are_not_sent_to_the_voice(line, spoken):
    assert normalize_japanese_for_tts(line) == spoken


def test_apostrophe_in_an_english_word_stays():
    assert normalize_japanese_for_tts("I'm fine だよ") == "I'm fine だよ"
    assert normalize_japanese_for_tts("I’m fine だよ") == "I'm fine だよ"
    assert normalize_japanese_for_tts("‘hello’ だよ") == "hello だよ"


@pytest.mark.parametrize(
    ("line", "spoken"),
    [
        ("（えへへ〜）おはよう", "おはよう"),
        ("お兄ちゃん（はぁと〜）", "お兄ちゃん"),
        ("お兄～", "おにいー"),
        ("美羽〜", "みうー"),
        ("見てね https://example.com/a~b だよ", "見てね だよ"),
    ],
)
def test_wave_dash_does_not_break_stage_cues_names_or_urls(line, spoken):
    assert normalize_japanese_for_tts(line) == spoken


@pytest.mark.parametrize(
    ("line", "spoken"),
    [
        ("Ａ〜Ｂ", "Ａ、Ｂ"),
        ("３〜５分だよ", "3から5分だよ"),
        ("１・２・３", "1、2、3"),
        ("Ａ・Ｂ", "Ａ、Ｂ"),
    ],
)
def test_fullwidth_alphanumerics_keep_pause_for_wave_dash_and_middle_dot(line, spoken):
    assert normalize_japanese_for_tts(line) == spoken


@pytest.mark.parametrize(
    ("line", "spoken"),
    [
        ("えっと・・・", "えっと…"),
        ("そう･･･なの？", "そう…なの？"),
        ("アリス・マーガトロイドです", "アリス、マーガトロイドです"),
        ("（´・ω・｀）しょんぼり", "しょんぼり"),
    ],
)
def test_middle_dots_are_said_as_pauses(line, spoken):
    assert normalize_japanese_for_tts(line) == spoken
