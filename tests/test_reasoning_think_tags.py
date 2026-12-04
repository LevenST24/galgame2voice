from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services import streaming_parser
from galgame2voice.services.chat_pipelines.line_scanner import LineScanner
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator
from galgame2voice.services.chat_pipelines.tts_pipeline import TtsStreamPipeline
from galgame2voice.services.streaming_parser import StreamingBilingualParser
from galgame2voice.utils.japanese_phonetics import (
    clean_japanese_parentheses,
    normalize_japanese_for_tts,
    strip_reasoning_tags,
)

_REAL_LINES = '{"lines": [{"zh": "正式台词", "ja": "本番のセリフ", "emotion": "happy"}]}'
_THINK_DRAFT = '<think>Let me format {"lines": [{"zh": "草稿", "ja": "下書き"}]}</think>\n' + _REAL_LINES
_HELLO = '{"lines": [{"zh": "你好", "ja": "こんにちは"}]}'
_SHY_REPLY = (
    '用户夸我可爱，按格式选动作 {"face": "害羞", "blush": true}，用害羞的语气回一句。\n'
    '</think>\n'
    '{"tts": {"speed": 0.9, "temp": 0.8, "emotion": "shy"}, '
    '"lines": [{"zh": "笨、笨蛋，别突然说这种话啦！", "ja": "ば、ばか、急にそんなこと言わないでよ！", "emotion": "shy"}]}'
)


def _parse_reply(raw_text):
    parser = StreamingBilingualParser()
    parser.feed_chunk(raw_text)
    zh, ja, _ = parser.finalize()
    return zh, ja, parser


def _stream_reply(*chunks):
    parser = StreamingBilingualParser()
    deltas = []
    for chunk in chunks:
        delta, _ = parser.feed_chunk(chunk)
        if delta:
            deltas.append(delta)
    zh, ja, _ = parser.finalize()
    return "".join(deltas), zh, ja, parser


def _scan_reply(*chunks):
    scanner = LineScanner()
    for chunk in chunks:
        scanner.feed(chunk)
    return scanner.finish()


def _chunks(raw, size):
    return [raw[i : i + size] for i in range(0, len(raw), size)]


@pytest.mark.parametrize(("text", "zh", "ja", "emotion"), [
    pytest.param(_THINK_DRAFT, "正式台词", "本番のセリフ", "happy", id="draft_json_in_think"),
    pytest.param("<think model='deepseek-r1-distill-qwen-32b-custom-very-long-attribute-name-here-1234567890'>"
                 'Let me draft {"lines": [{"zh": "草稿", "ja": "下書き"}]}</think>\n' + _REAL_LINES,
                 "正式台词", "本番のセリフ", None, id="long_attributes_over_64_chars"),
    pytest.param('<think>Outer thought <thought>nested thought with {"lines": [{"zh": "draft1"}]}</thought> '
                 'more outer thought with {"lines": [{"zh": "draft2"}]}</think>\n'
                 '{"lines": [{"zh": "真正的台词", "ja": "本当のセリフ", "emotion": "gentle"}]}',
                 "真正的台词", "本当のセリフ", None, id="nested_thinking"),
    pytest.param('<THINK>All caps thought</THINK>{"lines": [{"zh": "大写测试", "ja": "大文字"}]}', "大写测试", "大文字", None, id="upper_case"),
    pytest.param('<thought id="t1" class="reasoning">Thought with attributes</thought>{"lines": [{"zh": "属性测试", "ja": "属性"}]}',
                 "属性测试", "属性", None, id="attributes"),
    pytest.param('<Reasoning>Mixed case</Reasoning>{"lines": [{"zh": "混写测试", "ja": "ミックス"}]}', "混写测试", "ミックス", None, id="mixed_case"),
    pytest.param('<think></think>{"lines": [{"zh": "空标签测试", "ja": "空"}]}', "空标签测试", "空", None, id="empty_tag"),
    pytest.param('<think>one</think>\n<think>two</think>\n{"lines": [{"zh": "多思考块", "ja": "複数"}]}', "多思考块", "複数", None, id="two_blocks"),
    pytest.param("<think/>" + _HELLO, "你好", "こんにちは", None, id="self_closing"),
    pytest.param("<think />" + _HELLO, "你好", "こんにちは", None, id="self_closing_space"),
    pytest.param('<thought id="empty"/>' + _HELLO, "你好", "こんにちは", None, id="self_closing_thought_attr"),
    pytest.param("<reasoning />" + _HELLO, "你好", "こんにちは", None, id="self_closing_reasoning"),
    pytest.param('<think>外层思考开始 <thought id="t1" /> 外层思考结束</think>\n{"lines": [{"zh": "正式台词", "ja": "本番セリフ"}]}',
                 "正式台词", "本番セリフ", None, id="self_closing_nested_in_block"),
])
def test_think_blocks_before_lines_json_leave_one_real_line(text, zh, ja, emotion):
    scanned = _scan_reply(text)
    assert (scanned.format, scanned.truncated, len(scanned.lines)) == ("lines", False, 1)
    assert (scanned.lines[0].zh, scanned.lines[0].ja) == (zh, ja)
    if emotion:
        assert scanned.lines[0].emotion == emotion

    p_zh, p_ja, parser = _parse_reply(text)
    assert (p_zh, p_ja) == (zh, ja)
    assert "<think>" not in p_zh.lower() and "<thought>" not in p_zh.lower() and "<reasoning>" not in p_zh.lower()
    assert parser.line_scanner.format == "lines"
    assert parser.lines_truncated is False
    assert [(line["zh"], line["ja"]) for line in parser.normalized_lines()] == [(zh, ja)]


