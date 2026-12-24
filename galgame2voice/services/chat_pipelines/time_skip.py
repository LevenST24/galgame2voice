"""「【第二天早上】」: the player lets the story go on later (adv/time_skip.js)."""

from __future__ import annotations

import re

_RE_SKIP = re.compile(r"^\s*【([^【】\n]*[\u4e00-\u9fff][^【】\n]*)】")


def build_time_skip_hint(user_prompt: str, *, can_name_place: bool) -> str | None:
    found = _RE_SKIP.match(user_prompt)
    if not found:
        return None
    place = "换了地点的话，第一句的 scene 写上那个地点。" if can_name_place else ""
    return (
        f"【时间跳过】玩家让剧情往后跳，现在是「{found[1].strip()}」，中间的时间已经过去。"
        "直接从那一刻演起，由你开口：说你那时会说的话，可以带到中间发生的小事，之前约好的事要接得上。"
        f"{place}不要复述这句话，不要问时间为什么变了，也不要替玩家说话或做决定。它和现实的时间对不上时，以剧情为准。"
    )


__all__ = ["build_time_skip_hint"]
