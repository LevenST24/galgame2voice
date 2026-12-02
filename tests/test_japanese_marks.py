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
