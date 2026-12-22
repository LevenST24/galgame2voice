"""How much the character says per reply, as the player chose it for this chat."""

from __future__ import annotations

import json
from typing import Any

_LENGTHS = {
    "short": "只写 1 到 2 行，说完最想说的就停，不要展开",
    "medium": "写 3 到 4 行",
    "long": "写 5 到 8 行，多讲些细节、感受或正在发生的事，但不要重复同一个意思",
}


def build_reply_length_hint(session: Any | None) -> str | None:
    """None while the player leaves the length to the character."""
    try:
        settings = json.loads(getattr(session, "settings_json", None) or "{}")
    except (TypeError, ValueError):
        return None
    chosen = settings.get("advReplyLength") if isinstance(settings, dict) else None
    rule = _LENGTHS.get(chosen) if isinstance(chosen, str) else None
    return f"【这次说多少】lines {rule}。之前的回复更长或更短都不用管，以这里为准。" if rule else None
