"""
The streamed reply must match the reply that is saved.

The web client builds the chat bubble (and its local history) from the
``delta_chinese`` events alone, while the database stores the parser's final
text. These tests stream replies through the same pipeline the chat stream
uses, in every chunk size, and compare the two.
"""

import json

import pytest

from galgame2voice.services.chat_pipelines.text_pipeline import TextSegmentationPipeline

REPLY_JSON = json.dumps(
    {
        "tts": {"speed": 1.0, "temp": 0.9, "emotion": "happy"},
        "chinese": "你好呀，今天过得怎么样？",
        "japanese": "こんにちは。今日はどうだった？",
    },
    ensure_ascii=False,
)
CHUNK_SIZES = (1, 2, 3, 5, 8, 13)


def _stream(text: str, chunk_size: int):
    """Returns (shown, saved_chinese, saved_japanese, voiced_sentences)."""
    pipe = TextSegmentationPipeline()
    shown = ""
    voiced: list[str] = []
    for i in range(0, len(text), chunk_size):
        delta, sentences, _ = pipe.feed_token(text[i:i + chunk_size])
        shown += delta
        voiced += sentences
    chinese, japanese, rest, tail, _ = pipe.finalize()
    return shown + rest, chinese, japanese, voiced + tail


@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
def test_plain_text_reply_is_streamed_and_saved_in_full(chunk_size):
    reply = "你好呀！今天过得怎么样？我一直在等你回来呢，快来陪我聊聊天吧。"
    shown, chinese, _, voiced = _stream(reply, chunk_size)
    assert chinese == reply
    assert shown == reply
    assert "".join(voiced) == reply


@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
def test_short_preamble_before_json_never_shows_raw_json(chunk_size):
    shown, chinese, japanese, _ = _stream("好的～\n```json\n" + REPLY_JSON + "\n```", chunk_size)
    assert chinese == "你好呀，今天过得怎么样？"
    assert japanese == "こんにちは。今日はどうだった？"
    assert shown == chinese


@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
def test_long_preamble_is_followed_by_the_whole_reply(chunk_size):
    preamble = "好的，我会按照你要求的格式来回复："
    shown, chinese, _, _ = _stream(preamble + "\n" + REPLY_JSON, chunk_size)
    assert chinese == "你好呀，今天过得怎么样？"
    assert shown == chinese
    assert preamble not in shown
    assert "{" not in shown


@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
@pytest.mark.parametrize(
    "reply",
    [
        "中文：你好呀，今天过得怎么样？\n日文：こんにちは、今日はどうだった？",
        "Chinese: 你好呀，今天过得怎么样？\nJapanese: こんにちは、今日はどうだった？",
        "中文：你好呀，今天过得怎么样？\n日语：こんにちは、今日はどうだった？",
        "中文：你好呀，今天过得怎么样？\n日本語：こんにちは、今日はどうだった？",
        "**中文：** 你好呀，今天过得怎么样？\n**日文：** こんにちは、今日はどうだった？",
        "**中文**：你好呀，今天过得怎么样？\n**日语**：こんにちは、今日はどうだった？",
        "【中文】你好呀，今天过得怎么样？\n【日文】こんにちは、今日はどうだった？",
        "- 中文：你好呀，今天过得怎么样？\n- 日文：こんにちは、今日はどうだった？",
        "1. **中文：** 你好呀，今天过得怎么样？\n2. **日文：** こんにちは、今日はどうだった？",
        "<think>ok</think>\n1. **中文：** 你好呀，今天过得怎么样？\n2. **日文：** こんにちは、今日はどうだった？",
        "【中文】：你好呀，今天过得怎么样？\n【日文】：こんにちは、今日はどうだった？",
        "**中文翻译**：你好呀，今天过得怎么样？\n**日文原文**：こんにちは、今日はどうだった？",
        "### 中文\n你好呀，今天过得怎么样？\n### 日文\nこんにちは、今日はどうだった？",
        "## 中文：\n你好呀，今天过得怎么样？\n\n## 日语：\nこんにちは、今日はどうだった？",
        "### 中文：你好呀，今天过得怎么样？\n### 日文：こんにちは、今日はどうだった？",
    ],
)
def test_japanese_label_does_not_leak_into_the_chinese_bubble(reply, chunk_size):
    shown, chinese, japanese, voiced = _stream(reply, chunk_size)
    assert chinese == "你好呀，今天过得怎么样？"
    assert shown == chinese
    assert japanese == "こんにちは、今日はどうだった？"
    assert "".join(voiced) == japanese


