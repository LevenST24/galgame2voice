"""The keyword fallback must not read a negated or flipped keyword as that emotion.
Its result picks the line's reference audio, sprite face and prosody."""
import json

import pytest

from galgame2voice.services.emotion_classifier import classify_emotion, detect_emotion_cue
from galgame2voice.services.streaming_parser import StreamingBilingualParser
from galgame2voice.utils.japanese_phonetics import extract_stage_directions_and_emotion


@pytest.mark.parametrize(
    "zh, ja",
    [
        ("我一点也不开心。", "全然嬉しくない。"),
        ("你这样我很不高兴！", ""),
        ("我不太开心。", ""),
        ("我不是太开心。", ""),
        ("我不是特别开心。", ""),
        ("", "嬉しくない。"),
    ],
)
def test_negated_happy_is_not_happy(zh, ja):
    assert classify_emotion(zh, ja) != "happy"


@pytest.mark.parametrize("zh", ["她苦笑了一下。", "他冷笑着说：滚。", "别嘲笑我。"])
def test_bitter_or_cold_smile_is_not_happy(zh):
    assert classify_emotion(zh, "") != "happy"


def test_cold_smile_reads_as_cool():
    assert classify_emotion("他冷笑着说。", "") == "cool"


def test_gentle_smile_is_gentle():
    assert classify_emotion("她微笑着看你。", "") == "gentle"


@pytest.mark.parametrize(
    "zh, ja",
    [
        ("别难过了。", "悲しまないで。"),
        ("我不难过。", "悲しくないよ。"),
        ("别生气嘛。", "怒らないでよ。"),
        ("我没生气。", "怒ってないよ。"),
    ],
)
def test_comforting_lines_are_not_read_as_the_negated_emotion(zh, ja):
    assert classify_emotion(zh, ja) not in {"sad", "angry"}


def test_negated_shy_in_japanese_is_not_shy():
    assert classify_emotion("我不害羞。", "恥ずかしくない。") != "shy"


@pytest.mark.parametrize(
    "zh, expected",
    [("我今天特别开心！", "happy"), ("我特别难过。", "sad"), ("我特别不开心。", "sad")],
)
def test_tebie_intensifier_is_not_treated_as_negation(zh, expected):
    assert classify_emotion(zh, "") == expected


def test_unhappy_reads_as_sad():
    assert classify_emotion("我好不开心。", "") == "sad"


@pytest.mark.parametrize(
    "zh, expected",
    [("太好了，我好开心！", "happy"), ("哈哈，真好笑。", "happy"), ("我好难过。", "sad"), ("我生气了！", "angry")],
)
def test_plain_keywords_still_match(zh, expected):
    assert classify_emotion(zh, "") == expected


def test_keyword_counts_when_one_occurrence_is_affirmed():
    assert detect_emotion_cue("不是不开心，是真的开心。") == "happy"
    assert detect_emotion_cue("我不太开心，但见到你还是开心。") == "happy"
    assert detect_emotion_cue("她先是苦笑，后来真的笑了。") == "happy"
    assert detect_emotion_cue("别哭，我很开心。") == "happy"


def test_streamed_line_without_emotion_is_not_happy_when_negated():
    parser = StreamingBilingualParser()
    reply = {"lines": [{"zh": "我一点也不高兴。", "ja": "全然嬉しくない。"}]}
    parser.feed_chunk(json.dumps(reply, ensure_ascii=False))
    parser.finalize()
    assert parser.normalized_lines()[0]["emotion"] != "happy"


def test_double_negated_unhappy_is_not_sad():
    assert classify_emotion("我不是不开心，只是有点累。", "") != "sad"


def test_negated_fennu_is_not_angry():
    assert classify_emotion("我不愤怒。", "") != "angry"


@pytest.mark.parametrize("text, emotion", [
    ("（不开心）你走吧。", "happy"), ("（一点也不害羞）怎样？", "shy"), ("【不生气】好吧。", "angry"),
    ("（不再难过）谢谢你。", "sad"), ("（没有生气）嗯。", "angry"),
    ("(not happy) Fine.", "happy"), ("(unhappy) Fine.", "happy"), ("(no longer sad) Thanks.", "sad"),
])
def test_a_negated_tag_is_not_that_feeling(text, emotion):
    assert detect_emotion_cue(text, "") != emotion


@pytest.mark.parametrize("text, emotion", [
    ("（开心）耶！", "happy"), ("（特别开心）太好了！", "happy"), ("【害羞】那个……", "shy"),
    ("(happy) Yes!", "happy"), ("(very happy) Yes!", "happy"),
])
def test_a_plain_tag_still_sets_the_feeling(text, emotion):
    assert detect_emotion_cue(text, "") == emotion


@pytest.mark.parametrize("text, emotion", [
    ("（不开心）你走吧。", "happy"), ("（一点也不害羞）怎样？", "shy"), ("【不生气】好吧。", "angry"),
    ("（不再难过）谢谢你。", "sad"), ("（没有生气）嗯。", "angry"), ("(not angry) Fine.", "angry"),
])
def test_stage_direction_extractor_skips_negated_tags(text, emotion):
    _, inferred = extract_stage_directions_and_emotion(text)
    assert inferred != emotion


@pytest.mark.parametrize("raw_reply, sentence, emotion", [
    (json.dumps({"chinese": "（不开心）你走吧。", "japanese": "行ってよ。"}, ensure_ascii=False), "行ってよ。", "happy"),
    (json.dumps({"chinese": "（一点也不害羞）怎样？", "japanese": "どう？"}, ensure_ascii=False), "どう？", "shy"),
    (json.dumps({"chinese": "【不生气】好吧。", "japanese": "いいよ。"}, ensure_ascii=False), "いいよ。", "angry"),
    (json.dumps({"chinese": "（不再难过）谢谢你。", "japanese": "ありがとう。"}, ensure_ascii=False), "ありがとう。", "sad"),
    ("（没有生气）うん。", "うん。", "angry"),
])
def test_streaming_dynamic_tts_options_skips_negated_tags(raw_reply, sentence, emotion):
    parser = StreamingBilingualParser()
    parser.feed_chunk(raw_reply)
    parser.finalize()
    opts = parser.get_dynamic_tts_options(base_options={}, adaptive_enabled=True, sentence_text=sentence)
    assert opts.get("emotion") != emotion
