"""An English stage direction the model slips into a Japanese line is not read aloud."""

import json

import pytest

from galgame2voice.services.streaming_parser import StreamingBilingualParser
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
    ("(sigh)もう", "もう"), ("*blushes* ありがと", "ありがと"), ("(happy)やった！", "やった！"), ("(reaches out)ねえ", "ねえ"),
    ("(OK)", "OK"), ("(I love you)", "I love you"), ("(she loves you)", "she loves you"),
    ("(Happy Birthday)", "Happy Birthday"), ("(Take care)", "Take care"), ("(Hold on)", "Hold on"),
    ("(Look at me)", "Look at me"), ("(reache out)", "reache out"),
])
def test_a_one_word_cue_is_still_dropped_and_other_english_is_still_voiced(text, spoken):
    assert normalize_japanese_for_tts(text) == spoken


@pytest.mark.parametrize("payload", [
    json.dumps({"chinese": "嗯", "japanese": "(nods, smiling)うん"}, ensure_ascii=False),
    "中文：嗯\n日文：*nods, smiling* うん",
])
def test_streamed_legacy_reply_keeps_comma_stage_cue_whole(payload):
    parser = StreamingBilingualParser()
    emitted = []
    for i in range(0, len(payload), 3):
        emitted += parser.feed_chunk(payload[i:i + 3])[1]
    emitted += parser.finalize()[2]
    voiced = [normalize_japanese_for_tts(s) for s in emitted if normalize_japanese_for_tts(s)]
    assert voiced == ["うん"]
