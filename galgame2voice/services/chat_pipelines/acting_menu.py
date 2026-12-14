"""Acting menu for the P2b reply format and per-line act sanitization.

The menu advertises only choices a whole-image or layered portrait pack can actually render,
so the model is never asked for a face, pose or blush overlay that does not exist.
"""

from __future__ import annotations

import logging
from pathlib import Path
import re
from typing import Any, Iterable

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.services.chat_pipelines.line_scanner import FX, MOTIONS, MOVES

logger = logging.getLogger(__name__)

FACE_LIMIT = 40
SCENE_LIMIT = 16
ACT_FIELDS = ("face", "pose", "motion", "blush", "fx", "move", "scene")
_RE_SCENE_KEY = re.compile(r"^[A-Za-z0-9_-]{1,64}(?:/[A-Za-z0-9_-]{1,64})?$")
_MAX_SCENE_NAME_LEN = 40


async def get_recent_pose(db_path: str | Path, session_id: str) -> str | None:
    """Find the last assistant pose in at most 20 recent session messages."""
    # Each get_db(":memory:") connection is a new database with no stored history.
    if str(db_path) == ":memory:":
        return None
    async with get_db(db_path) as conn:
        messages = await crud.get_recent_messages(conn, session_id, limit=20)
    for message in reversed(messages):
        if message.role != "assistant" or not message.lines:
            continue
        for line in reversed(message.lines):
            act = line.get("act")
            pose = act.get("pose") if isinstance(act, dict) else None
            if isinstance(pose, str) and pose:
                return pose
    return None


def _costume_sprites(portrait: dict[str, Any], outfit: str | None) -> tuple[str | None, dict[str, Any]]:
    sprites = portrait.get("sprites")
    if not isinstance(sprites, dict):
        sprites = {}
    if isinstance(outfit, str) and outfit in sprites:
        return outfit, sprites[outfit]
    default_outfit = portrait.get("default_costume")
    if isinstance(default_outfit, str) and default_outfit in sprites:
        return default_outfit, sprites[default_outfit]
    costumes = portrait.get("costumes")
    if isinstance(costumes, list):
        for costume in costumes:
            costume_id = costume.get("id") if isinstance(costume, dict) else None
            if isinstance(costume_id, str) and costume_id in sprites:
                return costume_id, sprites[costume_id]
    if sprites:
        first = next(iter(sprites))
        return first, sprites[first]
    return (outfit if isinstance(outfit, str) else None), {}


def _normalize_scenes(scenes: Iterable[Any] | None, *, limit: int = SCENE_LIMIT) -> tuple[list[str], dict[str, str]]:
    """Normalizes installed background descriptors into a capped ordered list and name map."""
    if not scenes:
        return [], {}
    scene_ids: list[str] = []
    scene_names: dict[str, str] = {}
    for entry in scenes:
        if len(scene_ids) >= limit:
            break
        raw_key: Any = None
        raw_name: Any = None
        if isinstance(entry, str):
            raw_key = entry
        elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
            raw_key, raw_name = entry[0], entry[1]
        elif isinstance(entry, dict):
            raw_key = entry.get("key") or entry.get("id")
            raw_name = entry.get("name")
        else:
            raw_key = getattr(entry, "key", None) or getattr(entry, "id", None)
            raw_name = getattr(entry, "name", None)
        if not isinstance(raw_key, str):
            continue
        key = raw_key.strip()
        if not key or not _RE_SCENE_KEY.fullmatch(key) or key in scene_names:
            continue
        if isinstance(raw_name, str):
            clean_name = " ".join(raw_name.split()).strip()[:_MAX_SCENE_NAME_LEN]
        else:
            clean_name = ""
        scene_ids.append(key)
        scene_names[key] = clean_name or key
    return scene_ids, scene_names


def attach_scenes_to_menu(
    menu: dict | None,
    scenes: Iterable[Any] | None,
    *,
    limit: int = SCENE_LIMIT,
) -> dict | None:
    """Returns a menu carrying capped scene choices when scenes exist; untouched otherwise."""
    scene_ids, scene_names = _normalize_scenes(scenes, limit=limit)
    if not scene_ids:
        return menu
    if menu is None:
        return {
            "outfit": None,
            "faces": [],
            "face_ids": {},
            "poses": [],
            "blush": False,
            "motions": list(MOTIONS),
            "moves": list(MOVES),
            "fx": list(FX),
            "scenes": scene_ids,
            "scene_names": scene_names,
        }
    return {**menu, "scenes": scene_ids, "scene_names": scene_names}


