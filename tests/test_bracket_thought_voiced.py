"""A whole line in brackets that ends with ！ or ？ is the character's thought, said aloud, not a stage direction."""

import pytest

from galgame2voice.utils.japanese_phonetics import normalize_japanese_for_tts


def test_precondition_same_words_without_end_mark_are_a_gesture():
    # Setup: the action-word branch is what silences these, and a bare gesture stays silent.
    assert normalize_japanese_for_tts("（ため息）") == ""
    assert normalize_japanese_for_tts("（待って）") == "待って"
    # A manner cue stays a gesture even with a stray ！.
    assert normalize_japanese_for_tts("（照れながら！）") == ""
    assert normalize_japanese_for_tts("（嬉しそうに！）") == ""


@pytest.mark.parametrize("text", [
    "（元気出して！）",
    "（目、合っちゃった！）",
    "（泣いてるの？）",
    "（声が出ない！）",
    "（怒ってる？）",
])
def test_a_bracketed_thought_with_a_sentence_end_is_voiced(text):
    assert normalize_japanese_for_tts(text) == text[1:-1]
