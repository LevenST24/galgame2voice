"""An English stage direction the model slips into a Japanese line is not read aloud."""

import pytest

from galgame2voice.utils.japanese_phonetics import normalize_japanese_for_tts


@pytest.mark.parametrize("text,spoken", [
    ("(laughs softly)ふふ", "ふふ"), ("(looks away)別に", "別に"), ("(blushing slightly)ありがと", "ありがと"),
    ("(happily)やった！", "やった！"), ("(tilts head)なに？", "なに？"), ("(nods, smiling)うん", "うん"),
    ("*laughs softly* ふふ", "ふふ"), ("*looks away* 別に", "別に"),
    ("*leans closer* ねえ", "ねえ"), ("*holds your hand* 行こう", "行こう"), ("(takes your hand)行こう", "行こう"),
    ("*sits down* ふう", "ふう"),
    ("(she smiles) おはよう", "おはよう"), ("(he looks away)別に", "別に"), ("(rubs eyes)ふぁ…", "ふぁ…"),
    ("*wipes her tears* 大丈夫", "大丈夫"),
])
def test_an_english_direction_with_more_words_is_not_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("text,spoken", [
    ("(sigh)もう", "もう"), ("*blushes* ありがと", "ありがと"), ("(OK)", "OK"), ("(I love you)", "I love you"), ("(she loves you)", "she loves you"),
])
def test_a_one_word_cue_is_still_dropped_and_other_english_is_still_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken
