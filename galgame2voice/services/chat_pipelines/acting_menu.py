"""Acting menu for the P2b reply format and per-line act sanitization.

The menu advertises only choices a whole-image or layered portrait pack can actually render,
so the model is never asked for a face, pose or blush overlay that does not exist.
"""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Iterable

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.services.chat_pipelines.acting_sanitizer import ACT_FIELDS, _log_drop, sanitize_act
from galgame2voice.services.chat_pipelines.line_scanner import FX, MOTIONS, MOVES

FACE_LIMIT = 40
SCENE_LIMIT = 64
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


def _face_priority(label: str) -> int:
    """Plain expressions first, then eye and whisper variants, then lighting and tear overlays."""
    if "·" in label:
        return 2 if label.startswith("泪眼") else 3
    return 1 if label.startswith(("闭眼", "半眼")) or label.endswith("轻语") else 0


def pick_face_labels(labels: list[str], limit: int = FACE_LIMIT) -> list[str]:
    """At most ``limit`` labels in their pack order, keeping the most distinct expressions."""
    if len(labels) <= limit:
        return labels
    kept = set(sorted(range(len(labels)), key=lambda i: (_face_priority(labels[i]), i))[:limit])
    return [label for i, label in enumerate(labels) if i in kept]


def _distinct_poses(poses: list[str], looks: dict[str, Any], outfit: str | None, default_pose: Any) -> list[str]:
    """Leaves out poses that draw the same picture as another one in this outfit."""
    def picture(pose: str) -> tuple[Any, Any, Any]:
        look = looks[f"{pose}/{outfit}"]
        return look.get("body"), look.get("faces"), look.get("crop")

    kept = [default_pose] if default_pose in poses else []
    for pose in poses:
        if pose not in kept and all(picture(pose) != picture(other) for other in kept):
            kept.append(pose)
    return [pose for pose in poses if pose in kept]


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


def other_work_scenes(scenes: Iterable[Any], own: Iterable[str]) -> dict[str, str]:
    """Other works' places a character may be shown at. Someone's private room is not borrowed."""
    own_keys = set(own)
    return {
        scene.key: scene.name for scene in scenes
        if scene.key not in own_keys and not scene.name.endswith(("房间", "的家"))
    }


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
        poses = _distinct_poses(poses, looks_meta, resolved_outfit, default_pose)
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

        labels = pick_face_labels([label for label in labels
                                   if all(label in pose_labels for pose_labels in look_faces.values())])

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


__all__ = ["ACT_FIELDS", "SCENE_LIMIT", "_log_drop", "attach_scenes_to_menu", "build_acting_menu", "other_work_scenes", "get_recent_pose", "pick_face_labels", "sanitize_act"]
