"""
Incremental quote-, escape-, and nesting-aware line scanner for the new LLM reply format.
Extracts complete line objects from streaming tokens without rescanning past buffers.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .voice_language import speaks_chinese
from .line_validation import (
    EMOTIONS as EMOTIONS,
    FX as FX,
    MOTIONS as MOTIONS,
    MOVES as MOVES,
    ScannedLine as ScannedLine,
    ScanResult as ScanResult,
    _RE_ASTERISK_SPAN as _RE_ASTERISK_SPAN,
    _RE_LEADING_NAME_LABEL as _RE_LEADING_NAME_LABEL,
    _RE_MARKDOWN_BOLD as _RE_MARKDOWN_BOLD,
    _act_word as _act_word,
    _leading_name_label as _leading_name_label,
    _match_named_label as _match_named_label,
    _show_asterisk_span as _show_asterisk_span,
    _strip_markdown_bold as _strip_markdown_bold,
    aggregate as aggregate,
    show_asterisk_actions as show_asterisk_actions,
    strip_speaker_label as strip_speaker_label,
    validate_line as validate_line,
)

_THINK_TAG_NAMES = ("think", "thinking", "thought", "reasoning")
_RE_THINK_OPEN_MATCH = re.compile(r"^<\s*(think(?:ing)?|thought|reasoning)\b", re.IGNORECASE)
_RE_THINK_CLOSE_PREFIX = re.compile(r"^</\s*(think(?:ing)?|thought|reasoning)\b", re.IGNORECASE)
_RE_THINK_CLOSE_MATCH = re.compile(r"^</\s*(think(?:ing)?|thought|reasoning)\b[^>]*>", re.IGNORECASE)
_RE_THINK_SELF_CLOSING = re.compile(r"^<\s*(think(?:ing)?|thought|reasoning)\b[^>]*?/\s*>", re.IGNORECASE)

_PHASE_BEFORE_ROOT = 0
_PHASE_ROOT_OPENING = 1
_PHASE_IN_ROOT = 2
_PHASE_AFTER_ROOT = 3
_PHASE_ARRAY_OPENING = 4

_FENCE_PREFIXES = frozenset(("`", "``", "```", "```j", "```js", "```jso", "```json"))
_COMPLETE_FENCES = frozenset(("```", "```json"))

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


def _is_think_prefix(s: str) -> bool:
    s_clean = s.lstrip().lower()
    if not s_clean.startswith("<"):
        return False
    tag_part = s_clean[1:].lstrip()
    if not tag_part:
        return True
    return any(t.startswith(tag_part) for t in _THINK_TAG_NAMES) or bool(_RE_THINK_OPEN_MATCH.match(s))


def _is_think_close_prefix(s: str) -> bool:
    s_clean = s.lstrip().lower()
    if not s_clean.startswith("</"):
        return False
    tag_part = s_clean[2:].lstrip()
    if not tag_part:
        return True
    return any(t.startswith(tag_part) for t in _THINK_TAG_NAMES) or bool(_RE_THINK_CLOSE_PREFIX.match(s))


def _is_partial_think_open(tag: str) -> bool:
    """True when a pending '<...' buffer has started matching an opening reasoning tag name."""
    s_clean = tag.lstrip().lower()
    if not s_clean.startswith("<"):
        return False
    tag_part = s_clean[1:].lstrip()
    if not tag_part:
        return False
    return any(t.startswith(tag_part) for t in _THINK_TAG_NAMES) or bool(_RE_THINK_OPEN_MATCH.match(tag))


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


class LineScanner:
    """
    Incremental quote-, escape-, and nesting-aware scanner for extracting
    lines from streaming LLM responses in O(total length) without regex.
    """

    def __init__(self, *, speaker_name: str | None = None, chinese_voice: bool = False, guest: Any | None = None) -> None:
        self._speaker_name: str | None = speaker_name
        self._chinese_voice = chinese_voice
        self._guest_name: str = guest.name.strip() if guest else ""
        self._guest_chinese = speaks_chinese(guest)
        self.orphan_resets: int = 0
        self._reset_state()

    def _reset_state(self) -> None:
        self.format: str = "unknown"
        self.tts: dict[str, Any] | None = None
        self.lines: list[ScannedLine] = []
        self.issues: list[str] = []
        self.trailing_text: str = ""

        self._line_ordinal: int = 0
        self._phase: int = _PHASE_BEFORE_ROOT

        # Root shape tracking (top-level array vs root object / flat line object)
        self._can_open_array: bool = True
        self._fence_buf: str = ""
        self._fence_consumed: bool = False
        self._root_is_array: bool = False
        self._saw_lines_key: bool = False
        self._saw_flat_line_key: bool = False
        self._saw_tts_key: bool = False
        self._saw_other_key: bool = False
        # The root that just closed was one flat line object (or a lone tts object), so another '{'
        # right after it is the next object, not trailing text.
        self._after_flat_line_root: bool = False
        # The root that just closed held only tts, so a '[' right after it may open a lines array.
        self._after_tts_root: bool = False
        self._root_chars: list[str] = []

        # Thinking tag tracking
        self._think_depth: int = 0
        self._tag_pending: str = ""
        self._orphan_close_pending: str = ""

        self._reset_root_buffers()

    def _reset_root_buffers(self) -> None:
        # String / escape tracking
        self._in_string: bool = False
        self._escape: bool = False
        # How many “ are open in a string that a curly quote started; 0 for one started with ".
        self._curly_depth: int = 0
        # Whether the last character outside a string was the : before a value.
        self._after_colon: bool = False

        # Root object key/value state
        self._reading_key: bool = False
        self._key_chars: list[str] = []
        self._waiting_colon: bool = False
        self._waiting_value: bool = False
        self._current_key: str | None = None

        # Mode inside IN_ROOT
        self._in_lines: bool = False
        self._in_tts: bool = False
        self._in_other_val: bool = False

        # tts buffering
        self._tts_chars: list[str] = []
        self._tts_obj_depth: int = 0

        # lines element buffering
        self._in_line_elem: bool = False
        self._elem_chars: list[str] = []
        self._elem_obj_depth: int = 0
        # Length of the open line up to its last finished field, until take_open_line reads it.
        self._elem_fields_end: int = 0
        # a // note a model wrote between two lines, skipped up to its line break
        self._in_gap_comment: bool = False

        # non-object element in lines buffering
        self._in_non_obj_elem: bool = False
        self._non_obj_chars: list[str] = []
        self._non_obj_obj_depth: int = 0
        self._non_obj_arr_depth: int = 0

        # other value depth tracking
        self._other_obj_depth: int = 0
        self._other_arr_depth: int = 0

    def _settle_speaker(self, line: ScannedLine) -> bool:
        """Keeps ``by`` only for the guest (see guest.py); returns whether the guest says this line."""
        by = line.act.pop("by", "")
        if not self._guest_name or line.act.get("aside") or by == self._speaker_name:
            return False
        zh, ja = strip_speaker_label(line.zh, line.ja, self._guest_name)
        # Some models write 夏目：…… before the words instead of the field.
        if not by and zh == line.zh:
            return False
        line.zh, line.ja, line.act = zh, ja, {"by": self._guest_name}
        if self._guest_chinese and line.zh:
            line.ja = line.zh
        return True

    def _settle_text(self, line: ScannedLine) -> None:
        if self._settle_speaker(line):
            return
        if self._speaker_name:
            line.zh, line.ja = strip_speaker_label(line.zh, line.ja, self._speaker_name)
        if self._chinese_voice and line.zh and not line.act.get("aside"):
            line.ja = line.zh

    def _record_line(self, line: ScannedLine, emitted_lines: list[ScannedLine] | None) -> None:
        self._settle_text(line)
        self.lines.append(line)
        if emitted_lines is not None:
            emitted_lines.append(line)

    def _emit_validated_obj(self, obj: Any, emitted_lines: list[ScannedLine] | None) -> None:
        line, line_issues = validate_line(obj, ordinal=self._line_ordinal)
        self._line_ordinal += 1
        if line is not None:
            self._record_line(line, emitted_lines)
        if line_issues:
            self.issues.extend(line_issues)

    def _parse_and_emit_line(self, raw_json: str, emitted_lines: list[ScannedLine]) -> None:
        try:
            obj = loads_line_json(raw_json)
        except Exception as e:
            self.issues.append(f"JSON decode error in line {self._line_ordinal}: {e}")
            self._line_ordinal += 1
            return
        self._emit_validated_obj(obj, emitted_lines)

    def _parse_tts_json(self, raw_json: str) -> None:
        try:
            obj = loads_line_json(raw_json)
        except Exception as e:
            self.issues.append(f"failed to parse tts JSON: {e}")
            return
        if isinstance(obj, dict):
            self.tts = obj
        else:
            self.issues.append(f"tts must be a dict, got {type(obj).__name__}")

    def _reset_on_orphan_close(self, emitted_lines: list[ScannedLine]) -> None:
        self.orphan_resets += 1
        self._reset_state()
        emitted_lines.clear()

    def _close_outside_think_tag(self, tag: str) -> bool:
        if _RE_THINK_SELF_CLOSING.match(tag):
            return False
        if _RE_THINK_OPEN_MATCH.match(tag):
            self._think_depth += 1
            return False
        if not _RE_THINK_CLOSE_MATCH.match(tag):
            return False
        if self._think_depth > 0:
            self._think_depth -= 1
            return False
        return True

    def _feed_think_tag_outside_string(self, c: str) -> bool:
        """Tracks reasoning tags outside JSON strings; returns True only on an unmatched closing tag."""
        if c == "<":
            self._orphan_close_pending = "<"
            return False
        if not self._orphan_close_pending:
            return False
        self._orphan_close_pending += c
        if c == ">":
            tag = self._orphan_close_pending
            self._orphan_close_pending = ""
            return self._close_outside_think_tag(tag)
        if not _is_think_prefix(self._orphan_close_pending) and not _is_think_close_prefix(
            self._orphan_close_pending
        ):
            self._orphan_close_pending = ""
        return False

    def _enter_root_object(self) -> None:
        self._can_open_array = False
        self._fence_buf = ""
        self._root_is_array = False
        self._saw_lines_key = False
        self._saw_flat_line_key = False
        self._saw_tts_key = False
        self._saw_other_key = False
        self._after_flat_line_root = False
        self._after_tts_root = False
        self._root_chars = ["{"]
        self._phase = _PHASE_ROOT_OPENING

    def _start_reading_key(self) -> None:
        self._reading_key = True
        self._key_chars = []
        self._in_string = True
        self._escape = False

    def _finish_flat_root_if_needed(self, emitted_lines: list[ScannedLine]) -> None:
        raw_chars = self._root_chars
        self._root_chars = []
        if (
            self._saw_tts_key
            and not self._saw_lines_key
            and not self._saw_flat_line_key
            and not self._saw_other_key
        ):
            # {"tts": {...}} on its own, with the lines as the next object(s) or array.
            self._after_flat_line_root = True
            self._after_tts_root = True
            return
        if self._saw_lines_key or not self._saw_flat_line_key:
            return
        raw_json = "".join(raw_chars)
        try:
            # 他说"早上好"就走了。: the same repair a lines element gets.
            obj = loads_line_json(raw_json)
        except Exception as e:
            # The lines after one that does not parse are still read.
            self._after_flat_line_root = True
            self.issues.append(f"JSON decode error in line {self._line_ordinal}: {e}")
            self._line_ordinal += 1
            return
        if not isinstance(obj, dict) or "lines" in obj:
            return
        self._after_flat_line_root = True
        self._emit_validated_obj(obj, emitted_lines)

    def feed(self, chunk: str) -> list[ScannedLine]:
        """
        Feeds an incoming stream token chunk.
        Returns elements of lines array that became complete in this chunk, in order.
        """
        if not chunk:
            return []

        emitted_lines: list[ScannedLine] = []
        for c in chunk:
            self._feed_char(c, emitted_lines)
        return emitted_lines

    def _feed_char(self, c: str, emitted_lines: list[ScannedLine]) -> None:
        phase = self._phase
        if phase == _PHASE_IN_ROOT:
            self._feed_in_root(c, emitted_lines)
            return
        if phase == _PHASE_BEFORE_ROOT:
            self._feed_before_root(c, emitted_lines)
            return
        if phase == _PHASE_AFTER_ROOT:
            self._feed_after_root(c, emitted_lines)
            return
        if phase == _PHASE_ROOT_OPENING:
            self._feed_root_opening(c)
            return
        self._feed_array_opening(c)

    def _feed_after_root(self, c: str, emitted_lines: list[ScannedLine]) -> None:
        # Paired <think>...</think> blocks are ignored; an unmatched closing
        # reasoning tag means everything before it was thinking.
        if self._feed_think_tag_outside_string(c):
            self._reset_on_orphan_close(emitted_lines)
            return
        if c == "{" and self._after_flat_line_root and not self.trailing_text.strip(" \t\r\n,，"):
            self.trailing_text = ""
            self._enter_root_object()
            return
        if c == "[" and self._after_tts_root and not self.trailing_text.strip(" \t\r\n,，"):
            self.trailing_text = ""
            self._after_flat_line_root = False
            self._after_tts_root = False
            self._phase = _PHASE_ARRAY_OPENING
            return
        self.trailing_text += c

    def _feed_inside_think_block(self, c: str) -> None:
        if c == "<":
            self._tag_pending = "<"
            return
        if not self._tag_pending:
            return
        self._tag_pending += c
        if c == ">":
            tag = self._tag_pending
            self._tag_pending = ""
            if _RE_THINK_CLOSE_MATCH.match(tag):
                self._think_depth = max(0, self._think_depth - 1)
            elif not _RE_THINK_SELF_CLOSING.match(tag) and _RE_THINK_OPEN_MATCH.match(tag):
                self._think_depth += 1
            return
        if not _is_think_prefix(self._tag_pending) and not _is_think_close_prefix(self._tag_pending):
            self._tag_pending = ""

    def _finish_before_root_tag(self, emitted_lines: list[ScannedLine]) -> None:
        pending = self._tag_pending
        self._tag_pending = ""
        if _RE_THINK_SELF_CLOSING.match(pending):
            return
        if _RE_THINK_OPEN_MATCH.match(pending):
            self._think_depth += 1
            return
        if _RE_THINK_CLOSE_MATCH.match(pending):
            self._reset_on_orphan_close(emitted_lines)
            return
        # Not a think tag (e.g. <p>)
        self._can_open_array = False
        self._fence_buf = ""
        if "{" in pending:
            self._enter_root_object()

    def _feed_before_root_tag(self, c: str, emitted_lines: list[ScannedLine]) -> None:
        self._tag_pending += c
        if c == ">":
            self._finish_before_root_tag(emitted_lines)
            return
        if c == "{":
            if _is_think_prefix(self._tag_pending):
                # '{' inside tag attribute (e.g. <think metadata="{...}">)
                return
            self._tag_pending = ""
            self._enter_root_object()
            return
        if not _is_think_prefix(self._tag_pending) and not _is_think_close_prefix(self._tag_pending):
            pending = self._tag_pending
            self._tag_pending = ""
            self._can_open_array = False
            self._fence_buf = ""
            if "{" in pending:
                self._enter_root_object()

    def _feed_fence_char(self, c: str) -> bool:
        cand = (self._fence_buf + c).lower()
        if cand in _FENCE_PREFIXES:
            self._fence_buf = cand
            return True
        prev_fence = self._fence_buf
        self._fence_buf = ""
        if prev_fence not in _COMPLETE_FENCES:
            self._can_open_array = False
            return False
        self._fence_consumed = True
        if c.isspace():
            return True
        if c == "[":
            self._can_open_array = False
            self._phase = _PHASE_ARRAY_OPENING
            return True
        if c == "{":
            self._enter_root_object()
            return True
        self._can_open_array = False
        return True

    def _feed_leading_array_or_fence(self, c: str) -> bool:
        if self._fence_buf:
            return self._feed_fence_char(c)
        if c.isspace():
            return True
        if c == "[":
            self._can_open_array = False
            self._phase = _PHASE_ARRAY_OPENING
            return True
        if c == "`" and not self._fence_consumed:
            self._fence_buf = "`"
            return True
        self._can_open_array = False
        return False

    def _feed_before_root(self, c: str, emitted_lines: list[ScannedLine]) -> None:
        if self._think_depth > 0:
            self._feed_inside_think_block(c)
            return
        if c == "<":
            if self._fence_buf:
                self._can_open_array = False
                self._fence_buf = ""
            self._tag_pending = "<"
            return
        if self._tag_pending:
            self._feed_before_root_tag(c, emitted_lines)
            return
        if self._can_open_array and self._feed_leading_array_or_fence(c):
            return
        if c == "{":
            self._enter_root_object()

    def _feed_array_opening(self, c: str) -> None:
        # Only counts as top-level lines array if '[' is followed by '{'
        if c.isspace():
            return
        if c == "{":
            self.format = "lines"
            self._root_is_array = True
            self._phase = _PHASE_IN_ROOT
            self._in_lines = True
            self._in_line_elem = True
            self._elem_obj_depth = 1
            self._elem_chars = ["{"]
            return
        # Not '[{' (e.g. '[happy] 今天真开心！'); reset to BEFORE_ROOT
        self._phase = _PHASE_BEFORE_ROOT
        if c == "<":
            self._tag_pending = "<"

    def _feed_root_opening(self, c: str) -> None:
        # Expecting '"' or '}' or whitespace
        if c.isspace():
            self._root_chars.append(c)
            return
        if c == '"':
            self._phase = _PHASE_IN_ROOT
            self._root_chars.append(c)
            self._start_reading_key()
            return
        if c == "}":
            # Empty root object {}
            self._root_chars = []
            self._phase = _PHASE_AFTER_ROOT
            return
        # Not a valid JSON object start; reset to BEFORE_ROOT
        self._root_chars = []
        self._phase = _PHASE_BEFORE_ROOT
        if c == "{":
            self._enter_root_object()
        elif c == "<":
            self._tag_pending = "<"

    def _straighten_quote(self, c: str) -> str:
        """Reads the curly quotes some models put around a value ("zh": “早上好”，) as plain ones.

        A quote inside such a string (“他说“好”就走了”) is kept: only the ” that pairs with the
        first “ ends it. A string that a plain " started is left alone.
        """
        if not self._in_string:
            self._curly_depth = 1 if self._after_colon and c in "“”" else 0
            if not c.isspace():
                self._after_colon = c == ":"
            return '"' if self._curly_depth else c
        if self._curly_depth and not self._escape:
            if c == "“":
                self._curly_depth += 1
            elif c == "”":
                self._curly_depth -= 1
                if not self._curly_depth:
                    return '"'
        return c

    def _feed_in_root(self, c: str, emitted_lines: list[ScannedLine]) -> None:
        if c in "“”" or not self._in_string:
            c = self._straighten_quote(c)
        if self._in_string:
            self._orphan_close_pending = ""
        else:
            had_tag_pending = bool(self._orphan_close_pending)
            if self._feed_think_tag_outside_string(c):
                self._reset_on_orphan_close(emitted_lines)
                return
            if self._think_depth > 0 or self._orphan_close_pending or (had_tag_pending and c == ">"):
                return
        if not self._root_is_array and not self._saw_lines_key:
            self._root_chars.append(c)
        if self._in_lines:
            self._process_in_lines(c, emitted_lines)
        elif self._in_tts:
            self._process_in_tts(c)
        elif self._in_other_val:
            self._process_in_other_val(c)
        else:
            self._process_root_level(c)
        if not self._root_is_array and self._phase == _PHASE_AFTER_ROOT:
            self._finish_flat_root_if_needed(emitted_lines)

    def _close_lines_array(self) -> None:
        self._in_lines = False
        if self._root_is_array:
            self._phase = _PHASE_AFTER_ROOT

    def _finish_line_elem(self, emitted_lines: list[ScannedLine]) -> None:
        self._elem_fields_end = 0
        raw_json = "".join(self._elem_chars)
        looks_merged = bool(
            _RE_NEXT_LINE_START.search(raw_json)
            or ("]" in raw_json and _has_unmatched_array_close(raw_json))
        )
        preparsed_ok = False
        obj: Any = None
        if looks_merged:
            preparsed_ok, obj = _try_parse_strict_line(raw_json)
            if not preparsed_ok:
                # A } went missing, so this "element" swallowed the lines after it
                # or the lines' own ]}. finish() splits it back into lines.
                return
        self._in_line_elem = False
        self._elem_chars = []
        if preparsed_ok:
            self._emit_validated_obj(obj, emitted_lines)
            return
        self._parse_and_emit_line(raw_json, emitted_lines)

    def _process_line_elem_char(self, c: str, emitted_lines: list[ScannedLine]) -> None:
        self._elem_chars.append(c)
        if self._in_string:
            self._escape, self._in_string = _step_string_char(c, self._escape)
            return
        if c == '"':
            self._in_string = True
            return
        if c == "{":
            self._elem_obj_depth += 1
            return
        if c == "," and self._elem_obj_depth == 1:
            self._elem_fields_end = len(self._elem_chars) - 1
            return
        if c == "}":
            self._elem_obj_depth -= 1
            if self._elem_obj_depth == 0:
                self._finish_line_elem(emitted_lines)

    def take_open_line(self) -> ScannedLine | None:
        """The line still being written, once its zh, ja and emotion are finished.

        Only the act fields are missing then, and the voice does not need them. Each finished
        field is looked at once; the line itself is still emitted when its object closes.
        """
        end, self._elem_fields_end = self._elem_fields_end, 0
        if not end or not self._in_line_elem:
            return None
        parsed, obj = _try_parse_strict_line("".join(self._elem_chars[:end]) + "}")
        if not parsed or not isinstance(obj, dict):
            return None
        chinese = self._guest_chinese if obj.get("by") and self._guest_name else self._chinese_voice
        if not ({"zh", "emotion"} if chinese else {"zh", "ja", "emotion"}) <= obj.keys():
            return None
        line, _ = validate_line(obj, ordinal=self._line_ordinal)
        if line is None or line.emotion is None:
            return None
        self._settle_text(line)
        return line

    def _finish_non_obj_elem(self) -> None:
        raw = "".join(self._non_obj_chars).strip()
        self.issues.append(f"skipped non-object element at ordinal {self._line_ordinal}: {raw}")
        self._line_ordinal += 1
        self._in_non_obj_elem = False
        self._non_obj_chars = []

    def _process_non_obj_elem_char(self, c: str) -> None:
        if self._in_string:
            self._non_obj_chars.append(c)
            self._escape, self._in_string = _step_string_char(c, self._escape)
            return
        if c == "]" and self._non_obj_arr_depth == 0:
            self._finish_non_obj_elem()
            self._close_lines_array()
            return
        if c == "," and self._non_obj_obj_depth == 0 and self._non_obj_arr_depth == 0:
            self._finish_non_obj_elem()
            return
        self._non_obj_chars.append(c)
        if c == '"':
            self._in_string = True
            return
        if c == "[":
            self._non_obj_arr_depth += 1
            return
        if c == "]":
            self._non_obj_arr_depth -= 1
            return
        if c == "{":
            self._non_obj_obj_depth += 1
            return
        if c == "}" and self._non_obj_obj_depth > 0:
            self._non_obj_obj_depth -= 1

    def _process_lines_gap_char(self, c: str) -> None:
        if self._in_gap_comment:
            self._in_gap_comment = c not in "\r\n"
            return
        if c.isspace() or c in ",，":
            return
        if c == "/":
            # {...}, // 打招呼 — a note after a line, not a line of its own.
            self._in_gap_comment = True
            return
        if c == "{":
            self._in_line_elem = True
            self._elem_obj_depth = 1
            self._elem_chars = ["{"]
            return
        if c == "]":
            self._close_lines_array()
            return
        # Non-object element
        self._in_non_obj_elem = True
        self._non_obj_chars = [c]
        self._non_obj_obj_depth = 0
        self._non_obj_arr_depth = 1 if c == "[" else 0
        if c == '"':
            self._in_string = True

    def _process_in_lines(self, c: str, emitted_lines: list[ScannedLine]) -> None:
        if self._in_line_elem:
            self._process_line_elem_char(c, emitted_lines)
            return
        if self._in_non_obj_elem:
            self._process_non_obj_elem_char(c)
            return
        self._process_lines_gap_char(c)

    def _process_in_tts(self, c: str) -> None:
        self._tts_chars.append(c)
        if self._in_string:
            self._escape, self._in_string = _step_string_char(c, self._escape)
            return
        if c == '"':
            self._in_string = True
            return
        if c == "{":
            self._tts_obj_depth += 1
            return
        if c == "}":
            self._tts_obj_depth -= 1
            if self._tts_obj_depth == 0:
                raw_json = "".join(self._tts_chars)
                self._in_tts = False
                self._tts_chars = []
                self._parse_tts_json(raw_json)

    def _process_in_other_val(self, c: str) -> None:
        at_top = self._other_obj_depth == 0 and self._other_arr_depth == 0
        if self._in_string:
            self._escape, self._in_string = _step_string_char(c, self._escape)
            if not self._in_string and at_top:
                self._in_other_val = False
            return
        if c == '"':
            self._in_string = True
            return
        if c == "{":
            self._other_obj_depth += 1
            return
        if c == "}":
            if self._other_obj_depth > 0:
                self._other_obj_depth -= 1
                return
            self._in_other_val = False
            self._phase = _PHASE_AFTER_ROOT
            return
        if c == "[":
            self._other_arr_depth += 1
            return
        if c == "]" and self._other_arr_depth > 0:
            self._other_arr_depth -= 1
            return
        if c == "," and at_top:
            self._in_other_val = False

    def _begin_other_val(self, c: str) -> None:
        self._other_obj_depth = 1 if c == "{" else 0
        self._other_arr_depth = 1 if c == "[" else 0
        if c == "}":
            self._in_other_val = False
            self._phase = _PHASE_AFTER_ROOT
            return
        self._in_other_val = True
        if c == '"':
            self._in_string = True
            self._escape = False

    def _process_root_key_char(self, c: str) -> None:
        if self._escape:
            self._key_chars.append(c)
            self._escape = False
            return
        if c == "\\":
            self._escape = True
            self._key_chars.append(c)
            return
        if c != '"':
            self._key_chars.append(c)
            return
        self._reading_key = False
        self._in_string = False
        raw_key = "".join(self._key_chars)
        try:
            key = json.loads(f'"{raw_key}"')
        except Exception:
            key = raw_key
        self._current_key = key
        if key == "lines":
            self._saw_lines_key = True
            self._root_chars = []
            self.format = "lines"
        elif key == "tts":
            self._saw_tts_key = True
        elif key not in ("zh", "ja"):
            self._saw_other_key = True
        self._waiting_colon = True

    def _start_root_value(self, c: str) -> None:
        if c.isspace():
            return
        self._waiting_value = False
        key = self._current_key
        self._current_key = None
        if key == "lines":
            if c == "[":
                self._in_lines = True
                return
            self.issues.append(f"lines value must be an array, got {c!r}")
            self._begin_other_val(c)
            return
        if key == "tts":
            if c == "{":
                self._in_tts = True
                self._tts_obj_depth = 1
                self._tts_chars = ["{"]
                return
            self.issues.append(f"tts value must be an object, got {c!r}")
            self._begin_other_val(c)
            return
        if key in ("zh", "ja"):
            if c == '"':
                self._saw_flat_line_key = True
                self.format = "lines"
            else:
                self._saw_other_key = True
        self._begin_other_val(c)

    def _process_root_level(self, c: str) -> None:
        if self._reading_key:
            self._process_root_key_char(c)
            return
        if self._waiting_colon:
            if c == ":":
                self._waiting_colon = False
                self._waiting_value = True
            elif c == "}":
                # 彼は"おはよう"と言った。: the quote ends the string early, so } arrives
                # while the remainder is still a key waiting for a colon.
                self._phase = _PHASE_AFTER_ROOT
            return
        if self._waiting_value:
            self._start_root_value(c)
            return
        if c == '"':
            self._start_reading_key()
        elif c == "}":
            self._phase = _PHASE_AFTER_ROOT

    def _apply_recovered_lines(
        self, parsed_objs: list[Any | None], tts_raw: str | None, trailing: str
    ) -> None:
        if tts_raw is not None and self.tts is None:
            self._parse_tts_json(tts_raw)
        self._in_line_elem = False
        self._elem_chars = []
        self.trailing_text = trailing
        for obj in parsed_objs:
            if obj is None:
                self.issues.append(f"JSON decode error in line {self._line_ordinal}: element never closed")
                self._line_ordinal += 1
                continue
            self._emit_validated_obj(obj, None)

    def _recover_open_line_elem(self) -> bool:
        """Salvages the lines inside an element whose quotes or braces never balanced.

        One line like {"zh": "他说“明天见"就走了。"} leaves the quotes unpaired for the rest of
        the reply, so every later line lands in the same open element. Splitting it where the
        next line starts keeps those lines. Only a reply that visibly ended (] or ]}) is
        salvaged: one that was cut off keeps just the lines that closed. Returns True if salvaged.
        """
        raw = "".join(self._elem_chars)
        close_re = _RE_ARRAY_CLOSE if self._root_is_array else _RE_LINES_ROOT_CLOSE
        matches = list(close_re.finditer(raw))
        if not matches:
            return False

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

            tts_raw = None if self._root_is_array else match.group(1)
            self._apply_recovered_lines(parsed_objs, tts_raw, trailing)
            return True
        return False

    def _resolve_truncation(self) -> bool:
        if self._phase == _PHASE_AFTER_ROOT:
            return False
        if self._phase == _PHASE_BEFORE_ROOT:
            if self._think_depth > 0 or _is_partial_think_open(self._tag_pending):
                self.issues.append("stream truncated inside thinking block")
                return True
            return False
        self.issues.append("stream truncated before root object closed")
        return True

    def finish(self) -> ScanResult:
        """Completes the scan and returns a ScanResult."""
        if self._phase != _PHASE_AFTER_ROOT and self._in_lines and self._in_line_elem and self.format == "lines":
            if self._recover_open_line_elem():
                self._phase = _PHASE_AFTER_ROOT
        truncated = self._resolve_truncation()
        # In legacy format or unknown, return no lines
        lines_to_return = list(self.lines) if self.format == "lines" else []
        return ScanResult(
            format=self.format,
            tts=self.tts,
            lines=lines_to_return,
            truncated=truncated,
            issues=list(self.issues),
            trailing_text=self.trailing_text,
        )
