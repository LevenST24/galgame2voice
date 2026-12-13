"""Read numbered or legacy portraits without rewriting installed character packs."""

from __future__ import annotations

import json
import logging
import math
import os
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, BinaryIO, TypeGuard

from pydantic import ValidationError

from galgame2voice.schemas.character_manifest import read_manifest_text
from galgame2voice.services.character_package import _match_path_ignoring_case
from galgame2voice.schemas.portrait_manifest import (
    CANVAS_ID_RE,
    LAYER_FILE_NAME_RE,
    VALID_EMOTIONS,
    CropRectSpec,
    FaceRectSpec,
    HeadAnchorSpec,
    PortraitManifestV3,
    format_v3_validation_error,
)

logger = logging.getLogger(__name__)


def find_portrait_file(base: Path, relative: str) -> Path | None:
    """base/relative, or the one file whose names differ from it only in letter case.

    Packs made on Windows or macOS may say uniform/01.png for Uniform/01.PNG; reference audio
    and weights already allow that, so a Linux or Docker install shows their portraits too.
    """
    path = base / relative
    if path.is_file():
        return path
    match, _ambiguous = _match_path_ignoring_case(base, relative)
    return match if match is not None and match.is_file() else None

EMOTION_FACES = {
    "gentle": ("gentle", "normal"), "happy": ("happy", "smile", "wink"),
    "shy": ("shy", "blush"), "tsundere": ("tsundere", "pout"),
    "cool": ("cool", "normal"), "sad": ("sad",), "angry": ("angry", "pout"),
    "surprised": ("surprised",), "thinking": ("thinking",),
}

_IMAGE_EXTENSIONS = frozenset({".png", ".webp", ".jpg", ".jpeg"})
_JPEG_SOF_MARKERS = frozenset({
    0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
})


def _is_finite_number(v: Any) -> TypeGuard[int | float]:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _resolve_root(root: Path, resolved_root: Path | None) -> Path | None:
    if resolved_root is not None:
        return resolved_root
    try:
        return root.resolve()
    except (OSError, ValueError):
        return None


def _read_png_size(head: bytes) -> tuple[int, int] | None:
    if len(head) < 24:
        return None
    w = int.from_bytes(head[16:20], "big")
    h = int.from_bytes(head[20:24], "big")
    return (w, h) if w > 0 and h > 0 else None


def _read_webp_size(fh: BinaryIO, chunk: bytes) -> tuple[int, int] | None:
    if chunk == b"VP8 ":
        fh.seek(26)
        buf = fh.read(4)
        if len(buf) == 4:
            w = int.from_bytes(buf[0:2], "little") & 0x3FFF
            h = int.from_bytes(buf[2:4], "little") & 0x3FFF
            return (w, h) if w > 0 and h > 0 else None
    elif chunk == b"VP8L":
        fh.seek(21)
        buf = fh.read(4)
        if len(buf) == 4:
            w = 1 + (((buf[1] & 0x3F) << 8) | buf[0])
            h = 1 + (((buf[3] & 0x0F) << 10) | (buf[2] << 2) | ((buf[1] & 0xC0) >> 6))
            return (w, h) if w > 0 and h > 0 else None
    elif chunk == b"VP8X":
        fh.seek(24)
        buf = fh.read(6)
        if len(buf) == 6:
            w = 1 + int.from_bytes(buf[0:3], "little")
            h = 1 + int.from_bytes(buf[3:6], "little")
            return (w, h) if w > 0 and h > 0 else None
    return None


def _read_jpeg_size(fh: BinaryIO) -> tuple[int, int] | None:
    fh.seek(2)
    while True:
        marker_bytes = fh.read(2)
        if len(marker_bytes) < 2 or marker_bytes[0] != 0xFF:
            return None
        marker = marker_bytes[1]
        if marker in _JPEG_SOF_MARKERS:
            fh.read(3)
            h = int.from_bytes(fh.read(2), "big")
            w = int.from_bytes(fh.read(2), "big")
            return (w, h) if w > 0 and h > 0 else None
        if marker in (0xD9, 0xDA):
            return None
        length_bytes = fh.read(2)
        if len(length_bytes) < 2:
            return None
        length = int.from_bytes(length_bytes, "big")
        if length < 2:
            return None
        fh.seek(length - 2, 1)