def test_line_scanner_feed_returns_only_the_real_line():
    assert len(LineScanner().feed(_THINK_DRAFT)) == 1


@pytest.mark.parametrize("chunks", [
    pytest.param(("<thi", 'nk>Let me format {"lines": [{"zh": "草稿"}]}', "</think>\n", _REAL_LINES), id="think_split"),
    pytest.param(("<thinki", 'ng>Let me format {"lines": [{"zh": "草稿"}]}', "</thinki", "ng>\n", _REAL_LINES), id="thinking_split"),
])
def test_line_scanner_streaming_with_split_think_tags(chunks):
    scanned = _scan_reply(*chunks)
    assert (scanned.format, scanned.truncated) == ("lines", False)
    assert [(line.zh, line.ja) for line in scanned.lines] == [("正式台词", "本番のセリフ")]


@pytest.mark.parametrize(("tag", "forbidden"), [("think", "<think>"), ("thinking", "thinking")])
def test_streaming_parser_streaming_lines_with_think_draft(tag, forbidden):
    emitted, zh, ja, parser = _stream_reply(f"<{tag}>Let me format ", '{"lines": [{"zh": "草稿", "ja": "下書き"}]}', f"</{tag}>\n", _REAL_LINES)
    assert forbidden not in emitted and "草稿" not in emitted
    assert "正式台词" in emitted
    assert (zh, ja) == ("正式台词", "本番のセリフ")
    assert [line["zh"] for line in parser.normalized_lines()] == ["正式台词"]


@pytest.mark.parametrize(("text", "zh", "ja"), [
    pytest.param("<think>先想一下怎么回答【テスト】</think>笨蛋，别突然凑过来啦！【バカ、急に近づかないでよ！】",
                 "笨蛋，别突然凑过来啦！", "バカ、急に近づかないでよ！", id="think_with_brackets"),
    pytest.param("<think>思考中...</think >笨蛋，别凑过来！【バカ、近づかないで！】", "笨蛋，别凑过来！", "バカ、近づかないで！", id="close_tag_space"),
    pytest.param("<think>思考中...</think\n>笨蛋，别凑过来！【バカ、近づかないで！】", "笨蛋，别凑过来！", "バカ、近づかないで！", id="close_tag_newline"),
    pytest.param("<think>外层 <thought>内层</thought> 外层结束</think>你好呀！【こんにちは！】", "你好呀！", "こんにちは！", id="nested"),
    pytest.param("</think>你好【こんにちは】", "你好", "こんにちは", id="orphan_close"),
    pytest.param("<think/>笨蛋！【バカ！】", "笨蛋！", "バカ！", id="self_closing"),
    pytest.param("<think>\n考え中：こんにちはと言おう\n</think>\nこんにちは！", "こんにちは！", "こんにちは！", id="single_language_fallback"),
])
def test_prose_reply_after_think_block(text, zh, ja):
    p_zh, p_ja, parser = _parse_reply(text)
    assert (p_zh, p_ja) == (zh, ja)
    assert parser.lines_truncated is False


