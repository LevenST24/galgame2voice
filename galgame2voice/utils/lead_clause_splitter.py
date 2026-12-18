"""Lead-clause splitting helpers for progressive TTS playback."""

import re

_LEAD_STRONG_PUNCT = frozenset("。！？!?\n")
_LEAD_CLAUSE_PUNCT = frozenset("、，,…⋯\u2014\u2015\u2500\u2501")
_OPEN_QUOTES: dict[str, str] = {"「": "」", "『": "』", "“": "”", "‘": "’"}
_CLOSE_QUOTES = frozenset(_OPEN_QUOTES.values())
_CLOSE_CUE_SET = frozenset("）)】]〗〕")
_TAIL_FORBIDDEN_START = _LEAD_STRONG_PUNCT | _LEAD_CLAUSE_PUNCT | _CLOSE_QUOTES | _CLOSE_CUE_SET
_RE_WORD_CHAR = re.compile(
    r'[A-Za-z0-9\uff10-\uff19\uff21-\uff3a\uff41-\uff5a\u3007'
    r'\u3041-\u3096\u30a1-\u30fa\uff66-\uff6f\uff71-\uff9d\u3400-\u4dbf\u4e00-\u9fff]'
)
_RE_LEAD_CLAUSE_TRAILING_PUNCT = re.compile(
    r'[、，,\s…⋯\.\u2014\u2015\u2500\u2501〜~ー\-」』"\'”’\)）\]】〗〕]+$'
)


def _quote_state(text: str) -> tuple[list[str], bool, bool]:
    """Returns (unclosed_directional_closers, in_straight_double, in_straight_single)."""
    stack: list[str] = []
    in_double = False
    in_single = False
    n = len(text)
    for idx, ch in enumerate(text):
        if ch in _OPEN_QUOTES:
            stack.append(_OPEN_QUOTES[ch])
        elif ch in _CLOSE_QUOTES:
            if stack and stack[-1] == ch:
                stack.pop()
            elif ch in stack:
                while stack and stack[-1] != ch:
                    stack.pop()
                if stack:
                    stack.pop()
        elif ch == '"':
            in_double = not in_double
        elif ch == "'":
            prev_alnum = idx > 0 and text[idx - 1].isascii() and text[idx - 1].isalnum()
            next_alnum = idx + 1 < n and text[idx + 1].isascii() and text[idx + 1].isalnum()
            if prev_alnum and next_alnum:
                continue
            if in_single:
                in_single = False
            elif not prev_alnum:
                in_single = True
    return stack, in_double, in_single


def _has_unclosed_quotes(text: str) -> bool:
    """True when directional or paired quotation marks opened in text have not closed yet."""
    stack, in_double, in_single = _quote_state(text)
    return bool(stack) or in_double or in_single


def _consume_attached_closers(text: str, end: int) -> int:
    """Advances end past closing quotes/brackets immediately attached to punctuation."""
    n = len(text)
    while end < n:
        ch = text[end]
        if ch in _CLOSE_QUOTES or ch in _CLOSE_CUE_SET:
            end += 1
        elif ch == '"':
            _, in_double, _ = _quote_state(text[:end])
            if in_double:
                end += 1
            else:
                break
        elif ch == "'":
            _, _, in_single = _quote_state(text[:end])
            if in_single:
                end += 1
            else:
                break
        else:
            break
    return end


def _is_safe_lead_split(
    head: str,
    tail: str,
    *,
    min_head_chars: int,
    max_head_chars: int,
    min_tail_chars: int,
) -> bool:
    """Checks length bounds, balanced enclosures, numeric commas, and quotative cohesion."""
    from galgame2voice.utils.text_splitter import (
        _RE_ENDS_WITH_QUOTE,
        _RE_QUOTATIVE_START,
        ends_inside_number,
        has_unclosed_cue_brackets,
    )

    if not (min_head_chars <= len(head) <= max_head_chars):
        return False
    if len(tail) < min_tail_chars:
        return False
    if tail[0] in _TAIL_FORBIDDEN_START:
        return False
    if ends_inside_number(head):
        return False
    if has_unclosed_cue_brackets(head) or head.count("＊") % 2 != 0:
        return False
    if _has_unclosed_quotes(head):
        return False
    if _RE_ENDS_WITH_QUOTE.search(head) and _RE_QUOTATIVE_START.match(tail):
        return False
    return bool(_RE_WORD_CHAR.search(head) and _RE_WORD_CHAR.search(tail))


