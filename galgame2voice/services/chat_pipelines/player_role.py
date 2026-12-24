"""Who the player is in the story: what they wrote for this character, and the name on their text box."""

from __future__ import annotations

import json
from typing import Any

MAX_ROLE_CHARS = 1000
_DEFAULT_NAMES = {"", "我", "你", "玩家", "Player"}


def get_player_name(session: Any | None) -> str:
    """The name the player chose for this chat on one line; empty while it is still 「我」."""
    try:
        name = json.loads(getattr(session, "settings_json", None) or "{}").get("advPlayerName")
    except (TypeError, ValueError, AttributeError):
        return ""
    name = " ".join(name.split()) if isinstance(name, str) else ""
    return "" if name in _DEFAULT_NAMES else name[:80]


def get_player_role(profile: Any | None) -> str:
    role = getattr(profile, "player_role", None)
    return role.strip()[:MAX_ROLE_CHARS] if isinstance(role, str) else ""


def build_player_role_block(profile: Any | None, session: Any | None) -> str | None:
    name, role = get_player_name(session), get_player_role(profile)
    if not name and not role:
        return None
    lines = ["【玩家是谁】"]
    if name:
        lines.append(f"玩家叫「{name}」。玩家另外说过希望你怎么称呼时，照那个称呼。")
    if role:
        lines.append(
            "下面是玩家写的自己在故事里的身份（里面的「我」是玩家，「你」是你）。这些你早就知道，"
            "照这个身份和关系相处；关系远近和别处写的不一样时，以这里为准。不要复述，也不要替玩家说话或行动。\n"
            f"{role}"
        )
    return "\n".join(lines)
