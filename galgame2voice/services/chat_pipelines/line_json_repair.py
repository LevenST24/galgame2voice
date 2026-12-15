"""
JSON repair and malformed-JSON recovery helpers for LineScanner.
"""

from __future__ import annotations

import json
import re
from typing import Any

_LINE_FIELD_NAMES = "zh|ja|chinese|japanese|emotion|act"
# Chinese-tuned models type ， instead of , between two fields: "zh": "加油！"，"ja": "頑張ろう！"
_RE_FULL_WIDTH_FIELD_COMMA = re.compile(rf'(?<!\\)"\s*，\s*(?="(?:{_LINE_FIELD_NAMES})"\s*:)')
# Where the next reply line starts inside an element that never closed.
_RE_NEXT_LINE_START = re.compile(rf',\s*(?=\{{\s*"(?:{_LINE_FIELD_NAMES})"\s*:)')
_RE_ARRAY_CLOSE = re.compile(r"\]")
_RE_LINES_ROOT_CLOSE = re.compile(r'\](?:\s*,\s*"tts"\s*:\s*(\{[^{}]*\}))?\s*\}')
_RE_LINE_STR_OPEN = re.compile(r'"(?:zh|ja|chinese|japanese|emotion)"\s*:\s*"')
_RE_NEXT_KNOWN_FIELD = re.compile(rf'\s*(?:\}}\s*$|,\s*"(?:{_LINE_FIELD_NAMES})"\s*:)')
_RE_NEXT_OTHER_FIELD = re.compile(r'\s*,\s*"[A-Za-z_][A-Za-z0-9_]*"\s*:\s*["{\[\dtfn-]')
_RE_BROKEN_NEXT_FIELD = re.compile(
    r'\s*(?:,\s*"(?:zh|ja|chinese|japanese|emotion|act)"\s*(?!:)'
    r'|,\s*(?:zh|ja|chinese|japanese|emotion|act)\s*:'
    r'|"(?:zh|ja|chinese|japanese|emotion|act)"\s*:|,\s*\}\s*$)'
)


def _step_string_char(ch: str, escaped: bool) -> tuple[bool, bool]:
    """Advances JSON string state for one character, returning (escaped, still_in_string)."""
    if escaped:
        return False, True
    if ch == "\\":
        return True, True
    return False, ch != '"'


def _drop_trailing_commas(raw_json: str) -> str:
    """Removes a comma that is followed only by whitespace and } or ], outside strings."""
    out: list[str] = []
    in_str = False
    escaped = False
    pending_comma = -1
    for ch in raw_json:
        if in_str:
            escaped, in_str = _step_string_char(ch, escaped)
            out.append(ch)
            continue
        if ch == ",":
            pending_comma = len(out)
            out.append(ch)
            continue
        if ch in "}]" and pending_comma >= 0:
            del out[pending_comma]
            pending_comma = -1
        elif not ch.isspace():
            pending_comma = -1
        if ch == '"':
            in_str = True
        out.append(ch)
    return "".join(out)


def loads_line_json(raw_json: str) -> Any:
    """Parses one object of the reply, forgiving what models often get wrong.

    A raw newline or tab inside a string, a trailing comma ({"emotion": "happy",}), a full-width
    comma between fields ("zh": "好"，"ja": "うん") and unescaped quotes in zh/ja (他说"早上好")
    are accepted. Raises ValueError otherwise.
    """
    try:
        return json.loads(raw_json, strict=False)
    except ValueError as first_error:
        cleaned = _drop_trailing_commas(_RE_FULL_WIDTH_FIELD_COMMA.sub('",', raw_json))
        for candidate in (cleaned, repair_line_quotes(cleaned)):
            if candidate == raw_json:
                continue
            try:
                return json.loads(candidate, strict=False)
            except ValueError:
                continue
        raise first_error


def _try_parse_strict_line(raw_json: str) -> tuple[bool, Any]:
    """Parses raw_json as a single JSON object (allowing trailing commas, without quote repair)."""
    try:
        return True, json.loads(_drop_trailing_commas(raw_json), strict=False)
    except ValueError:
        return False, None


def _parses_as_line(raw_json: str) -> bool:
    """True only if raw_json is already one valid JSON object (without quote-repair merging lines)."""
    ok, _ = _try_parse_strict_line(raw_json)
    return ok


def _has_unmatched_array_close(raw_json: str) -> bool:
    """True when raw_json contains a ']' outside strings with no matching '[' inside it."""
    in_str = False
    escaped = False
    arr_depth = 0
    for ch in raw_json:
        if in_str:
            escaped, in_str = _step_string_char(ch, escaped)
            continue
        if ch == '"':
            in_str = True
            continue
        if ch == "[":
            arr_depth += 1
            continue
        if ch == "]":
            if arr_depth == 0:
                return True
            arr_depth -= 1
    return False


def _escape_inner_quotes(inner: str) -> str:
    out: list[str] = []
    escaped = False
    for ch in inner:
        if escaped:
            out.append(ch)
            escaped = False
            continue
        if ch == "\\":
            out.append(ch)
            escaped = True
            continue
        out.append('\\"' if ch == '"' else ch)
    return "".join(out)