def split_lead_voice_clauses(
    text: str,
    *,
    min_total_chars: int = 38,
    min_head_chars: int = 10,
    max_head_chars: int = 34,
    min_tail_chars: int = 8,
) -> list[str]:
    """Splits a long lead spoken line into at most 2 natural TTS clauses ``[head, tail]``.

    Returns ``[]`` for empty/whitespace-only text, ``[text]`` unchanged when the line is
    short (``<= min_total_chars``), has no safe natural boundary within
    ``[min_head_chars, max_head_chars]``, would split inside unclosed quotes/brackets/numbers,
    or would leave a fragment shorter than ``min_head_chars`` / ``min_tail_chars``.

    Prefers strong sentence boundaries (``。！？!?\\n`` + attached closing quotes) over
    natural clause boundaries (``、，,…—``) gated by ``is_natural_clause_boundary``.
    """
    from galgame2voice.utils.text_splitter import (
        _is_number_comma,
        has_unclosed_cue_brackets,
        is_natural_clause_boundary,
    )

    if not text or not text.strip():
        return []
    stripped = text.strip()
    if (
        len(stripped) <= min_total_chars
        or min_head_chars <= 0
        or min_tail_chars <= 0
        or max_head_chars < min_head_chars
        or len(stripped) < min_head_chars + min_tail_chars
    ):
        return [text]

    n = len(stripped)
    first_clause_split: list[str] | None = None
    i = 0
    while i < n:
        if i > max_head_chars and len(stripped[:i].strip()) > max_head_chars:
            break
        ch = stripped[i]
        if ch in _LEAD_STRONG_PUNCT:
            end = i + 1
            while end < n and stripped[end] in _LEAD_STRONG_PUNCT:
                end += 1
            end = _consume_attached_closers(stripped, end)
            head = stripped[:end].strip()
            tail = stripped[end:].strip()
            if _is_safe_lead_split(
                head,
                tail,
                min_head_chars=min_head_chars,
                max_head_chars=max_head_chars,
                min_tail_chars=min_tail_chars,
            ):
                return [head, tail]
            i = end
            continue
        if ch in _LEAD_CLAUSE_PUNCT:
            if ch in ",，" and _is_number_comma(stripped, i):
                i += 1
                continue
            end = i + 1
            while end < n and stripped[end] in _LEAD_CLAUSE_PUNCT:
                if stripped[end] in ",，" and _is_number_comma(stripped, end):
                    break
                end += 1
            if end < n and stripped[end] in _LEAD_STRONG_PUNCT:
                # Punctuation like "……！" or "——？" belongs to the upcoming strong boundary.
                i = end
                continue
            if first_clause_split is None and not has_unclosed_cue_brackets(stripped[:i]):
                end_with_closers = _consume_attached_closers(stripped, end)
                head = stripped[:end_with_closers].strip()
                tail = stripped[end_with_closers:].strip()
                if _is_safe_lead_split(
                    head,
                    tail,
                    min_head_chars=min_head_chars,
                    max_head_chars=max_head_chars,
                    min_tail_chars=min_tail_chars,
                ):
                    clause = _RE_LEAD_CLAUSE_TRAILING_PUNCT.sub("", head)
                    if is_natural_clause_boundary(clause):
                        first_clause_split = [head, tail]
                end = end_with_closers
            i = end
            continue
        i += 1

    return first_clause_split if first_clause_split is not None else [text]
