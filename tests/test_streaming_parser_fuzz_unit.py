"""Deterministic adversarial and fuzz tests for StreamingBilingualParser and reply_contract."""

from __future__ import annotations

import random

import pytest

from galgame2voice.services.chat_pipelines.reply_contract import (
    extract_reply_choices,
    normalize_reply_choices,
)
from galgame2voice.services.streaming_parser import StreamingBilingualParser


def _run_parser_chunks(chunks: list[str]) -> tuple[str, str, str, list[str]]:
    """Feeds chunks into a fresh StreamingBilingualParser and finalizes it."""
    parser = StreamingBilingualParser()
    deltas: list[str] = []
    sentences: list[str] = []
    for chunk in chunks:
        delta, sents = parser.feed_chunk(chunk)
        if delta:
            deltas.append(delta)
        sentences.extend(sents)
    final_delta, final_emo, final_sents = parser.finalize()
    if final_delta:
        deltas.append(final_delta)
    sentences.extend(final_sents)
    return "".join(deltas), parser.chinese_extracted, final_emo, sentences


def _random_slices(text: str, seed: int, max_step: int = 5) -> list[str]:
    rng = random.Random(seed)
    chunks: list[str] = []
    idx = 0
    while idx < len(text):
        step = rng.randint(1, max_step)
        chunks.append(text[idx : idx + step])
        idx += step
    return chunks


@pytest.mark.parametrize(
    "payload",
    [
        '{"tts": {"speed": 1.0, "temp": 0.9, "emotion": "happy"}, "chinese": "你好，世界！", "japanese": "こんにちは、世界！"}',
        '{"chinese": "测试\\"引号\\"与\\\\反斜杠", "japanese": "テストだよ。"}',
        '<think>内部思考过程</think>{"chinese": "早上好", "japanese": "おはようございます。"}',
        '```json\n{"chinese": "晚安", "japanese": "おやすみなさい。"}\n```',
    ],
)
def test_streaming_parser_chunk_boundary_invariance(payload: str) -> None:
    """1-char, 2-char, and seeded random slicing must match whole-payload parsing."""
    whole_delta, whole_ch, whole_emo, whole_sents = _run_parser_chunks([payload])

    for chunks in (
        list(payload),
        [payload[i : i + 2] for i in range(0, len(payload), 2)],
        _random_slices(payload, seed=42, max_step=4),
        _random_slices(payload, seed=1337, max_step=7),
    ):
        delta, ch, emo, sents = _run_parser_chunks(chunks)
        assert ch == whole_ch
        assert delta == whole_delta
        assert emo == whole_emo
        assert sents == whole_sents


@pytest.mark.parametrize(
    "chunks",
    [
        ["<th", "ink>", "secret", "</th", "ink>", '{"chinese": "好", "japanese": "はい。"}'],
        ["<thinking>", "a" * 200, "</thinking>", '{"chinese": "嗯", "japanese": "うん。"}'],
        ["<thought/>", '{"chinese": "对", "japanese": "そう。"}'],
        ["</think>", '{"chinese": "孤立关闭标签", "japanese": "大丈夫。"}'],
        ["<think>", "unclosed reasoning forever", " still thinking"],
        ["<think>outer <think>inner</think> still</think>", '{"chinese": "嵌套", "japanese": "テスト。"}'],
    ],
)
def test_streaming_parser_think_tag_adversarial(chunks: list[str]) -> None:
    """Think tag boundaries, nesting, unclosed tags, and stray closes must not crash."""
    delta, ch, emo, sents = _run_parser_chunks(chunks)
    assert isinstance(delta, str)
    assert isinstance(ch, str)
    assert isinstance(emo, str)
    assert isinstance(sents, list)


@pytest.mark.parametrize(
    "adversarial",
    [
        "",
        "\\",
        '{"chinese": "abc\\',
        '{"chinese": "abc\\u12',
        '{"chinese": "abc\\uZZZZ',
        '{"chinese": "unterminated',
        '{"tts": {"speed": 999, "temp": -5}, "chinese": "溢出", "japanese": "テスト"} trailing garbage {{{',
        '{"chinese": "CJK汉字とかな🎭e\u0301\u200b\ufeff", "japanese": "漢字かな交じり🎉\u200b。"}',
        '{"lines": [{"zh": "第一行", "ja": "一行目。", "emotion": "happy"}]}',
    ],
)
def test_streaming_parser_malformed_and_unicode_never_raises(adversarial: str) -> None:
    """Broken escapes, truncated JSON, trailing garbage, and mixed Unicode must not raise."""
    for chunks in ([adversarial], list(adversarial), _random_slices(adversarial, seed=99)):
        delta, ch, emo, sents = _run_parser_chunks(chunks)
        assert isinstance(delta, str)
        assert isinstance(ch, str)
        assert isinstance(emo, str)
        assert isinstance(sents, list)


@pytest.mark.parametrize(
    "raw_choices,expected",
    [
        (None, []),
        ([], []),
        (["only one"], []),
        (["A", "A", "  ", 123, "B"], ["A", "B"]),
        (["x\n\ty", "z\r\nw", "p", "q", "r"], ["x y", "z w", "p", "q"]),
        (["too long " * 20, "ok1", "ok2"], ["ok1", "ok2"]),
    ],
)
def test_normalize_reply_choices_adversarial(raw_choices: object, expected: list[str]) -> None:
    assert normalize_reply_choices(raw_choices) == expected


@pytest.mark.parametrize(
    "raw_text,expected",
    [
        ("", []),
        ("<think>{\"choices\": [\"a\", \"b\"]}</think>", []),
        ('```json\n{"choices": ["选项一", "选项二"]}\n```', ["选项一", "选项二"]),
        ('prefix {"broken": [} {"choices": ["X", "Y"]} suffix', ["X", "Y"]),
        ('{"choices": ["\u200b", "   "]}', []),
        ('{"choices": ["a", "b"', []),
    ],
)
def test_extract_reply_choices_adversarial(raw_text: str, expected: list[str]) -> None:
    assert extract_reply_choices(raw_text) == expected
