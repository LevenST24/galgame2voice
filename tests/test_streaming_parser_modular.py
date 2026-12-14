"""Regression tests for modularized streaming_parser.py and streaming_parser_text.py."""

from __future__ import annotations

import ast
from pathlib import Path

from galgame2voice.services import streaming_parser, streaming_parser_text

REPO_ROOT = Path(__file__).resolve().parents[1]
PARSER_PATH = REPO_ROOT / "galgame2voice" / "services" / "streaming_parser.py"
HELPER_PATH = REPO_ROOT / "galgame2voice" / "services" / "streaming_parser_text.py"


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def test_streaming_parser_line_count_budget():
    line_count = len(PARSER_PATH.read_text(encoding="utf-8").splitlines())
    assert line_count <= 600, f"streaming_parser.py has {line_count} LOC, exceeding 600 LOC budget"


def test_streaming_parser_text_has_no_circular_import():
    imports = _imported_modules(HELPER_PATH)
    assert "galgame2voice.services.streaming_parser" not in imports
    assert not any(m.startswith("galgame2voice.services.streaming_parser.") for m in imports)


def test_streaming_parser_reexports_all_compat_symbols():
    expected_symbols = [
        "StreamingBilingualParser",
        "TERMINAL_PUNCT_WITH_CLOSING",
        "CLAUSE_PUNCT_WITH_CLOSING",
        "TRAILING_PUNCT_AND_CLOSING",
        "_RE_THINK_BLOCK_UNCLOSED",
        "_normalize_fallback_labels",
        "_strip_closed_think_blocks",
        "_check_leading_think_open",
        "_classify_reply_head",
        "_strip_and_check_think_buffer",
        "_strip_think_buffer",
        "_extract_numeric_param",
        "_has_unclosed_quote",
        "_trim_unclosed_sentence",
        "_normalize_valid_emotion",
        "_fallback_sections",
        "_before_japanese_label",
        "_trim_partial_japanese_label",
        "_strip_streaming_bold",
        "_show_streaming_asterisk_actions",
        "_is_bracketed_japanese_line",
        "_visible_fallback_chinese",
    ]
    for sym in expected_symbols:
        assert hasattr(streaming_parser, sym), f"Missing re-exported symbol: {sym}"


def test_streaming_parser_text_core_helpers_behavior():
    assert streaming_parser_text._normalize_fallback_labels("**中文：**你好\n【日文】こんにちは") == "中文：你好\n日文：こんにちは"
    eff, inside, frozen = streaming_parser_text._strip_think_buffer("<think>draft</think>hello")
    assert (eff, inside, frozen) == ("hello", False, False)
    eff2, inside2, frozen2 = streaming_parser_text._strip_think_buffer("<think>still thinking")
    assert (eff2, inside2, frozen2) == ("", True, True)

    assert streaming_parser_text._classify_reply_head('{"lines":') == "json_or_label"
    assert streaming_parser_text._classify_reply_head("```json") == "wait"
    assert streaming_parser_text._classify_reply_head("普通散文") == "prose"

    assert streaming_parser_text._normalize_valid_emotion("happy") == "happy"
    assert streaming_parser_text._normalize_valid_emotion("not_an_emotion_xyz") is None
    assert streaming_parser_text._has_unclosed_quote(["「待って"]) is True
    assert streaming_parser_text._has_unclosed_quote(["「待って」"]) is False
    assert streaming_parser_text._trim_unclosed_sentence(["おはよう", "未完"], is_first=False) == ["おはよう"]
    assert streaming_parser_text._visible_fallback_chinese("你好【こんにちは】", is_closed=True) == "你好"