def _read_image_size(path: Path) -> tuple[int, int] | None:
    """Reads width and height from PNG, WebP, or JPEG image headers without external dependencies."""
    if not path.is_file():
        return None
    try:
        with path.open("rb") as fh:
            head = fh.read(32)
            if len(head) < 16:
                return None
            if head.startswith(b"\x89PNG\r\n\x1a\n"):
                return _read_png_size(head)
            if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
                return _read_webp_size(fh, head[12:16])
            if head.startswith(b"\xff\xd8"):
                return _read_jpeg_size(fh)
    except Exception as exc:
        logger.debug("Failed reading image dimensions from %s: %s", path, exc)
    return None


def _get_costume_sprite_size(root: Path, costume_id: str, available: dict[str, Any]) -> tuple[int, int] | None:
    for sp in available.values():
        if isinstance(sp, dict):
            w, h = sp.get("width"), sp.get("height")
            if _is_finite_number(w) and _is_finite_number(h) and w > 0 and h > 0:
                return int(w), int(h)
    for sp in available.values():
        if isinstance(sp, dict) and "file" in sp:
            path = find_portrait_file(root, f"{costume_id}/{sp['file']}")
            size = _read_image_size(path) if path is not None else None
            if size is not None:
                return size
    return None


def _validate_face_rect(rect: Any, sprite_size: tuple[int, int] | None) -> dict[str, Any] | None:
    try:
        parsed = FaceRectSpec.model_validate(rect)
    except ValidationError:
        return None
    if sprite_size is not None:
        sw, sh = sprite_size
        if parsed.x + parsed.width > sw or parsed.y + parsed.height > sh:
            return None
    return parsed.model_dump()


def _validate_head_anchor(anchor: Any) -> dict[str, Any] | None:
    try:
        return HeadAnchorSpec.model_validate(anchor).model_dump()
    except ValidationError:
        return None


def _validate_crop(crop: Any) -> dict[str, Any] | None:
    try:
        return CropRectSpec.model_validate(crop).model_dump()
    except ValidationError:
        return None


