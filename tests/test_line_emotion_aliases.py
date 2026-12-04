"""A lines-mode reply that writes its emotion in Chinese keeps it (生气 -> angry),
matching the legacy parser, instead of falling back to the keyword scan."""
import json

import pytest

from galgame2voice.services.chat_pipelines.line_scanner import validate_line
from galgame2voice.services.emotion_classifier import classify_emotion, extract_bracketed_emotion
from galgame2voice.services.streaming_parser import StreamingBilingualParser


@pytest.mark.parametrize(
    ("label", "expected"),
    [("生气", "angry"), ("开心", "happy"), ("害羞", "shy"), ("傲娇", "tsundere"), (" 难过 ", "sad")],
)
def test_validate_line_maps_emotion_aliases(label, expected):
    line, issues = validate_line({"zh": "你到底去哪了？", "ja": "どこに行ってたの？", "emotion": label})
    assert line is not None
    assert line.emotion == expected
    assert not any("emotion" in issue for issue in issues)


def test_streamed_line_keeps_chinese_emotion():
    parser = StreamingBilingualParser()
    reply = {"lines": [{"zh": "你到底去哪了？", "ja": "どこに行ってたの？", "emotion": "生气"}]}
    parser.feed_chunk(json.dumps(reply, ensure_ascii=False))
    parser.finalize()
    assert parser.normalized_lines()[0]["emotion"] == "angry"


def test_unknown_emotion_is_still_rejected():
    line, issues = validate_line({"zh": "测试", "emotion": "unknown_emo"})
    assert line is not None
    assert line.emotion is None
    assert any("emotion" in issue for issue in issues)


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("excited", "happy"), ("Embarrassed", "shy"), ("worried", "sad"), ("annoyed", "angry"),
        ("jealous", "tsundere"), ("calm", "gentle"), ("担心", "sad"), ("紧张", "shy"), ("吃醋", "tsundere"),
    ],
)
def test_common_labels_outside_the_seven_keep_their_feeling(label, expected):
    line, _ = validate_line({"zh": "嗯。", "ja": "うん。", "emotion": label})
    assert line.emotion == expected


@pytest.mark.parametrize(
    ("text", "expected_emotion"),
    [
        ("(uncaring) 随你便。", "cool"),
        ("(scaring) 吵死了！", "angry"),
        ("(abnormal) 吵死了！", "angry"),
        ("(bartender) 好开心！", "happy"),
        ("(smuggling) 别看我", "shy"),
    ],
)
def test_english_aliases_do_not_hijack_longer_bracketed_words(text, expected_emotion):
    emo, cleaned = extract_bracketed_emotion(text)
    assert emo is None
    assert cleaned == text
    assert classify_emotion(text) == expected_emotion


@pytest.mark.parametrize(
    ("text", "expected_emotion"),
    [
        ("(excitedly) 太棒了！", "happy"),
        ("(nervously) 那个……", "shy"),
        ("(slightly annoyed) 真是的。", "angry"),
        ("（有点担心）你没事吧？", "sad"),
    ],
)
def test_bracketed_aliases_still_match_whole_words_and_cjk_phrases(text, expected_emotion):
    emo, _ = extract_bracketed_emotion(text)
    assert emo == expected_emotion


def _stream_lines(reply):
    parser = StreamingBilingualParser()
    raw = json.dumps(reply, ensure_ascii=False)
    for i in range(0, len(raw), 5):
        parser.feed_chunk(raw[i:i + 5])
    parser.finalize()
    return parser.normalized_lines()


@pytest.mark.parametrize(
    ("line_extra", "expected"),
    [
        ({"emotion": "有点害羞"}, "shy"),
        ({}, "shy"),
        ({"emotion": "gentle"}, "gentle"),
        ({"emotion": "happy"}, "happy"),
    ],
)
def test_line_without_known_emotion_falls_back_to_reply_emotion(line_extra, expected):
    reply = {
        "tts": {"speed": 1.0, "emotion": "shy"},
        "lines": [{"zh": "那个……你能陪我一起回家吗？", "ja": "あの……一緒に帰ってくれる？", **line_extra}],
    }
    assert _stream_lines(reply)[0]["emotion"] == expected