def build_acting_menu(
    portrait: dict | None,
    outfit: str | None = None,
    *,
    scenes: Iterable[Any] | None = None,
) -> dict | None:
    """Builds the acting menu from a normalized portrait payload (and optional scenes), or None without either."""
    if portrait is None:
        return attach_scenes_to_menu(None, scenes)

    resolved_outfit: str | None
    if portrait.get("version") == 3:
        outfits = portrait.get("outfits") or {}
        default_costume = portrait.get("default_costume") or portrait.get("defaultOutfit")
        if isinstance(outfit, str) and outfit in outfits:
            resolved_outfit = outfit
        elif isinstance(default_costume, str) and default_costume in outfits:
            resolved_outfit = default_costume
        elif outfits:
            resolved_outfit = next(iter(outfits))
        else:
            resolved_outfit = (outfit if isinstance(outfit, str) else None)

        poses_meta = portrait.get("poses") or {}
        looks_meta = portrait.get("looks") or {}
        poses = [pid for pid in poses_meta if f"{pid}/{resolved_outfit}" in looks_meta]

        default_pose = portrait.get("default_pose") or portrait.get("defaultPose")
        if default_pose in poses:
            default_look_pose = default_pose
        elif poses:
            default_look_pose = poses[0]
        else:
            default_look_pose = None

        if default_look_pose is not None:
            default_look = looks_meta.get(f"{default_look_pose}/{resolved_outfit}") or {}
        else:
            default_look = {}

        faces_meta = portrait.get("faces") or {}
        look_faces_dict = default_look.get("faces") or {}
        labels: list[str] = []
        face_ids: dict[str, list[str]] = {}
        for face_id, entry in look_faces_dict.items():
            if entry.get("frameOnly") is True:
                continue
            meta = faces_meta.get(face_id)
            label = meta.get("label") if isinstance(meta, dict) else face_id
            if not isinstance(label, str) or not label:
                label = str(face_id)
            if label not in face_ids:
                if len(labels) >= FACE_LIMIT:
                    continue
                labels.append(label)
                face_ids[label] = []
            face_ids[label].append(face_id)

        look_faces: dict[str, list[str]] = {}
        look_blush: dict[str, bool] = {}
        for pid in poses:
            l_look = looks_meta.get(f"{pid}/{resolved_outfit}") or {}
            look_blush[pid] = any(
                bool(entry.get("blush", l_look.get("blush")))
                for entry in l_look.get("faces", {}).values()
                if isinstance(entry, dict) and entry.get("frameOnly") is not True
            )
            l_labels: list[str] = []
            for fid, entry in l_look.get("faces", {}).items():
                if entry.get("frameOnly") is True:
                    continue
                meta = faces_meta.get(fid)
                lbl = meta.get("label") if isinstance(meta, dict) else fid
                if not isinstance(lbl, str) or not lbl:
                    lbl = str(fid)
                if lbl not in l_labels:
                    l_labels.append(lbl)
            look_faces[pid] = l_labels

        labels = [label for label in labels
                  if all(label in pose_labels for pose_labels in look_faces.values())]

        menu: dict[str, Any] = {
            "outfit": resolved_outfit,
            "faces": labels,
            "face_ids": face_ids,
            "poses": poses,
            "pose_names": {pid: poses_meta[pid]["name"] for pid in poses},
            "blush": any(look_blush.values()),
            "motions": list(MOTIONS),
            "moves": list(MOVES),
            "fx": list(FX),
            "default_pose": default_look_pose,
            "look_faces": look_faces,
            "look_blush": look_blush,
        }
        return attach_scenes_to_menu(menu, scenes)

    resolved_outfit, costume_sprites = _costume_sprites(portrait, outfit)
    if not isinstance(costume_sprites, dict):
        costume_sprites = {}

    faces_meta = portrait.get("faces")
    if not isinstance(faces_meta, dict):
        faces_meta = {}
    blush_targets = {
        meta.get("blush")
        for meta in faces_meta.values()
        if isinstance(meta, dict) and isinstance(meta.get("blush"), str) and meta["blush"]
    }

    labels = []
    face_ids = {}
    for face_id in costume_sprites:
        if face_id in blush_targets:
            continue
        meta = faces_meta.get(face_id)
        label = meta.get("label") if isinstance(meta, dict) else None
        if not isinstance(label, str) or not label:
            continue
        if label not in face_ids:
            if len(labels) >= FACE_LIMIT:
                continue
            labels.append(label)
            face_ids[label] = []
        face_ids[label].append(face_id)

    blush = False
    for label in labels:
        for face_id in face_ids[label]:
            meta = faces_meta.get(face_id)
            target = meta.get("blush") if isinstance(meta, dict) else None
            if isinstance(target, str) and target in costume_sprites:
                blush = True
                break
        if blush:
            break

    menu = {
        "outfit": resolved_outfit,
        "faces": labels,
        "face_ids": face_ids,
        "poses": [],
        "blush": blush,
        "motions": list(MOTIONS),
        "moves": list(MOVES),
        "fx": list(FX),
    }
    return attach_scenes_to_menu(menu, scenes)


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
            if candidate in allowed_scenes:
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

    # 6. Log unsupported act keys
    for field, value in act.items():
        if field not in ACT_FIELDS:
            _log_drop(character, line_index, str(field), value, "unsupported act key")

    return clean


__all__ = ["SCENE_LIMIT", "attach_scenes_to_menu", "build_acting_menu", "get_recent_pose", "sanitize_act"]