def test_non_tag_angle_bracket_in_prose_is_kept():
    zh, _, parser = _parse_reply("温度 < 30℃")
    assert "30℃" in zh
    assert parser.lines_truncated is False


def test_streaming_parser_streaming_prose_with_think_brackets():
    emitted_text, zh, ja, _ = _stream_reply(
        "<think>先想一下", "怎么回答【テスト】", "</think>", "笨蛋，别突然凑过来啦！真是拿你没办法呢！", "【バカ、急に近づかないでよ！】",
    )
    for hidden in ("<think>", "先想一下", "テスト"):
        assert hidden not in emitted_text
    assert "笨蛋，别突然凑过来啦！" in emitted_text
    assert (zh, ja) == ("笨蛋，别突然凑过来啦！真是拿你没办法呢！", "バカ、急に近づかないでよ！")


def test_unclosed_think_tag_truncation():
    parser = StreamingBilingualParser()
    delta, _ = parser.feed_chunk("<think>还在思考中，尚未得出结论...")
    assert delta == ""
    assert parser.finalize() == ("", "", [])
    assert parser.lines_truncated is True


_UNCLOSED_OPENINGS = ("<think", "<thought", "<reasoning", "<think attr='abc'", "<thi")
_SELF_CLOSING = ("<think/>", "<think />", "<thought id='x'/>", "<reasoning />")
_STRIP = strip_reasoning_tags
_NORMALIZE = normalize_japanese_for_tts
_CLEAN = clean_japanese_parentheses
_VOCAL = TtsStreamPipeline.is_vocal_sentence


@pytest.mark.parametrize(("func", "raw", "expected"), [
    pytest.param(_STRIP, "<think>思考中</think>こんにちは", "こんにちは", id="paired_think"),
    pytest.param(_STRIP, "<thought>どうしよう…</thought>おはよう！", "おはよう！", id="paired_thought"),
    pytest.param(_STRIP, "<reasoning>reasoning block</reasoning>ありがとう", "ありがとう", id="paired_reasoning"),
    pytest.param(_STRIP, "<think>未闭合の思考内容", "", id="unclosed_think"),
    pytest.param(_STRIP, "<think class='test'>属性付き</think>テスト", "テスト", id="think_with_attr"),
    pytest.param(_STRIP, "<thinking>草稿</thinking>你好", "你好", id="paired_thinking"),
    pytest.param(_STRIP, "<Thinking mode='x'>草稿</THINKING>你好", "你好", id="thinking_case_attr"),
    pytest.param(_STRIP, "<thinking>未闭合的思考内容", "", id="unclosed_thinking"),
    pytest.param(_STRIP, "你好<thinking>草稿</thinking>世界", "你好世界", id="inline_thinking"),
    pytest.param(_STRIP, "<thinking/>你好", "你好", id="self_closing_thinking"),
    pytest.param(_STRIP, "<thinking>只有思考</thinking>", "", id="only_thinking"),
    pytest.param(_STRIP, "先想想怎么回答。</think>こんにちは", "こんにちは", id="orphan_close_think"),
    pytest.param(_STRIP, "一段</think>二段</thought>おはよう", "おはよう", id="two_orphan_closes"),
    pytest.param(_STRIP, "思考中</reasoning>ありがとう", "ありがとう", id="orphan_close_reasoning"),
    pytest.param(_STRIP, "</think>こんにちは", "こんにちは", id="leading_orphan_close"),
    pytest.param(_STRIP, "</thought >おはよう", "おはよう", id="leading_orphan_close_space"),
    pytest.param(_STRIP, "温度 <", "温度 <", id="trailing_angle_bracket"),
    pytest.param(_STRIP, "1 < 2", "1 < 2", id="less_than"),
    *[pytest.param(_STRIP, tag, "", id=f"strip_unclosed_{tag}") for tag in _UNCLOSED_OPENINGS],
    *[pytest.param(_STRIP, f"{tag}こんにちは", "こんにちは", id=f"strip_{tag}") for tag in _SELF_CLOSING],
    pytest.param(_NORMALIZE, "<think>思考中</think>こんにちは", "こんにちは", id="normalize_think"),
    pytest.param(_NORMALIZE, "<thought>どうしよう…</thought>（微笑んで）おはよう！", "おはよう！", id="normalize_thought_and_stage_cue"),
    pytest.param(_NORMALIZE, "<reasoning>reasoning block</reasoning>ありがとう", "ありがとう", id="normalize_reasoning"),
    pytest.param(_NORMALIZE, "<think>未闭合の思考内容", "", id="normalize_unclosed"),
    pytest.param(_NORMALIZE, "</think>こんにちは", "こんにちは", id="normalize_orphan_close"),
    pytest.param(_NORMALIZE, "<think>foo</think >こんにちは", "こんにちは", id="normalize_close_space"),
    pytest.param(_NORMALIZE, "<think>foo</think\n>こんにちは", "こんにちは", id="normalize_close_newline"),
    *[pytest.param(_NORMALIZE, tag, "", id=f"normalize_unclosed_{tag}") for tag in _UNCLOSED_OPENINGS],
    *[pytest.param(_NORMALIZE, f"{tag}こんにちは", "こんにちは", id=f"normalize_{tag}") for tag in _SELF_CLOSING],
    pytest.param(_CLEAN, "<think>foo</think >こんにちは", "こんにちは", id="clean_close_space"),
    *[pytest.param(_CLEAN, f"{tag}こんにちは", "こんにちは", id=f"clean_{tag}") for tag in _SELF_CLOSING],
    pytest.param(_VOCAL, "<think>Let me think about how to respond politely.</think>", False, id="vocal_only_think"),
    pytest.param(_VOCAL, "<thought>どう返答すべきか…</thought>", False, id="vocal_only_thought"),
    pytest.param(_VOCAL, "<think>思考中ですが文字数制限で途切れた", False, id="vocal_unclosed"),
    pytest.param(_VOCAL, "<think>思考中</think>こんにちは", True, id="vocal_reply_after_think"),
    pytest.param(_VOCAL, "<think>foo</think >こんにちは", True, id="vocal_close_space"),
    *[pytest.param(_VOCAL, tag, False, id=f"vocal_unclosed_{tag}") for tag in _UNCLOSED_OPENINGS],
    *[pytest.param(_VOCAL, tag, False, id=f"vocal_bare_{tag}") for tag in _SELF_CLOSING],
    *[pytest.param(_VOCAL, f"{tag}こんにちは", True, id=f"vocal_{tag}") for tag in _SELF_CLOSING],
])
def test_reasoning_tags_never_reach_speech(func, raw, expected):
    assert func(raw) is expected if isinstance(expected, bool) else func(raw) == expected


