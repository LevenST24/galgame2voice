"""「旁白」: lines between the character's own that say what happens. They are shown, never voiced.

The model writes them as ``{"zh": "…", "ja": "", "aside": true}``; the app keeps the mark in ``act``.
"""

from __future__ import annotations

import json
from typing import Any

from galgame2voice.adapters.base import ChatMessage

MAX_ASIDE_LINES = 2


def wants_narration(session: Any | None) -> bool:
    try:
        settings = json.loads(getattr(session, "settings_json", None) or "{}")
    except (TypeError, ValueError):
        return False
    return isinstance(settings, dict) and settings.get("advNarration") is True


def build_narration_hint(session: Any | None, character_name: str, *, chinese_voice: bool = False) -> str | None:
    if not wants_narration(session):
        return None
    name = character_name.strip() or "角色"
    shape, fields = ('{"zh": "旁白内容", "aside": true}', "两") if chinese_voice else ('{"zh": "旁白内容", "ja": "", "aside": true}', "三")
    return (
        f"【旁白】台词之间可以插旁白，写成 lines 里单独的一行：{shape}，只有这{fields}个字段。"
        f"写{name}此刻的动作、神情，或周围正在发生的事；用第三人称称呼{name}，称玩家为「你」，每行不超过 40 个字。\n"
        f"第一行必须是{name}说的话。一次回复写一行，最多 {MAX_ASIDE_LINES} 行，没什么值得写就不写；不算在说多少行里。"
        "不要复述台词，不要替玩家说话、行动或决定心情。台词里仍然只写说出口的话。"
    )


def without_narration(messages: list[ChatMessage]) -> list[ChatMessage]:
    """The replayed replies without their narration, so a chat where it was switched off does not go on with it."""
    result = []
    for message in messages:
        if message.role == "assistant" and '"aside": true' in message.content:
            try:
                payload = json.loads(message.content)
                spoken = [line for line in payload["lines"] if not line.get("aside")]
            except (AttributeError, KeyError, TypeError, ValueError):
                spoken = []
            if spoken:
                content = json.dumps({**payload, "lines": spoken}, ensure_ascii=False)
                message = message.model_copy(update={"content": content})
        result.append(message)
    return result


__all__ = ["build_narration_hint", "wants_narration", "without_narration"]