@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
def test_japanese_labeled_first_does_not_voice_the_chinese(chunk_size):
    reply = "日文：こんにちは、今日はどうだった？\n中文：你好呀，今天过得怎么样？"
    shown, chinese, japanese, voiced = _stream(reply, chunk_size)
    assert chinese == "你好呀，今天过得怎么样？"
    assert shown == chinese
    assert japanese == "こんにちは、今日はどうだった？"
    assert "".join(voiced) == japanese


@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
@pytest.mark.parametrize(
    "reply",
    [
        "中文：早上好！\n日文：おはよう！\n中文：今天去哪？\n日文：今日はどこ行く？",
        "日文：おはよう！\n中文：早上好！\n日文：今日はどこ行く？\n中文：今天去哪？",
        "**中文**：早上好！\n\n**日文**：おはよう！\n\n**中文**：今天去哪？\n\n**日文**：今日はどこ行く？",
    ],
)
def test_labels_repeated_line_by_line_keep_every_line(reply, chunk_size):
    shown, chinese, japanese, voiced = _stream(reply, chunk_size)
    assert "早上好！" in chinese and "今天去哪？" in chinese
    assert "中文" not in chinese and "日文" not in chinese
    assert shown == chinese
    assert voiced == ["おはよう！", "今日はどこ行く？"]
    assert japanese.split() == voiced


@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
@pytest.mark.parametrize(
    "reply",
    [
        "中文翻译：早上好呀，今天也要加油哦！\n日文原文：おはよう、今日も頑張ろうね！",
        "日语：おはよう、今日も頑張ろうね！\n中文翻译：早上好呀，今天也要加油哦！",
        "中文：早上好呀，今天也要加油哦！\n日文（Japanese）：おはよう、今日も頑張ろうね！",
        "（中文）早上好呀，今天也要加油哦！\n（日文）おはよう、今日も頑張ろうね！",
        "早上好呀，今天也要加油哦！\n日文：おはよう、今日も頑張ろうね！",
        "早上好呀，今天也要加油哦！\n\n**日语**：おはよう、今日も頑張ろうね！",
    ],
)
def test_other_ways_to_label_the_two_parts(reply, chunk_size):
    shown, chinese, japanese, voiced = _stream(reply, chunk_size)
    assert chinese == "早上好呀，今天也要加油哦！"
    assert shown == chinese
    assert japanese == "おはよう、今日も頑張ろうね！"
    assert "".join(voiced) == japanese