def _find_line_str_close(raw_json: str, val_start: int) -> int | None:
    """Finds the closing quote of a top-level zh/ja/emotion value, or None if malformed."""
    val_esc = False
    inner_quotes = 0
    for q in range(val_start, len(raw_json)):
        vc = raw_json[q]
        if val_esc:
            val_esc = False
            continue
        if vc == "\\":
            val_esc = True
            continue
        if vc != '"':
            continue
        if _RE_NEXT_KNOWN_FIELD.match(raw_json, q + 1) or (
            inner_quotes % 2 == 0 and _RE_NEXT_OTHER_FIELD.match(raw_json, q + 1)
        ):
            return q
        if inner_quotes % 2 == 0 and _RE_BROKEN_NEXT_FIELD.match(raw_json, q + 1):
            return None
        inner_quotes += 1
    return None


def _try_repair_field_at(raw_json: str, pos: int) -> tuple[bool, int, int, str] | None:
    """Attempts to match and escape a top-level string field starting at pos.

    Returns None when pos does not open a repairable field; otherwise returns
    (ok, val_start, close_q, escaped_inner) where ok=False aborts repair.
    """
    match = _RE_LINE_STR_OPEN.match(raw_json, pos)
    if match is None:
        return None
    val_start = match.end()
    close_q = _find_line_str_close(raw_json, val_start)
    if close_q is None:
        return (False, val_start, -1, "")
    return (True, val_start, close_q, _escape_inner_quotes(raw_json[val_start:close_q]))


def _step_repair_delimiter(ch: str, depth: int, expect_key: bool) -> tuple[int, bool, bool]:
    """Updates brace depth, expect_key, and in_str for one non-repaired char outside strings."""
    if ch == '"':
        return depth, expect_key, True
    if ch == "{":
        return depth + 1, expect_key or depth == 0, False
    if ch == "}":
        return depth - 1, expect_key, False
    if depth == 1 and ch in ",:":
        return depth, ch == ",", False
    return depth, expect_key, False


def repair_line_quotes(raw_json: str) -> str:
    """
    Escapes unescaped ASCII double quotes inside top-level zh/ja/emotion string
    fields of a single line JSON object while leaving act untouched.
    """
    pieces: list[str] = []
    last_copied = 0
    depth = 0
    expect_key = False
    in_str = False
    escaped = False
    i = 0
    n = len(raw_json)

    while i < n:
        ch = raw_json[i]
        if in_str:
            escaped, in_str = _step_string_char(ch, escaped)
            i += 1
            continue
        repaired = _try_repair_field_at(raw_json, i) if (ch == '"' and depth == 1 and expect_key) else None
        if repaired is not None:
            ok, val_start, close_q, escaped_inner = repaired
            if not ok:
                return raw_json
            if escaped_inner != raw_json[val_start:close_q]:
                pieces.append(raw_json[last_copied:val_start])
                pieces.append(escaped_inner)
                last_copied = close_q
            expect_key = False
            i = close_q + 1
            continue
        depth, expect_key, in_str = _step_repair_delimiter(ch, depth, expect_key)
        i += 1

    if not pieces:
        return raw_json
    pieces.append(raw_json[last_copied:])
    return "".join(pieces)


def _parse_recovery_piece(piece: str) -> Any | None:
    piece = piece.strip()
    for closing in ("", "}", "}}"):
        try:
            return loads_line_json(piece + closing)
        except ValueError:
            continue
    return None


def try_parse_complete_line_elem(raw_json: str) -> tuple[bool, bool, Any]:
    """Checks if raw_json looks merged with a following line and tries strict parsing."""
    looks_merged = bool(
        _RE_NEXT_LINE_START.search(raw_json)
        or ("]" in raw_json and _has_unmatched_array_close(raw_json))
    )
    if not looks_merged:
        return False, False, None
    preparsed_ok, obj = _try_parse_strict_line(raw_json)
    return True, preparsed_ok, obj


def recover_open_line_elem(raw: str, root_is_array: bool) -> tuple[list[Any | None], str | None, str] | None:
    """Salvages lines inside an element whose quotes or braces never balanced.

    Returns (parsed_objs, tts_raw, trailing) if salvaged, or None otherwise.
    """
    close_re = _RE_ARRAY_CLOSE if root_is_array else _RE_LINES_ROOT_CLOSE
    matches = list(close_re.finditer(raw))
    if not matches:
        return None

    for match in reversed(matches[-8:]):
        trailing = raw[match.end() :]
        if trailing.startswith('"'):
            continue
        body = raw[: match.start()].strip()
        if body.endswith(","):
            body = body[:-1].rstrip()
        if not body or (trailing.strip().rstrip("`").strip() and not body.endswith("}")):
            continue

        parsed_objs = [_parse_recovery_piece(piece) for piece in _RE_NEXT_LINE_START.split(body)]
        # The last piece before the closing ] / ]} must parse; otherwise this ] / ]}
        # was inside an unclosed string of a truncated reply.
        if not parsed_objs or parsed_objs[-1] is None:
            continue

        tts_raw = None if root_is_array else match.group(1)
        return parsed_objs, tts_raw, trailing
    return None
