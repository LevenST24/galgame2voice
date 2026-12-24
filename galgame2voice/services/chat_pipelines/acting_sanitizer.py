"""Per-line act sanitization helpers for the P2b reply format."""

from __future__ import annotations

import logging
from typing import Any

from galgame2voice.services.chat_pipelines.line_scanner import FX, MOTIONS, MOVES

logger = logging.getLogger("galgame2voice.services.chat_pipelines.acting_menu")

ACT_FIELDS = ("face", "pose", "motion", "blush", "fx", "move", "scene", "aside")


def match_scene_name(text: str, names: dict[str, str]) -> str | None:
    """The scene key whose name is ``text``, or whose name it extends (游乐园门口 is 游乐园)."""
    for key, name in names.items():
        if name == text:
            return key
    inside = [(len(name), key) for key, name in names.items() if len(name) >= 2 and name in text]
    return max(inside, key=lambda item: item[0])[1] if inside else None


def _repair_face(act: dict, menu: dict, current_pose: str | None) -> dict:
    """Saves an expression that small models write slightly wrong.

    A pose id in ``face`` is meant as the pose. A label only another pose is drawn with brings that
    pose along, unless the line chose one. Otherwise the closest label of the pose is used.
    """
    face, poses, look_faces = act.get("face"), menu.get("poses") or [], menu.get("look_faces") or {}
    if not isinstance(face, str) or not face:
        return act
    if face in poses:
        rest = {key: value for key, value in act.items() if key != "face"}
        return {**rest, "pose": act["pose"] if act.get("pose") in poses else face}
    pose = act["pose"] if act.get("pose") in poses else None
    labels = look_faces.get(pose or current_pose or menu.get("default_pose")) or menu.get("faces") or []
    if face in labels:
        return act
    if pose is None:
        other = next((pid for pid in poses if face in look_faces.get(pid, ())), None)
        if other:
            return {**act, "pose": other}
    # 「笑」 alone is too little to look for in reverse, but 「微笑」 has it.
    close = [label for label in labels if face in label or (len(label) >= 2 and label in face)]
    return {**act, "face": min(close, key=lambda label: abs(len(label) - len(face)))} if close else act


def _log_drop(character: str, line_index: int, field: str, value: Any, reason: str) -> None:
    logger.info(
        "Dropped act field %s for %s at line %d: %s (%s)",
        field,
        character,
        line_index,
        repr(value)[:40],
        reason,
    )


def sanitize_act(
    act: Any,
    menu: dict | None,
    *,
    line_index: int,
    character: str,
    current_pose: str | None = None,
) -> dict:
    """Drops invalid act fields individually, keeping every valid member of the line."""
    if not isinstance(act, dict):
        logger.info(
            "Dropped act for %s at line %d: %s (act is not a dict)",
            character,
            line_index,
            repr(act)[:40],
        )
        return {}

    if isinstance(menu, dict):
        act = _repair_face(act, menu, current_pose)
    faces = menu.get("faces") if isinstance(menu, dict) else None
    poses = menu.get("poses") if isinstance(menu, dict) else None
    scenes = menu.get("scenes") if isinstance(menu, dict) else None
    allowed_faces = faces if isinstance(faces, list) else []
    allowed_poses = poses if isinstance(poses, list) else []
    allowed_scenes = [s for s in scenes if isinstance(s, str) and s] if isinstance(scenes, list) else []
    blush_available = bool(menu.get("blush")) if isinstance(menu, dict) else False

    clean: dict[str, Any] = {}

    # 1. Validate pose first
    effective_pose = None
    if "pose" in act:
        val = act["pose"]
        if menu is None:
            _log_drop(character, line_index, "pose", val, "no acting menu")
        elif not isinstance(val, str) or val not in allowed_poses:
            _log_drop(character, line_index, "pose", val, "pose not in menu")
        else:
            clean["pose"] = val
            effective_pose = val

    if effective_pose is None:
        if current_pose and current_pose in allowed_poses:
            effective_pose = current_pose
        elif isinstance(menu, dict) and menu.get("default_pose") in allowed_poses:
            effective_pose = menu["default_pose"]
        elif allowed_poses:
            effective_pose = allowed_poses[0]

    if isinstance(menu, dict) and isinstance(menu.get("look_blush"), dict):
        blush_available = bool(menu["look_blush"].get(effective_pose))

    # 2. Determine allowed faces for the effective look
    if isinstance(menu, dict) and "look_faces" in menu and effective_pose in menu["look_faces"]:
        look_allowed_faces = menu["look_faces"][effective_pose]
    else:
        look_allowed_faces = allowed_faces

    # 3. Validate face against effective look
    if "face" in act:
        val = act["face"]
        if menu is None:
            _log_drop(character, line_index, "face", val, "no acting menu")
        elif not isinstance(val, str):
            _log_drop(character, line_index, "face", val, "face must be a string")
        elif val not in look_allowed_faces:
            _log_drop(character, line_index, "face", val, "face not in menu")
        else:
            clean["face"] = val

    # 4. Validate motion, blush, fx
    for field in ("motion", "blush", "fx", "move"):
        if field not in act:
            continue
        value = act[field]
        if field == "motion":
            if value is None or value in MOTIONS:
                clean["motion"] = value
            else:
                _log_drop(character, line_index, field, value, "motion not allowed")
        elif field == "move":
            if isinstance(value, str) and value in MOVES:
                clean["move"] = value
            else:
                _log_drop(character, line_index, field, value, "move not allowed")
        elif field == "blush":
            if not isinstance(value, bool):
                _log_drop(character, line_index, field, value, "blush must be a boolean")
            elif value and not blush_available:
                _log_drop(character, line_index, field, value, "blush not available")
            else:
                clean["blush"] = value
        elif field == "fx":
            if value is None or value in FX:
                clean["fx"] = value
            else:
                _log_drop(character, line_index, field, value, "fx not allowed")

    # 5. Validate scene against advertised scene whitelist
    if "scene" in act:
        val = act["scene"]
        if menu is None:
            _log_drop(character, line_index, "scene", val, "no acting menu")
        elif not isinstance(val, str) or not val.strip():
            _log_drop(character, line_index, "scene", val, "scene must be a string")
        else:
            candidate = val.strip()
            other_scenes = menu.get("other_scenes") or {}
            if allowed_scenes and not candidate.isascii():
                # The work's own scene first, then another work's, else a place with no picture.
                key = match_scene_name(candidate, menu.get("scene_names") or {}) or match_scene_name(
                    candidate, other_scenes
                )
                clean["scene" if key else "place"] = key or candidate
            elif candidate in allowed_scenes or candidate in other_scenes:
                clean["scene"] = candidate
            elif "/" not in candidate:
                suffix = f"/{candidate}"
                matches = [sid for sid in allowed_scenes if sid.endswith(suffix)]
                if len(matches) == 1:
                    clean["scene"] = matches[0]
                else:
                    _log_drop(character, line_index, "scene", val, "scene not in menu")
            else:
                _log_drop(character, line_index, "scene", val, "scene not in menu")

    if act.get("aside") is True:
        clean["aside"] = True

    # 6. Log unsupported act keys
    for field, value in act.items():
        if field not in ACT_FIELDS:
            _log_drop(character, line_index, str(field), value, "unsupported act key")

    return clean


__all__ = ["ACT_FIELDS", "_log_drop", "sanitize_act"]