@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
@pytest.mark.parametrize(
    ("reply", "expected_ch", "expected_ja"),
    [
        (
            "中文：今天学了两门课：\n- 日语听力\n- 英语口语\n日文：今日は二つの授業を受けました。",
            "今天学了两门课：\n- 日语听力\n- 英语口语",
            "今日は二つの授業を受けました。",
        ),
        (
            "<think>ok</think>我今天学了两门课，特别开心：\n1. 中文写作\n2. 日语听力",
            "我今天学了两门课，特别开心：\n1. 中文写作\n2. 日语听力",
            "我今天学了两门课，特别开心：\n1. 中文写作\n2. 日语听力",
        ),
        (
            "<think>ok</think>\n早上好呀，今天天气真不错，我们一起加油哦！\n- 日文：おはよう！",
            "早上好呀，今天天气真不错，我们一起加油哦！",
            "おはよう！",
        ),
        (
            "<think>ok</think>\n早上好呀，今天天气真不错，我们一起加油哦！\n1. 日文：おはよう！",
            "早上好呀，今天天气真不错，我们一起加油哦！",
            "おはよう！",
        ),
        (
            "**中文**：*轻轻一笑* 早上好呀！\n**日文**：*ふふっ* おはよう！",
            "（轻轻一笑） 早上好呀！",
            "（ふふっ） おはよう！",
        ),
        (
            "**中文**：**太好了！**\n**日文**：**やった！**",
            "太好了！",
            "やった！",
        ),
        (
            '{"chinese": "我最喜欢的课是日语：今天上了第一节课！", "japanese": "一番好きな授業は日本語です。',
            "我最喜欢的课是日语：今天上了第一节课！",
            "一番好きな授業は日本語です。",
        ),
        (
            "中文：\n日文：こんにちは！",
            "こんにちは！",
            "こんにちは！",
        ),
    ],
)
def test_label_normalization_preserves_lists_emphasis_and_truncated_json(reply, expected_ch, expected_ja, chunk_size):
    from galgame2voice.services.chat_pipelines.line_scanner import show_asterisk_actions

    shown, chinese, japanese, voiced = _stream(reply, chunk_size)
    assert chinese == expected_ch
    assert shown == chinese
    assert japanese == expected_ja
    assert "".join(show_asterisk_actions("".join(voiced)).split()) == "".join(expected_ja.split())


@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
def test_chinese_ending_like_a_label_is_still_shown(chunk_size):
    reply = "中文：我们约好下个星期日"
    shown, chinese, _, _ = _stream(reply, chunk_size)
    assert chinese == "我们约好下个星期日"
    assert shown == chinese


@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
@pytest.mark.parametrize(
    ("reply", "expected_zh", "expected_ja"),
    [
        (
            "**你好呀**，今天过得怎么样？我**真的**好想你。",
            "你好呀，今天过得怎么样？我真的好想你。",
            "你好呀，今天过得怎么样？我真的好想你。",
        ),
        (
            "**你好呀**，2*3=6，我**真的**好想你。",
            "你好呀，2*3=6，我真的好想你。",
            "你好呀，2*3=6，我真的好想你。",
        ),
        (
            "中文：**你好呀**，今天过得怎么样？我**真的**好想你。\n日文：こんにちは。",
            "你好呀，今天过得怎么样？我真的好想你。",
            "こんにちは。",
        ),
        (
            "中文：**你好呀**，今天过得怎么样？\n日文：**こんにちは**。今日は**いい天気**ですね。",
            "你好呀，今天过得怎么样？",
            "こんにちは。今日はいい天気ですね。",
        ),
        (
            "**你好呀**，今天天气真好【**こんにちは**、いい天気ですね。】我们出去玩吧！",
            "你好呀，今天天气真好我们出去玩吧！",
            "こんにちは、いい天気ですね。",
        ),
    ],
)
def test_plain_text_reply_keeps_no_bold_markers(reply, expected_zh, expected_ja, chunk_size):
    # The finished reply replaces the streamed text in the dialogue box.
    # For a Chinese-only fallback reply, japanese must equal chinese so the ADV
    # dialogue box, backlog and home screen suppress the duplicate subtitle line.
    _, chinese, japanese, voiced = _stream(reply, chunk_size)
    assert chinese == expected_zh
    assert japanese == expected_ja
    assert "".join(voiced).replace("**", "") == expected_ja


@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
def test_bracketed_stage_direction_in_plain_text_is_not_the_voice_line(chunk_size):
    reply = "【微笑】你好呀，今天也辛苦了，要不要一起喝杯茶？"
    shown, chinese, japanese, voiced = _stream(reply, chunk_size)
    assert chinese == "你好呀，今天也辛苦了，要不要一起喝杯茶？"
    assert shown == chinese
    # Not just 微笑 with the reply itself left silent.
    assert japanese == chinese
    assert "".join(voiced) == chinese


