"""「（摸摸你的头）」: what the player does instead of saying, written in brackets."""

from __future__ import annotations

import re

# At the start of a line, or between asterisks as chat habits from elsewhere have it. A bracket after
# words is usually an aside, and one without words a kaomoji or a number.
_RE_ACTION = re.compile(r"^\s*[（(][^（()）\n]*[\u4e00-\u9fff][^（()）\n]*[)）]|\*[^*\n]*[\u4e00-\u9fff][^*\n]*\*", re.M)


def build_player_action_hint(user_prompt: str) -> str | None:
    if not _RE_ACTION.search(user_prompt):
        return None
    return (
        "【玩家的动作】玩家这条消息里，括号或星号中的是玩家正在做的动作或神情，不是说出口的话；里面的「我」是玩家，「你」是你。"
        "当作刚刚真的发生了，照你的性格和你们现在的关系作出反应：高兴、害羞、惊讶、躲开或不让都可以，表情和小动作跟着变。"
        "不要复述这个动作，也不要替玩家说话或再做别的动作。"
    )


__all__ = ["build_player_action_hint"]