def test_long_think_block_is_not_rescanned_on_every_chunk(monkeypatch):
    """A long streamed <think> block used to make feed_chunk rescan the whole buffer on every chunk,
    so parsing time grew with the square of the thinking length."""
    scanned = []
    real = streaming_parser._RE_THINK_BLOCK_UNCLOSED

    class CountingPattern:
        def search(self, text):
            scanned.append(len(text))
            return real.search(text)

    monkeypatch.setattr(streaming_parser, "_RE_THINK_BLOCK_UNCLOSED", CountingPattern())
    parser = StreamingBilingualParser()
    parser.feed_chunk("<think>")
    for i in range(1500):
        parser.feed_chunk(f"第{i}步，先想一想。")
    parser.feed_chunk("</think>")
    parser.feed_chunk('{"lines":[{"zh":"你好","ja":"こんにちは","emotion":"happy"}]}')
    assert len(scanned) < 10
    assert parser.chinese_extracted == "你好"


@pytest.mark.parametrize("text", [
    '<think>a > b 的时候</think>{"zh":"好的","ja":"はい"}',
    "<think>先想想</thought>还在想</think>你好",
    "<THINK>草稿</Think>后面的话",
    "<<think>x</think>",
    '<think a=">">内容</think>正文',
    "前面的话<think>没有闭合",
])
def test_think_block_shortcut_gives_the_same_output_as_rescanning(monkeypatch, text):
    def feed(step):
        parser = StreamingBilingualParser()
        return [parser.feed_chunk(text[i : i + step]) for i in range(0, len(text), step)], parser.finalize()

    real = streaming_parser._strip_think_buffer

    def never_frozen(buf, is_final=False):
        effective, inside, _ = real(buf, is_final)
        return effective, inside, False

    for step in (1, 2, 3, 7):
        shortcut = feed(step)
        with monkeypatch.context() as m:
            m.setattr(streaming_parser, "_strip_think_buffer", never_frozen)
            rescanned = feed(step)
        assert shortcut == rescanned, step


