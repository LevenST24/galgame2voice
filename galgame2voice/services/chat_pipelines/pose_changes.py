"""Poses and small motions for a character the model leaves standing still."""

from __future__ import annotations

import json
import re
from typing import Any, Iterable

# Turns a pose is held before it changes with a new emotion, and before it changes anyway.
HOLD_TURNS = 2
MAX_HOLD_TURNS = 3

# What a pose's name says about the emotions it suits. Poses without a match are still used.
_POSE_MOODS: tuple[tuple[tuple[str, ...], frozenset[str]], ...] = (
    (("抱臂", "叉腰"), frozenset({"angry", "tsundere", "cool"})),
    (("抬手", "伸手", "竖指", "抬到", "撩", "张开", "自信"), frozenset({"happy"})),
    (("胸口", "胸前", "指尖", "交叠", "背在", "背手"), frozenset({"shy", "gentle"})),
    (("思考", "下巴", "抵唇", "托"), frozenset({"cool", "gentle"})),
    (("手臂", "抱在", "垂手", "握拳"), frozenset({"sad", "shy"})),
)


def pose_rest(history: Iterable[Any]) -> dict[str, Any]:
    """How many assistant turns in a row kept one pose, and the emotion the last one ended on."""
    turns, emotion, held = 0, None, None
    for message in reversed(list(history)):
        if message.role != "assistant":
            continue
        try:
            lines = json.loads(message.content)["lines"]
            poses = {line["act"]["pose"] for line in lines if (line.get("act") or {}).get("pose")}
            if emotion is None and lines:
                emotion = lines[-1].get("emotion")
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        held = held or next(iter(poses), None)
        if poses - {held}:
            break
        turns += 1
    return {"turns": turns, "emotion": emotion}


def due_pose(
    menu: dict[str, Any] | None, current: str | None, *, emotion: str | None, face: str | None
) -> str | None:
    """Another pose to take on this line, or ``None`` while the current one may stay."""
    rest = menu.get("pose_rest") if isinstance(menu, dict) else None
    if not rest or menu is None or rest["turns"] < HOLD_TURNS:
        return None
    if rest["turns"] < MAX_HOLD_TURNS and emotion == rest["emotion"]:
        return None
    poses: list[str] = menu["poses"]
    names = menu.get("pose_names") or {}
    start = poses.index(current) if current in poses else 0
    options = []
    for pose in poses[start + 1:] + poses[:start]:
        name = names.get(pose) or ""
        # 「正面·睡乱发」 is 「正面」 with another hairstyle, which must not come and go by itself.
        if any(name.startswith(f"{other}·") for key, other in names.items() if key != pose and other):
            continue
        if face and face not in (menu.get("look_faces") or {}).get(pose, ()):
            continue
        options.append((not any(emotion in moods and any(w in name for w in words) for words, moods in _POSE_MOODS), pose))
    return min(options, key=lambda option: option[0])[1] if options else None


_MOTION_CUES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^(?:诶|咦|欸|哇|呀|什么)[！!？?—…~～]|吓我一跳|吓了一跳"), "startle"),
    (re.compile(r"^(?:唉|哎……|哎…|呼……)|真拿你没办法"), "sigh"),
    (re.compile(r"^(?:不行|不要(?!忘)|才不|不可以|不对)"), "head-shake"),
    (re.compile(r"^(?:嗯[，。！!～~]|好(?:啊|呀|的)|当然|没错|对(?:啊|呀))"), "nod"),
)


def cue_motion(zh: str, emotion: str | None) -> str | None:
    """The motion the words of a line ask for: 「嗯，」 nods, 「诶？」 starts, a cheer bounces."""
    text = zh.strip()
    for pattern, motion in _MOTION_CUES:
        if pattern.search(text):
            return motion
    if emotion == "happy" and re.search(r"[！!][～~]?$", text):
        return "bounce"
    return "fidget" if emotion == "shy" and "…" in text else None


__all__ = ["cue_motion", "due_pose", "pose_rest"]