@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
@pytest.mark.parametrize(
    ("reply", "expected_text", "expected_emotion"),
    [
        ("【害羞】你好呀，今天也辛苦了，要不要一起喝杯茶？", "你好呀，今天也辛苦了，要不要一起喝杯茶？", "shy"),
        ("【生气】别闹了，快去吃饭吧。", "别闹了，快去吃饭吧。", "angry"),
    ],
)
def test_bracketed_emotion_tag_in_plain_text_preserves_emotion(reply, expected_text, expected_emotion, chunk_size):
    pipe = TextSegmentationPipeline()
    shown = ""
    voiced: list[str] = []
    for i in range(0, len(reply), chunk_size):
        delta, sentences, _ = pipe.feed_token(reply[i:i + chunk_size])
        shown += delta
        voiced += sentences
    chinese, japanese, rest, tail, emotion = pipe.finalize()
    assert chinese == expected_text
    assert shown + rest == expected_text
    assert japanese == expected_text
    assert "".join(voiced + tail) == expected_text
    assert emotion == expected_emotion


@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
@pytest.mark.parametrize(
    ("reply", "expected_text", "expected_emotion"),
    [
        ("【ため息】今天也辛苦了，早点休息吧。", "今天也辛苦了，早点休息吧。", "sad"),
        ("【恥ずかしい】見ないでください……", "見ないでください……", "shy"),
        ("【ツンデレ】べ、別にアンタのためじゃないわよ！", "べ、別にアンタのためじゃないわよ！", "tsundere"),
    ],
)
def test_japanese_bracketed_stage_cue_in_plain_text_is_not_the_voice_line(
    reply, expected_text, expected_emotion, chunk_size
):
    pipe = TextSegmentationPipeline()
    shown = ""
    voiced: list[str] = []
    for i in range(0, len(reply), chunk_size):
        delta, sentences, _ = pipe.feed_token(reply[i:i + chunk_size])
        shown += delta
        voiced += sentences
    chinese, japanese, rest, tail, emotion = pipe.finalize()
    assert chinese == expected_text
    assert shown + rest == expected_text
    assert japanese == expected_text
    assert "".join(voiced + tail) == expected_text
    assert emotion == expected_emotion


@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
def test_bracketed_japanese_in_plain_text_is_voiced_not_shown(chunk_size):
    reply = "你好呀，今天天气真好【こんにちは、いい天気ですね。】我们出去玩吧，好不好呀？"
    shown, chinese, japanese, _ = _stream(reply, chunk_size)
    assert chinese == "你好呀，今天天气真好我们出去玩吧，好不好呀？"
    assert shown == chinese
    assert japanese == "こんにちは、いい天気ですね。"


@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
def test_plain_text_with_a_brace_is_kept_whole(chunk_size):
    reply = "我今天学了一个新的颜文字{^_^}，送给你，希望你每天都开心快乐哦！"
    shown, chinese, _, _ = _stream(reply, chunk_size)
    assert chinese == reply
    assert shown == reply


def test_null_chinese_field_does_not_break_finalize():
    shown, chinese, japanese, voiced = _stream('{"chinese": null, "japanese": "こんにちは。"}', 4)
    assert chinese == ""
    assert shown == ""
    assert japanese == "こんにちは。"
    assert voiced == ["こんにちは。"]


@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"chinese": "", "japanese": ""}', ("", "")),
        ("就是一句普通的中文回复，没有按格式输出。", ("就是一句普通的中文回复，没有按格式输出。",) * 2),
        (REPLY_JSON, ("你好呀，今天过得怎么样？", "こんにちは。今日はどうだった？")),
    ],
)
def test_streamed_reply_never_shows_or_saves_raw_json(raw, expected, chunk_size):
    shown, chinese, japanese, _ = _stream(raw, chunk_size)
    assert (chinese, japanese) == expected
    assert shown == chinese


