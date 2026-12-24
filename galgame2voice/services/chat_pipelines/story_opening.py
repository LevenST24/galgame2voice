"""The situation the player chose for a chat to begin with, such as 「突然下雨，我们挤在同一个屋檐下」."""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Sequence
from typing import Any

# The player writes up to 300; one from a character card may be this long.
MAX_OPENING_CHARS = 1500
# How much of a card's opening is repeated once the chat itself says what happened.
_LATER_CHARS = 400


def _one_line(text: str) -> str:
    plain = "".join(" " if unicodedata.category(char) == "Cc" else char for char in text)
    return " ".join(plain.split())[:MAX_OPENING_CHARS]


def get_story_opening(session: Any | None) -> str:
    """The chosen situation on one line; empty for a chat that has none."""
    try:
        settings = json.loads(getattr(session, "settings_json", None) or "{}")
    except (TypeError, ValueError):
        return ""
    chosen = settings.get("advOpening") if isinstance(settings, dict) else None
    if not isinstance(chosen, str):
        return ""
    return _one_line(chosen)


def build_story_opening_hint(
    session: Any | None, *, beginning: bool, can_name_place: bool, written: Sequence[Any] = (),
) -> str | None:
    """``beginning``: the character has not said anything in this chat yet; ``written``: the openings in its pack."""
    opening = get_story_opening(session)
    if not opening:
        return None
    if beginning:
        rule = "现在就在这个情景里，直接从其中的一刻演起，不要把它复述一遍，也不要当成在讲故事。"
        if can_name_place:
            rule += "情景里说了地点的话，第一句的 scene 写上那个地点。"
    else:
        rule = "剧情从那里开始，现在到了哪一步以对话里发生的为准，不要倒回去重演。"
    if any(_one_line(entry.text) == opening for entry in written):
        if beginning:
            rule += "第一句照它的意思和语气来说，里面有你说的话就用上。"
        elif len(opening) > _LATER_CHARS:
            opening = f"{opening[:_LATER_CHARS]}……"
        whose = "作者替你写好的第一幕：「{}」（写的是你的视角，里面和你相处的人就是玩家；玩家的反应由玩家自己说，不要替玩家决定）"
    else:
        whose = "玩家选的情景：「{}」（里面的「我」是玩家，「你」是你）"
    return (
        f"【这段聊天的开场】{whose.format(opening)}。{rule}"
        "它和现实的时间、你们上一次聊的内容对不上时，以这个情景为准。"
    )
