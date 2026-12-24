"""Lets the character lead when the player's whole turn is a silent 「……」."""

from __future__ import annotations

import re

_RE_SILENCE = re.compile(r"[…\s]+")
_RULES = "不要追问玩家为什么不说话，也不要替玩家说话、行动或做决定。"


def build_silent_turn_hint(user_prompt: str, *, opening: bool, returning: bool = False, staged: bool = False) -> str | None:
    """``opening`` is True while the character has not said anything in this chat yet.

    ``returning``: the player is back after hours, so going on mid-topic would sound odd.
    ``staged``: the player chose a situation for the chat to begin with, so there is more to say than hello.
    """
    if "…" not in user_prompt or not _RE_SILENCE.fullmatch(user_prompt):
        return None
    if opening and staged:
        lead = "这次聊天由你先开口：说一句你在开场情景里此刻会说的话，让玩家容易接话。"
    elif opening:
        lead = "这次聊天由你先开口：自然地打个招呼，说一件此刻你会说的事，让玩家容易接话。"
    elif returning:
        lead = "玩家隔了一阵刚回来：先自然地打个招呼，再接上次没说完的事或讲点新的，不要重复说过的话。"
    else:
        lead = "由你接着说：顺着刚才的话往下讲，或者讲到新的事，让对话有进展，不要重复说过的话。"
    return f"【玩家没有说话】玩家只是看着你，等你开口。{lead}{_RULES}"
