"""Keeps a verbal tic in recent replies from feeding itself.

A model copies the pattern of its own last replies: three that open with 「呵呵，」 make a fourth likely. Asking it
to stop puts the word in front of it once more (a small test got more of them, not fewer), so the repeats are left
out of the replayed history instead.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable
from difflib import SequenceMatcher
from typing import Any

from galgame2voice.adapters.base import ChatMessage

_REPLIES = 5
_SAME_OPENING = 3
_SAME_LINE = 2
# 「八点见」 and 「九点见」 are as alike as a tic is; only one that comes up this often is taken for a tic.
_ALIKE_LINE = 3
_ALIKE = 0.8
_MAX_OPENING = {"zh": 4, "ja": 6}
_MIN_LINE = 6
_RE_OPENING = re.compile(r"\s*([^\s，。！？、…,.!?~～—―・「」『』（）()♪♡]+)[\s，。！？、…,.!?~～—―・♪♡]+(?=[^\s」』）)])")


def _payload(content: str) -> dict[str, Any] | None:
    """A replayed reply, or None when it is not in the per-line format."""
    try:
        payload = json.loads(content)
        lines = payload["lines"]
    except (TypeError, ValueError, KeyError):
        return None
    usable = isinstance(lines, list) and lines and all(
        isinstance(line, dict) and isinstance(line.get("zh"), str) and isinstance(line.get("ja"), str) for line in lines
    )
    return payload if usable else None


def _opening(text: str, lang: str) -> re.Match[str] | None:
    """The interjection or name before the first pause, when something more is said after it."""
    match = _RE_OPENING.match(text)
    return match if match and len(match[1]) <= _MAX_OPENING[lang] else None


def _repeated(per_reply: Iterable[set[str]], times: int) -> set[str]:
    return {text for text, count in Counter(text for reply in per_reply for text in reply).items() if count >= times}


def _words(line: str) -> str:
    return "".join(char for char in line if char.isalnum())


def _alike(one: str, other: str) -> bool:
    match = SequenceMatcher(None, one, other, autojunk=False)
    return match.real_quick_ratio() >= _ALIKE and match.quick_ratio() >= _ALIKE and match.ratio() >= _ALIKE


def _said_again(said: list[list[str]]) -> set[tuple[int, str]]:
    """The lines among ``said``, each with its reply's place, that nearly the same line stands for in later replies."""
    lines = [(place, line, words) for place, reply in enumerate(said) for line in reply if len(words := _words(line)) >= _MIN_LINE]
    again: set[tuple[int, str]] = set()
    for _, _, words in lines:
        alike = [(place, line) for place, line, other in lines if _alike(words, other)]
        places = {place for place, _ in alike}
        if len(places) >= _ALIKE_LINE:
            again |= {found for found in alike if found[0] != max(places)}
    return again


def without_repeats(messages: list[ChatMessage]) -> list[ChatMessage]:
    """``messages`` with the openings and lines the last few replies keep reusing left out of them."""
    recent = [
        (index, payload) for index, message in enumerate(messages)
        if message.role == "assistant" and (payload := _payload(message.content))
    ][-_REPLIES:]
    openings = {
        lang: _repeated(
            ({match[1]} for _, payload in recent if (match := _opening(payload["lines"][0][lang], lang))), _SAME_OPENING
        )
        for lang in ("zh", "ja")
    }
    stale = _repeated(
        ({line["zh"] for line in payload["lines"] if len(line["zh"]) >= _MIN_LINE} for _, payload in recent), _SAME_LINE
    )
    again = _said_again([[line["zh"] for line in payload["lines"]] for _, payload in recent])
    result = list(messages)
    told: set[str] = set()
    for place, (index, payload) in reversed(list(enumerate(recent))):
        lines = payload["lines"]
        first = dict(lines[0])
        for lang, words in openings.items():
            match = _opening(first[lang], lang)
            if match and match[1] in words:
                first[lang] = first[lang][match.end():]
        # The newest use of a repeated line stays, so the character knows it was said; no reply is left empty.
        kept = [
            line for line, was in zip((first, *lines[1:]), lines, strict=True) if line["zh"] not in told and (place, was["zh"]) not in again
        ] or [first]
        told |= stale & {line["zh"] for line in lines}
        if kept != lines:
            result[index] = ChatMessage(
                role="assistant", content=json.dumps({**payload, "lines": kept}, ensure_ascii=False)
            )
    return result