@pytest.mark.parametrize("chunk_size", (1, 2, 3, 5))
def test_unmatched_close_think_with_draft_json_before_real_lines(chunk_size):
    chunks = _chunks(_SHY_REPLY, chunk_size)
    scanned = _scan_reply(*chunks)
    assert (scanned.format, scanned.truncated, len(scanned.lines)) == ("lines", False, 1)
    line = scanned.lines[0]
    assert (line.zh, line.ja, line.emotion) == ("笨、笨蛋，别突然说这种话啦！", "ば、ばか、急にそんなこと言わないでよ！", "shy")
    assert scanned.tts == {"speed": 0.9, "temp": 0.8, "emotion": "shy"}

    emitted, zh, ja, parser = _stream_reply(*chunks)
    assert emitted == zh == "笨、笨蛋，别突然说这种话啦！"
    assert ja == "ば、ばか、急にそんなこと言わないでよ！"
    assert parser.line_scanner.format == "lines"
    assert parser.lines_truncated is False


_ORPHAN_CLOSE_CASES = [
    ("plain_prose", "用户想听安慰的话，温柔一点回答吧。</think>没关系，有我在呢。", "没关系，有我在呢。", (1, 2, 3, 5), ("用户想听安慰的话", "温柔一点回答吧", "</think>")),
    ("multiple_orphan_closes", "第一段思考</think>第二段思考</think>正式回复。", "正式回复。", (1, 3, 5), ("第一段思考", "第二段思考")),
    ("long_middle_thinking", "第一段思考</think>第二段思考，再斟酌一下怎么温柔安慰用户吧</think>没关系，有我在呢。", "没关系，有我在呢。", (3,), ("第一段思考", "第二段思考", "</thin", "</think")),
    ("nested_paired_inside_orphan", "外层思考 <think>内层草稿</think> 继续外层思考，这里已经超过十五个字了吧</think>正式回复，有我在呢。", "正式回复，有我在呢。", (3,), ("外层思考", "内层草稿", "</thin", "</think")),
    ("bracket_prefixed_thinking", "[思考] 用户想听安慰的话，温柔一点回答吧，先说点暖心的话。</think>没关系，有我在呢。", "没关系，有我在呢。", (3,), ("[思考]", "用户想听安慰的话", "</thin", "</think")),
]


@pytest.mark.parametrize(("raw", "reply", "chunk_size", "forbidden"), [
    pytest.param(raw, reply, size, forbidden, id=f"{name}-{size}")
    for name, raw, reply, sizes, forbidden in _ORPHAN_CLOSE_CASES
    for size in sizes
])
def test_unmatched_close_think_holds_back_thinking_before_prose_reply(raw, reply, chunk_size, forbidden):
    assert strip_reasoning_tags(raw) == reply
    emitted, zh, ja, parser = _stream_reply(*_chunks(raw, chunk_size))
    for token in forbidden:
        assert token not in emitted
    assert zh == ja == reply
    assert parser.lines_truncated is False


@pytest.mark.parametrize("chunk_size", (1, 3, 5))
def test_close_think_tag_inside_json_string_is_preserved(chunk_size):
    chunks = _chunks('{"lines": [{"zh": "不要写</think>", "ja": "テスト</think>だよ", "emotion": "gentle"}]}', chunk_size)
    scanned = _scan_reply(*chunks)
    assert (scanned.format, scanned.truncated, len(scanned.lines)) == ("lines", False, 1)
    assert (scanned.lines[0].zh, scanned.lines[0].ja) == ("不要写</think>", "テスト</think>だよ")
    emitted, zh, ja, _ = _stream_reply(*chunks)
    assert emitted == zh == "不要写</think>"
    assert ja == "テスト</think>だよ"


