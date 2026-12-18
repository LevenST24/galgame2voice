"""Deterministic adversarial and fuzz tests for LineScanner and text_splitter."""

from __future__ import annotations

import random
import time

import pytest

from galgame2voice.services.chat_pipelines.line_scanner import LineScanner
from galgame2voice.utils.text_splitter import (
    ends_inside_number,
    has_unclosed_cue_brackets,
    is_natural_clause_boundary,
    is_short_salutation,
    normalize_dialogue_prosody,
    split_japanese_sentences,
)


def _scan_chunks(chunks: list[str]) -> tuple[list[tuple[str, str, str]], bool]:
    scanner = LineScanner()
    for chunk in chunks:
        scanner.feed(chunk)
    final_res = scanner.finish()
    collected = [(line.zh, line.ja, line.emotion) for line in final_res.lines]
    return collected, final_res.truncated


def _random_slices(text: str, seed: int, max_step: int = 5) -> list[str]:
    rng = random.Random(seed)
    chunks: list[str] = []
    idx = 0
    while idx < len(text):
        step = rng.randint(1, max_step)
        chunks.append(text[idx : idx + step])
        idx += step
    return chunks


def test_line_scanner_chunk_boundary_invariance() -> None:
    """1-char, 2-char, and seeded random slicing must yield identical scanned lines."""
    payload = (
        '<think>reasoning</think>```json\n'
        '{"lines": ['
        '{"zh": "你好！", "ja": "こんにちは！", "emotion": "happy"},'
        '{"zh": "今天天气真好。", "ja": "今日はいい天気ですね。", "emotion": "gentle"}'
        ']}\n```'
    )
    whole_lines, whole_trunc = _scan_chunks([payload])
    assert len(whole_lines) == 2
    assert whole_trunc is False

    for chunks in (
        list(payload),
        [payload[i : i + 2] for i in range(0, len(payload), 2)],
        _random_slices(payload, seed=7, max_step=4),
        _random_slices(payload, seed=2026, max_step=6),
    ):
        lines, trunc = _scan_chunks(chunks)
        assert lines == whole_lines
        assert trunc == whole_trunc


@pytest.mark.parametrize(
    "adversarial",
    [
        "",
        "\\\\\\",
        '{"lines": [{"zh": "unclosed',
        '{"lines": [{"zh": "a"，"ja": "b"}',
        '{"lines": [{"zh": "x", "ja": "y",},]}',
        "<think>" * 200 + "abc",
        "{" * 500 + "}" * 10,
        '{"lines": [{"zh": "「『（(【[", "ja": "」』）)】]", "emotion": "neutral"}]}',
    ],
)
def test_line_scanner_adversarial_never_hangs_or_raises(adversarial: str) -> None:
    """Pathological repetition, unbalanced brackets, and truncated JSON must finish fast."""
    start = time.monotonic()
    lines, trunc = _scan_chunks(_random_slices(adversarial, seed=11, max_step=3))
    elapsed = time.monotonic() - start
    assert elapsed < 2.0
    assert isinstance(lines, list)
    assert isinstance(trunc, bool)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "こんにちは！元気ですか？はい、元気です。",
        "「本当に！？」『うん、そうだよ……』",
        "（小声で）あの、えっと……大丈夫ですか。",
        "123.45円と3.14159について。",
        "（（（（（未闭合括号",
        "「「「「「「「「「「",
        "、，。！？…――〜ー",
        "、。" * 1000,
        "a" * 5000 + "。",
    ],
)
def test_text_splitter_adversarial_and_no_backtracking(text: str) -> None:
    """Text splitter functions must handle unbalanced brackets, mixed Unicode, and repetition fast."""
    start = time.monotonic()
    sents = split_japanese_sentences(text)
    norm = normalize_dialogue_prosody(text)
    sal = is_short_salutation(text[:40])
    nat = is_natural_clause_boundary(text[:40])
    num = ends_inside_number(text)
    cue = has_unclosed_cue_brackets(text)
    elapsed = time.monotonic() - start

    assert elapsed < 2.0
    assert isinstance(sents, list)
    assert all(isinstance(s, str) and s for s in sents)
    assert isinstance(norm, str)
    assert isinstance(sal, bool)
    assert isinstance(nat, bool)
    assert isinstance(num, bool)
    assert isinstance(cue, bool)
