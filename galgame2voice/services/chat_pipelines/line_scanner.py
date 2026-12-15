"""
Incremental quote-, escape-, and nesting-aware line scanner for the new LLM reply format.
Extracts complete line objects from streaming tokens without rescanning past buffers.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .line_json_repair import (
    _has_unmatched_array_close as _has_unmatched_array_close, _parses_as_line as _parses_as_line,
    _step_string_char, loads_line_json as loads_line_json, recover_open_line_elem,
    repair_line_quotes as repair_line_quotes, try_parse_complete_line_elem,
)
from .line_validation import (
    EMOTIONS as EMOTIONS, FX as FX, MOTIONS as MOTIONS, MOVES as MOVES,
    ScannedLine as ScannedLine, ScanResult as ScanResult, _RE_ASTERISK_SPAN as _RE_ASTERISK_SPAN,
    _RE_LEADING_NAME_LABEL as _RE_LEADING_NAME_LABEL, _RE_MARKDOWN_BOLD as _RE_MARKDOWN_BOLD,
    _act_word as _act_word, _leading_name_label as _leading_name_label,
    _match_named_label as _match_named_label, _show_asterisk_span as _show_asterisk_span,
    _strip_markdown_bold as _strip_markdown_bold, aggregate as aggregate,
    show_asterisk_actions as show_asterisk_actions, strip_speaker_label as strip_speaker_label,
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


class LineScanner:
    """
    Incremental quote-, escape-, and nesting-aware scanner for extracting
    lines from streaming LLM responses in O(total length) without regex.
    """

    def __init__(self, *, speaker_name: str | None = None) -> None:
        self._speaker_name: str | None = speaker_name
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
        self._can_open_array: bool = True
        self._fence_buf = self._tag_pending = self._orphan_close_pending = ""
        self._fence_consumed = self._root_is_array = False
        self._saw_lines_key = self._saw_flat_line_key = self._saw_tts_key = self._saw_other_key = False
        self._after_flat_line_root = self._after_tts_root = False
        self._root_chars: list[str] = []
        self._think_depth: int = 0
        self._reset_root_buffers()

    def _reset_root_buffers(self) -> None:
        self._in_string = self._escape = False
        self._reading_key = self._waiting_colon = self._waiting_value = False
        self._key_chars: list[str] = []
        self._current_key: str | None = None
        self._in_lines = self._in_tts = self._in_other_val = False

        self._tts_chars: list[str] = []
        self._elem_chars: list[str] = []
        self._non_obj_chars: list[str] = []
        self._tts_obj_depth = self._elem_obj_depth = self._non_obj_obj_depth = self._non_obj_arr_depth = 0
        self._other_obj_depth = self._other_arr_depth = 0
        self._in_line_elem = self._in_gap_comment = self._in_non_obj_elem = False

    def _record_line(self, line: ScannedLine, emitted_lines: list[ScannedLine] | None) -> None:
        if self._speaker_name:
            line.zh, line.ja = strip_speaker_label(line.zh, line.ja, self._speaker_name)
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

    def _feed_in_root(self, c: str, emitted_lines: list[ScannedLine]) -> None:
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
        raw_json = "".join(self._elem_chars)
        looks_merged, preparsed_ok, obj = try_parse_complete_line_elem(raw_json)
        if looks_merged and not preparsed_ok:
            return
        self._in_line_elem = False
        self._elem_chars = []
        if preparsed_ok:
            self._emit_validated_obj(obj, emitted_lines)
        else:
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
        if c == "}":
            self._elem_obj_depth -= 1
            if self._elem_obj_depth == 0:
                self._finish_line_elem(emitted_lines)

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
        """Salvages the lines inside an element whose quotes or braces never balanced."""
        recovered = recover_open_line_elem("".join(self._elem_chars), self._root_is_array)
        if recovered is None:
            return False
        parsed_objs, tts_raw, trailing = recovered
        self._apply_recovered_lines(parsed_objs, tts_raw, trailing)
        return True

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
            format=self.format, tts=self.tts, lines=lines_to_return,
            truncated=truncated, issues=list(self.issues), trailing_text=self.trailing_text,
        )
