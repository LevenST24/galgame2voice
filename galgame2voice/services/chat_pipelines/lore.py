"""Tells the character the parts of its world (「设定资料」) that the chat has just touched on."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from galgame2voice.schemas.character_behavior_rules import LoreEntry

# This message, the reply before it and the message before that: enough for 「它是谁养的」 to still find its subject.
_MESSAGES = 3
_MAX_ENTRIES = 6
_MAX_CHARS = 2000
_HEADER = (
    "【相关设定】\n"
    "下面是你和你的世界里固定的设定，因为刚才聊到了才列出来。说到时以它为准，"
    "不要逐条复述，没问到的不用主动解释。"
)


def _mentioned(keyword: str, text: str) -> bool:
    if keyword.isascii():
        # 「Al」 is not in 「also」, but is in 「问Al吧」.
        return re.search(rf"(?<![a-z0-9]){re.escape(keyword)}(?![a-z0-9])", text) is not None
    return keyword in text


def pick_lore(entries: Iterable[LoreEntry], messages: Sequence[str]) -> list[str]:
    """What fits, the newest message's subjects first, given back in the author's order."""
    recent = [message.lower() for message in messages[-_MESSAGES:]][::-1]
    found: list[tuple[int, int, str]] = []
    for order, entry in enumerate(entries):
        words = [keyword.lower() for keyword in entry.keywords]
        age = next((i for i, text in enumerate(recent) if any(_mentioned(word, text) for word in words)), None)
        if age is not None:
            found.append((age, order, entry.content))
    picked: list[tuple[int, str]] = []
    room = _MAX_CHARS
    for _age, order, content in sorted(found):
        if len(picked) == _MAX_ENTRIES:
            break
        # One entry longer than the limit is still worth its beginning; later ones have to fit whole.
        if picked and len(content) > room:
            continue
        picked.append((order, content[:room]))
        room -= len(content)
    return [content for _order, content in sorted(picked)]


def build_lore_block(entries: Sequence[LoreEntry], messages: Sequence[str]) -> str | None:
    lines = pick_lore(entries, messages) if entries else []
    return "\n".join([_HEADER, *(f"- {line}" for line in lines)]) if lines else None