def test_implicit_thinking_sets_is_thinking_flag_until_close_tag():
    parser = StreamingBilingualParser()
    for chunk in ("先想想怎么回复用户的这个问题，", "用温柔一点的语气吧。"):
        assert parser.feed_chunk(chunk) == ("", [])
        assert parser.is_thinking is True
    assert parser.feed_chunk('</think>\n{"lines": [{"zh": "没关系，有我在。", "ja": "大丈夫だよ。", "emotion": "gentle"}]}') == ("没关系，有我在。", [])
    assert parser.is_thinking is False
    assert parser.finalize() == ("没关系，有我在。", "大丈夫だよ。", [])


async def test_stream_coordinator_emits_thinking_progress_for_unmatched_close_think(tmp_path):
    db_file = tmp_path / "implicit_think.db"
    await init_db(db_file)
    async with get_db(db_file) as conn:
        user_msg = await crud.add_message(conn, MessageCreate(session_id="implicit-think", role="user", content_chinese="你真可爱"))
    split = _SHY_REPLY.index("用害羞")
    chunks = (_SHY_REPLY[:split], *_SHY_REPLY[split:].partition("</think>\n")[0:2], _SHY_REPLY.partition("</think>\n")[2])

    async def stream_tokens(*args, **kwargs):
        for c in chunks:
            yield c

    spoken = []

    async def fake_synth(text, options=None, filename_prefix="chunk"):
        spoken.append(text)
        wav_path = tmp_path / f"{filename_prefix}.wav"
        wav_path.write_bytes(b"RIFF")
        return f"/audio/{filename_prefix}.wav", wav_path, {}

    coord = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=stream_tokens, api_key="synthetic"), messages=[], model_name="deepseek-r1-local",
        actual_provider_id="custom", session_id="implicit-think", prompt="你真可爱", user_msg=user_msg,
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=fake_synth)),
        db_path=str(db_file), metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "shy"})),
        concat_wav_fn=lambda *args: True, reply_format="lines",
    )
    events = [ev for ev in [ev async for ev in coord.stream()] if isinstance(ev, dict)]
    assert "thinking" in [ev["data"]["stage"] for ev in events if ev.get("event") == "progress"]
    text_deltas = "".join(ev["data"]["delta_chinese"] for ev in events if ev.get("event") == "text")
    assert "用户夸我可爱" not in text_deltas and "{" not in text_deltas
    assert text_deltas == "笨、笨蛋，别突然说这种话啦！"
    assert spoken == ["ば、ばか、急にそんなこと言わないでよ！"]


def test_paired_think_block_after_lines_json_does_not_discard_reply():
    chunks = _chunks('{"lines": [{"zh": "你好呀", "ja": "こんにちは", "emotion": "happy"}]}\n<think>补充一点思考</think>', 3)
    scanned = _scan_reply(*chunks)
    assert (scanned.format, scanned.truncated, len(scanned.lines)) == ("lines", False, 1)
    assert (scanned.lines[0].zh, scanned.lines[0].ja, scanned.lines[0].emotion) == ("你好呀", "こんにちは", "happy")
    emitted, zh, ja, parser = _stream_reply(*chunks)
    assert emitted == zh == "你好呀"
    assert ja == "こんにちは"
    assert parser.line_scanner.format == "lines"
    assert len(parser.normalized_lines()) == 1


@pytest.mark.parametrize("chunk_size", (1, 3, 7))
@pytest.mark.parametrize(("raw", "expected_zh", "expected_ja"), [
    ('{"lines": [{"zh": "第一句。", "ja": "最初。"}, <think>思考第二句</think> {"zh": "第二句。", "ja": "次。"}]}',
     ["第一句。", "第二句。"], ["最初。", "次。"]),
    ('{"lines": [{"zh": "你好。", <think>思考翻译</think> "ja": "こんにちは。"}]}', ["你好。"], ["こんにちは。"]),
    ('{"lines": [{"zh": "甲。", "ja": "A。"}, <think/> {"zh": "乙。", "ja": "B。"}]}', ["甲。", "乙。"], ["A。", "B。"]),
])
def test_think_block_between_or_inside_lines_objects_preserves_subsequent_lines(raw, expected_zh, expected_ja, chunk_size):
    emitted, zh, ja, parser = _stream_reply(*_chunks(raw, chunk_size))
    lines = parser.normalized_lines()
    assert [line["zh"] for line in lines] == expected_zh
    assert [line["ja"] for line in lines] == expected_ja
    assert emitted == zh == "".join(expected_zh)
    assert ja == "".join(expected_ja)