LINES = [
    {"index": 900, "zh": '你好，"小猫"。\\路径\n下一句😀', "ja": 'こんにちは、猫です。次です。😀',
     "emotion": "shy", "act": {"face": "smile", "motion": "nod", "blush": False}},
    {"zh": "再见。", "ja": "さようなら。", "emotion": "cool", "act": {"fx": None}},
]
ZH = "".join(line["zh"] for line in LINES)
JA = "".join(line["ja"] for line in LINES)


def reply(lines=LINES, *, ascii=False):
    return json.dumps({"tts": {"speed": 1.05, "temp": 0.95, "emotion": "gentle"}, "lines": lines}, ensure_ascii=ascii)


@pytest.mark.parametrize("ascii", [False, True])
@pytest.mark.parametrize(("prefix", "suffix"), [
    ("", ""), ("```json\n", "\n```"), ("好的～\n", ""), ("说明\n```json\n", "\n```\n尾声不属于回复"),
])
def test_side_channel_at_every_split(ascii, prefix, suffix):
    raw = prefix + reply(ascii=ascii) + suffix
    for split in range(len(raw) + 1):
        pipe = TextSegmentationPipeline()
        shown = ""
        for token in (raw[:split], raw[split:]):
            delta, sentences, _ = pipe.feed_token(token)
            shown += delta
            assert sentences == []
        zh, ja, rest, sentences, _ = pipe.finalize()
        assert (zh, ja, shown + rest, sentences) == (ZH, JA, ZH, [])
        assert [line["index"] for line in pipe.parser.normalized_lines()] == [0, 1]
        assert pipe.parser.normalized_lines()[0]["act"] == LINES[0]["act"]


@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
@pytest.mark.parametrize(
    "raw",
    [
        "给你一段代码：\n```python\nd = {\"name\": \"test\"}\nprint(d)\n```\n试试看吧！",
        "配置写成 {\"host\": \"127.0.0.1\", \"port\": 8080}，改完保存即可。",
        "{\"host\": \"127.0.0.1\", \"port\": 8080}",
    ],
)
def test_plain_text_with_embedded_non_reply_json_is_preserved(raw, chunk_size):
    shown, chinese, japanese, _ = _stream(raw, chunk_size)
    assert chinese
    assert shown == chinese
    assert japanese == chinese
    assert "test" in chinese or "8080" in chinese


@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
@pytest.mark.parametrize(
    "japanese_text",
    [
        "「待って！」って言ったのに、行っちゃった。",
        "『待って！』って言ったのに、行っちゃった。",
        "“待って！”って言ったのに、行っちゃった。",
        '"待って！"って言ったのに、行っちゃった。',
        "「ねえ！待って！」って言ったのに、行っちゃった。",
    ],
)
def test_quoted_speech_is_voiced_with_its_verb(japanese_text, chunk_size):
    reply = json.dumps({"chinese": "你说了「等等！」，可还是走了。", "japanese": japanese_text},
                       ensure_ascii=False)
    _, _, japanese, voiced = _stream(reply, chunk_size)
    assert "".join(voiced) == japanese
    assert not any(sentence.startswith(("って", "」", "』", "”", '"って')) for sentence in voiced)


@pytest.mark.parametrize("chunk_size", CHUNK_SIZES)
def test_multi_sentence_quote_does_not_emit_orphan_closing_bracket(chunk_size):
    reply = json.dumps({"chinese": "「早上好！你好吗？」", "japanese": "「おはよう！元気？」"}, ensure_ascii=False)
    _, _, japanese, voiced = _stream(reply, chunk_size)
    assert "".join(voiced) == japanese
    assert voiced == ["「おはよう！", "元気？」"]