def _read_object(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(read_manifest_text(path))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        logger.warning("Cannot read portrait index: %s", path)
        return None


def _resolve_valid_sprite_filename(
    root: Path,
    resolved_root: Path,
    costume: str,
    raw_file: Any,
) -> str | None:
    if not isinstance(raw_file, str):
        return None
    # Legacy indexes used /static/characters/... URLs; files live in the pack.
    filename = raw_file.replace("\\", "/").rsplit("/", 1)[-1]
    if Path(filename).suffix.lower() not in _IMAGE_EXTENSIONS:
        return None
    path = find_portrait_file(root, f"{costume}/{filename}")
    if path is None:
        return None
    try:
        if path.resolve().is_relative_to(resolved_root):
            return filename
    except (OSError, ValueError):
        return None
    return None


def _available_sprites(
    root: Path,
    costume: str,
    entries: Any,
    *,
    resolved_root: Path | None = None,
) -> dict[str, Any]:
    if not costume or any(char in costume for char in ("/", "\\")) or costume in (".", ".."):
        return {}
    if not isinstance(entries, dict):
        return {}
    resolved = _resolve_root(root, resolved_root)
    if resolved is None:
        return {}
    available: dict[str, Any] = {}
    for face_id, sprite in entries.items():
        if not isinstance(sprite, dict):
            continue
        filename = _resolve_valid_sprite_filename(root, resolved, costume, sprite.get("file"))
        if filename is not None:
            available[str(face_id)] = {**sprite, "file": filename}
    return available


def _extract_raw_costumes(data: dict[str, Any], *, legacy: bool) -> list[dict[str, Any]] | None:
    raw_costumes = data.get("costumes")
    if legacy:
        if not isinstance(raw_costumes, list) or not isinstance(data.get("sprites"), dict):
            return None
        costumes = [c for c in raw_costumes if isinstance(c, dict) and isinstance(c.get("id"), str)]
    else:
        if not isinstance(raw_costumes, dict):
            return None
        costumes = [{**c, "id": cid} for cid, c in raw_costumes.items() if isinstance(cid, str) and isinstance(c, dict)]
    return costumes or None


def _attach_v2_costume_geometry(
    root: Path,
    cid: str,
    costume: dict[str, Any],
    data: dict[str, Any],
    available: dict[str, Any],
    costume_meta: dict[str, Any],
) -> None:
    sprite_size = _get_costume_sprite_size(root, cid, available)
    validators: tuple[tuple[str, Any], ...] = (
        ("faceRect", lambda raw: _validate_face_rect(raw, sprite_size)),
        ("headAnchor", _validate_head_anchor),
        ("crop", _validate_crop),
    )
    for key, validator in validators:
        raw_value = costume.get(key) if key in costume else data.get(key)
        if raw_value is None:
            continue
        validated = validator(raw_value)
        if validated is not None:
            costume_meta[key] = validated
        else:
            logger.debug("Dropping invalid %s for costume %s: %r", key, cid, raw_value)


def _build_legacy_faces_and_pools(
    sprites: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    faces: dict[str, Any] = {}
    for entries in sprites.values():
        for face_id, sprite in entries.items():
            faces.setdefault(face_id, {
                "label": sprite.get("description") or face_id,
                "primary": face_id,
                "parts": [],
                "blush": None,
            })
    base = next((face_id for face_id in ("gentle", "normal") if face_id in faces), next(iter(faces)))
    pools: dict[str, Any] = {}
    for emotion, names in EMOTION_FACES.items():
        candidates = [name for name in names if name in faces] or [base]
        pools[emotion] = [{"id": name, "strength": len(candidates) - index} for index, name in enumerate(candidates)]
    return faces, pools


def _filter_v2_faces_and_pools(
    data: dict[str, Any],
    sprites: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    raw_faces = data.get("faces")
    raw_pools = data.get("expression_sets")
    if not isinstance(raw_faces, dict) or not isinstance(raw_pools, dict):
        return None
    available_ids = {face_id for entries in sprites.values() for face_id in entries}
    faces = {
        face_id: meta
        for face_id, meta in raw_faces.items()
        if face_id in available_ids and isinstance(meta, dict)
    }
    pools = {
        emotion: [
            entry for entry in entries
            if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"] in faces
        ]
        for emotion, entries in raw_pools.items()
        if isinstance(entries, list)
    }
    return (faces, pools) if faces and any(pools.values()) else None


def _collect_costume_entries(
    root: Path,
    resolved: Path,
    costumes: list[dict[str, Any]],
    data: dict[str, Any],
    *,
    legacy: bool,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    sprites: dict[str, dict[str, Any]] = {}
    metadata: list[dict[str, Any]] = []
    for costume in costumes:
        cid = costume["id"]
        entries = data["sprites"].get(cid) if legacy else costume.get("sprites")
        available = _available_sprites(root, cid, entries, resolved_root=resolved)
        if not available:
            continue
        sprites[cid] = available
        costume_meta: dict[str, Any] = {
            "id": cid,
            "name": costume.get("name") or cid,
            "icon": costume.get("icon") or "🎎",
        }
        if not legacy:
            _attach_v2_costume_geometry(root, cid, costume, data, available, costume_meta)
        metadata.append(costume_meta)
    return sprites, metadata


def _normalize(
    root: Path,
    data: dict[str, Any],
    *,
    legacy: bool,
    resolved_root: Path | None = None,
) -> dict[str, Any] | None:
    costumes = _extract_raw_costumes(data, legacy=legacy)
    resolved = _resolve_root(root, resolved_root) if costumes is not None else None
    if costumes is None or resolved is None:
        return None

    sprites, metadata = _collect_costume_entries(root, resolved, costumes, data, legacy=legacy)
    if not sprites:
        return None

    faces_and_pools = (
        _build_legacy_faces_and_pools(sprites) if legacy else _filter_v2_faces_and_pools(data, sprites)
    )
    if faces_and_pools is None:
        return None
    faces, pools = faces_and_pools

    default = data.get("default_costume")
    return {
        "enabled": True,
        "pose": data.get("pose", ""),
        "default_costume": default if isinstance(default, str) and default in sprites else metadata[0]["id"],
        "costumes": metadata,
        "sprites": sprites,
        "faces": faces,
        "expression_sets": pools,
    }


def _validate_v3_layer_paths_on_disk(
    root: Path,
    manifest: PortraitManifestV3,
    *,
    resolved_root: Path | None = None,
) -> str | None:
    resolved = _resolve_root(root, resolved_root)
    if resolved is None:
        return "portrait root path resolution failed"
    canvas_roots = {cid: resolved / "layers" / cid for cid in manifest.canvases}
    for lid, layer in manifest.layers.items():
        try:
            resolved_file = (root / layer.file).resolve()
            if not resolved_file.is_relative_to(canvas_roots[layer.canvas]):
                return f"layer '{lid}' file '{layer.file}' escapes layer canvas folder"
        except (ValueError, OSError):
            return f"layer '{lid}' file '{layer.file}' path resolution failed"
    return None


def _validate_v3(
    root: Path,
    data: dict[str, Any],
    *,
    resolved_root: Path | None = None,
) -> tuple[bool, str]:
    if not isinstance(data, dict):
        return False, "layers.json must be a JSON object"
    try:
        manifest = PortraitManifestV3.model_validate(data)
    except ValidationError as exc:
        return False, format_v3_validation_error(exc)

    path_error = _validate_v3_layer_paths_on_disk(root, manifest, resolved_root=resolved_root)
    if path_error is not None:
        return False, path_error

    for look_key, fid in manifest.find_unused_frame_only_faces():
        logger.warning("look '%s' frameOnly face '%s' is not referenced by another face", look_key, fid)
    return True, ""


_warned_missing_layers: set[Path] = set()


def _prune_partners(entry: dict[str, Any], faces: dict[str, Any]) -> dict[str, Any]:
    """Drops blink, mouth and combined frames that point at a dropped face; the base face stays."""
    entry = dict(entry)
    for field, required in (("blink", ("closed",)), ("mouth", ("closed", "open"))):
        frames = entry.get(field)
        if isinstance(frames, dict):
            if any(frames.get(phase) not in faces for phase in required):
                del entry[field]
            elif "half" in frames and frames["half"] not in faces:
                entry[field] = {k: v for k, v in frames.items() if k != "half"}
    combined = entry.get("combinedFrames")
    if isinstance(combined, dict):
        kept = {k: v for k, v in combined.items() if v in faces}
        if kept:
            entry["combinedFrames"] = kept
        else:
            del entry["combinedFrames"]
    return entry


def _find_missing_layers(root: Path, layers: dict[str, Any]) -> set[str]:
    missing: set[str] = set()
    for lid, layer in layers.items():
        path = root / layer["file"]
        if find_portrait_file(root, layer["file"]) is None:
            missing.add(lid)
            if path not in _warned_missing_layers:
                _warned_missing_layers.add(path)
                logger.warning("Portrait layer file missing in %s: %s", root, layer["file"])
    return missing


def _keep_present(layer_ids: list[str], missing: set[str]) -> list[str]:
    return [lid for lid in layer_ids if lid not in missing]


def _filter_look_for_missing_layers(look: dict[str, Any], missing: set[str]) -> dict[str, Any] | None:
    if missing.intersection(look["body"]):
        return None
    faces = {fid: entry for fid, entry in look["faces"].items() if not missing.intersection(entry["layers"])}
    faces = {fid: _prune_partners(entry, faces) for fid, entry in faces.items()}
    for entry in faces.values():
        if isinstance(entry.get("blush"), list):
            entry["blush"] = _keep_present(entry["blush"], missing)
    selectable = [fid for fid, entry in faces.items() if entry.get("frameOnly") is not True]
    if not selectable:
        return None

    new_look: dict[str, Any] = {
        **look,
        "faces": faces,
        "defaultFace": look["defaultFace"] if look["defaultFace"] in selectable else selectable[0],
    }
    if isinstance(look.get("blush"), list):
        new_look["blush"] = _keep_present(look["blush"], missing)
    if isinstance(look.get("fx"), dict):
        new_look["fx"] = {name: _keep_present(ids, missing) for name, ids in look["fx"].items()}
    return new_look


def _drop_missing_layers(root: Path, data: dict[str, Any]) -> dict[str, Any] | None:
    """Drops looks, faces and frames whose layer file is missing, as whole-image packs drop missing sprites."""
    missing = _find_missing_layers(root, data["layers"])
    if not missing:
        return data

    looks: dict[str, Any] = {}
    for look_key, look in data["looks"].items():
        filtered = _filter_look_for_missing_layers(look, missing)
        if filtered is not None:
            looks[look_key] = filtered
    if not looks:
        logger.warning("No drawable layered portrait look left in %s", root)
        return None

    outfits = {oid: o for oid, o in data["outfits"].items() if any(lk["outfit"] == oid for lk in looks.values())}
    poses = {pid: p for pid, p in data["poses"].items() if any(lk["pose"] == pid for lk in looks.values())}
    default_outfit = data["defaultOutfit"] if data["defaultOutfit"] in outfits else next(iter(outfits))
    default_pose = data["defaultPose"]
    if f"{default_pose}/{default_outfit}" not in looks:
        default_pose = next(lk["pose"] for lk in looks.values() if lk["outfit"] == default_outfit)
    return {
        **data,
        "defaultOutfit": default_outfit,
        "defaultPose": default_pose,
        "outfits": outfits,
        "poses": poses,
        "looks": looks,
    }


def _build_v3_costume_metadata(data: dict[str, Any], default_pose: str) -> list[dict[str, Any]]:
    metadata: list[dict[str, Any]] = []
    for oid, outfit in data["outfits"].items():
        look_key = f"{default_pose}/{oid}"
        if look_key not in data["looks"]:
            look_key = next((k for k, lk in data["looks"].items() if lk.get("outfit") == oid), "")
        default_look = data["looks"].get(look_key) if look_key else None

        costume_meta: dict[str, Any] = {
            "id": oid,
            "name": outfit.get("name") or oid,
            "icon": outfit.get("icon") or "🎒",
        }
        if default_look:
            costume_meta["crop"] = default_look["crop"]
            costume_meta["faceRect"] = default_look["faceRect"]
            costume_meta["headAnchor"] = default_look["headAnchor"]
            if "stage" in default_look:
                costume_meta["stage"] = default_look["stage"]
        metadata.append(costume_meta)
    return metadata


def _build_v3_faces(data: dict[str, Any]) -> dict[str, Any]:
    selectable_ids = {
        fid for look in data["looks"].values() for fid, entry in look["faces"].items()
        if entry.get("frameOnly") is not True
    }
    faces: dict[str, Any] = {}
    for fid, face in data["faces"].items():
        if fid not in selectable_ids:
            continue
        emotion = face.get("emotion", "gentle")
        weights = face.get("weights")
        if not isinstance(weights, dict):
            weights = {emotion: 3}
        faces[fid] = {
            "label": face.get("label", fid),
            "primary": emotion,
            "emotion": emotion,
            "weights": weights,
            "jp": face.get("jp", ""),
            "parts": [],
            "blush": None,
        }
    return faces


def _build_v3_expression_sets(faces: dict[str, Any], default_face_id: str) -> dict[str, list[dict[str, Any]]]:
    pools: dict[str, list[dict[str, Any]]] = {}
    for emotion, aliases in EMOTION_FACES.items():
        candidates: list[tuple[str, Any]] = []
        for fid, f_meta in faces.items():
            f_weights = f_meta.get("weights", {})
            if emotion in f_weights:
                candidates.append((fid, f_weights[emotion]))
            elif f_meta.get("primary") == emotion or f_meta.get("primary") in aliases:
                candidates.append((fid, 3 if f_meta.get("primary") == emotion else 1))
        candidates.sort(key=lambda item: item[1], reverse=True)
        if not candidates and emotion == "gentle":
            candidates = [(default_face_id, 1)]
        pools[emotion] = [{"id": cid, "strength": strength} for cid, strength in candidates]
    return pools


def _normalize_v3(root: Path, data: dict[str, Any]) -> dict[str, Any] | None:
    filtered = _drop_missing_layers(root, data)
    if filtered is None:
        return None
    default_outfit = filtered["defaultOutfit"]
    default_pose = filtered["defaultPose"]
    metadata = _build_v3_costume_metadata(filtered, default_pose)
    faces = _build_v3_faces(filtered)
    default_look = filtered["looks"].get(f"{default_pose}/{default_outfit}")
    default_face_id = default_look.get("defaultFace") if default_look else next(iter(faces))
    pools = _build_v3_expression_sets(faces, default_face_id)

    return {
        "version": 3,
        "enabled": True,
        "default_costume": default_outfit,
        "defaultOutfit": default_outfit,
        "default_pose": default_pose,
        "defaultPose": default_pose,
        "costumes": metadata,
        "outfits": filtered["outfits"],
        "canvases": filtered["canvases"],
        "poses": filtered["poses"],
        "faces": faces,
        "expression_sets": pools,
        "looks": filtered["looks"],
        "layers": filtered["layers"],
        "sprites": {},
    }


_PORTRAIT_MANIFEST_CACHE_MAX = 128
_PORTRAIT_MANIFEST_CACHE_LOCK = threading.Lock()
_PORTRAIT_MANIFEST_CACHE: OrderedDict[str, tuple[tuple[Any, ...], dict[str, Any] | None]] = OrderedDict()
_MANIFEST_FILENAMES = frozenset({"layers.json", "expressions.json", "manifest.json"})


def clear_portrait_manifest_cache() -> None:
    """Clears cached portrait manifests."""
    with _PORTRAIT_MANIFEST_CACHE_LOCK:
        _PORTRAIT_MANIFEST_CACHE.clear()


def _clone_json_value(value: Any) -> Any:
    """Deep-copies JSON-compatible nested dicts/lists so callers cannot mutate cached manifests."""
    if isinstance(value, dict):
        return {k: _clone_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clone_json_value(v) for v in value]
    return value


def _dir_entry_signature(path: str | os.PathLike[str]) -> tuple[int, tuple[tuple[str, int, int], ...]]:
    # An image overwritten in place under the same name leaves the directory's
    # mtime alone, so each file's own mtime and size are part of the signature.
    dir_stat = os.stat(path)
    files: list[tuple[str, int, int]] = []
    with os.scandir(path) as entries:
        for entry in entries:
            if entry.is_file():
                st = entry.stat()
                files.append((entry.name, st.st_mtime_ns, st.st_size))
    files.sort()
    return (dir_stat.st_mtime_ns, tuple(files))


def _scan_layers_dir(layers_entry: os.DirEntry[str]) -> list[tuple[str, int, tuple[Any, ...]]]:
    layers_stat = layers_entry.stat()
    entries: list[tuple[str, int, tuple[Any, ...]]] = []
    with os.scandir(layers_entry.path) as canvases:
        for canvas in canvases:
            if canvas.is_dir():
                dir_mtime, names = _dir_entry_signature(canvas.path)
                entries.append((f"layers/{canvas.name}", dir_mtime, names))
    if not entries:
        entries.append(("layers", layers_stat.st_mtime_ns, ()))
    return entries


def _portrait_manifest_signature(resolved_root: Path) -> tuple[Any, ...] | None:
    """Returns a stat/listing signature for manifest JSONs and immediate layer/costume directories."""
    try:
        json_files: list[tuple[str, int, int]] = []
        image_dirs: list[tuple[str, int, tuple[Any, ...]]] = []
        with os.scandir(resolved_root) as entries:
            for entry in entries:
                if entry.name.lower() in _MANIFEST_FILENAMES and entry.is_file():
                    st = entry.stat()
                    json_files.append((entry.name, st.st_mtime_ns, st.st_size))
                elif entry.is_dir():
                    if entry.name == "layers":
                        image_dirs.extend(_scan_layers_dir(entry))
                    else:
                        dir_mtime, names = _dir_entry_signature(entry.path)
                        image_dirs.append((entry.name, dir_mtime, names))
    except OSError:
        return None
    json_files.sort()
    image_dirs.sort()
    return (tuple(json_files), tuple(image_dirs))


def _load_portrait_manifest_uncached(
    root: Path,
    *,
    resolved_root: Path | None = None,
) -> dict[str, Any] | None:
    raw_v3 = _read_object(root / "layers.json")
    if raw_v3 is not None:
        resolved = _resolve_root(root, resolved_root)
        if resolved is None:
            logger.warning("Invalid layers.json in %s: portrait root path resolution failed", root)
            return None
        resolved_root = resolved
        valid, reason = _validate_v3(root, raw_v3, resolved_root=resolved_root)
        if valid:
            payload = _normalize_v3(root, raw_v3)
            if payload is not None:
                legacy = _load_whole_image_manifest(root, resolved_root=resolved_root)
                if legacy is not None:
                    payload["legacy"] = legacy
                return payload
        else:
            logger.warning("Invalid layers.json in %s: %s", root, reason)

    return _load_whole_image_manifest(root, resolved_root=resolved_root)


def load_portrait_manifest(root: Path) -> dict[str, Any] | None:
    """Prefer layered portrait packs (v3), then numbered differentials (v2), then legacy packs (v1)."""
    resolved_root = _resolve_root(root, None)
    if resolved_root is None:
        if (root / "layers.json").is_file():
            logger.warning("Invalid layers.json in %s: portrait root path resolution failed", root)
        return None

    signature = _portrait_manifest_signature(resolved_root)
    if signature is None:
        return _load_portrait_manifest_uncached(root, resolved_root=resolved_root)

    root_key = os.fspath(resolved_root)
    with _PORTRAIT_MANIFEST_CACHE_LOCK:
        cached = _PORTRAIT_MANIFEST_CACHE.get(root_key)
        if cached is not None and cached[0] == signature:
            _PORTRAIT_MANIFEST_CACHE.move_to_end(root_key)
            return _clone_json_value(cached[1]) if cached[1] is not None else None

    payload = _load_portrait_manifest_uncached(root, resolved_root=resolved_root)
    with _PORTRAIT_MANIFEST_CACHE_LOCK:
        _PORTRAIT_MANIFEST_CACHE[root_key] = (signature, payload)
        _PORTRAIT_MANIFEST_CACHE.move_to_end(root_key)
        while len(_PORTRAIT_MANIFEST_CACHE) > _PORTRAIT_MANIFEST_CACHE_MAX:
            _PORTRAIT_MANIFEST_CACHE.popitem(last=False)
    return _clone_json_value(payload) if payload is not None else None


def _load_whole_image_manifest(
    root: Path,
    *,
    resolved_root: Path | None = None,
) -> dict[str, Any] | None:
    """Load the whole-image payload for fallback and the legacy chat UI."""
    for filename, legacy in (("expressions.json", False), ("manifest.json", True)):
        raw = _read_object(root / filename)
        if raw is not None:
            resolved = _resolve_root(root, resolved_root)
            if resolved is None:
                return None
            resolved_root = resolved
            payload = _normalize(root, raw, legacy=legacy, resolved_root=resolved_root)
            if payload is not None:
                return payload
    return None


__all__ = [
    "CANVAS_ID_RE",
    "EMOTION_FACES",
    "LAYER_FILE_NAME_RE",
    "VALID_EMOTIONS",
    "clear_portrait_manifest_cache",
    "load_portrait_manifest",
]
