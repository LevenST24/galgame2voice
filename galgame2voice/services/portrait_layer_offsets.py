"""Validation, loading, application, and atomic persistence for portrait/layer_offsets.json."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from collections.abc import Collection
from pathlib import Path
from typing import Any

from galgame2voice.schemas.character_manifest import read_manifest_text
from galgame2voice.services.character_package import _match_path_ignoring_case

logger = logging.getLogger("galgame2voice.services.portrait_manifest")

LAYER_OFFSETS_FILENAME = "layer_offsets.json"
LAYER_OFFSETS_VERSION = 1
LAYER_OFFSET_MIN = -200
LAYER_OFFSET_MAX = 200
MAX_LAYER_OFFSETS_BYTES = 512 * 1024  # 512 KiB, matching behavior.json limit

_LAYER_OFFSETS_IO_LOCK = threading.Lock()


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_layer_offsets_payload(
    raw: Any,
    valid_layer_ids: Collection[str],
) -> dict[str, dict[str, int]]:
    """Validates a layer_offsets payload and returns normalized non-zero offsets.

    Raises ``ValueError`` with a Chinese message on any invalid key, type, range, or size.
    Zero offsets ``(0, 0)`` are valid and omitted from the normalized result.
    """
    if not isinstance(raw, dict):
        raise ValueError("图层偏移配置必须是 JSON 对象")

    unknown_top = set(raw.keys()) - {"version", "offsets"}
    if unknown_top:
        raise ValueError(f"图层偏移配置包含不支持的字段：{', '.join(sorted(unknown_top))}")

    if "version" in raw:
        version = raw["version"]
        if not _is_strict_int(version) or version != LAYER_OFFSETS_VERSION:
            raise ValueError(f"图层偏移配置版本号必须为 {LAYER_OFFSETS_VERSION}")

    if "offsets" not in raw or not isinstance(raw["offsets"], dict):
        raise ValueError("offsets 字段必须是 JSON 对象")

    valid_ids = set(valid_layer_ids)
    normalized: dict[str, dict[str, int]] = {}
    for layer_id, entry in raw["offsets"].items():
        if not isinstance(layer_id, str) or layer_id not in valid_ids:
            raise ValueError(f"未知的图层 ID：{layer_id}")
        if not isinstance(entry, dict) or set(entry.keys()) != {"dx", "dy"}:
            raise ValueError(f"图层 {layer_id} 的偏移必须只包含整数 dx 和 dy")
        dx = entry["dx"]
        dy = entry["dy"]
        if not _is_strict_int(dx) or not _is_strict_int(dy):
            raise ValueError(f"图层 {layer_id} 的偏移 dx 和 dy 必须是整数")
        if not (LAYER_OFFSET_MIN <= dx <= LAYER_OFFSET_MAX) or not (LAYER_OFFSET_MIN <= dy <= LAYER_OFFSET_MAX):
            raise ValueError(
                f"图层 {layer_id} 的偏移超出允许范围（{LAYER_OFFSET_MIN} 到 {LAYER_OFFSET_MAX}）"
            )
        if dx != 0 or dy != 0:
            normalized[layer_id] = {"dx": dx, "dy": dy}

    serialized = serialize_layer_offsets(normalized)
    if len(serialized) > MAX_LAYER_OFFSETS_BYTES:
        raise ValueError("图层偏移配置文件超过 512 KiB 上限")

    return normalized


def serialize_layer_offsets(offsets: dict[str, dict[str, int]]) -> bytes:
    """Serializes normalized offsets into canonical UTF-8 JSON bytes."""
    payload = {"version": LAYER_OFFSETS_VERSION, "offsets": offsets}
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def validate_portrait_root(
    portrait_root: Path,
    *,
    package_root: Path | None = None,
    require_exists: bool = True,
) -> Path | None:
    """Validates ``portrait_root`` (and ancestor components under ``package_root``) against symlinks/escapes.

    Returns the resolved portrait directory path, or ``None`` when absent and ``require_exists`` is False.
    Raises ``ValueError`` with a Chinese message on any symlink, junction, invalid dir, or boundary escape.
    """
    portrait_path = Path(portrait_root)
    resolved_pack: Path | None = None
    if package_root is not None:
        pack_path = Path(package_root)
        if _is_link(pack_path):
            raise ValueError("角色包目录不能是符号链接")
        if not pack_path.exists() or not pack_path.is_dir():
            raise ValueError("角色包目录不存在或无效")
        try:
            resolved_pack = pack_path.resolve()
        except OSError as exc:
            raise ValueError(f"无法访问角色包目录：{exc}") from exc

        try:
            rel = portrait_path.relative_to(pack_path)
            walk_base = pack_path
        except ValueError:
            try:
                rel = portrait_path.relative_to(resolved_pack)
                walk_base = resolved_pack
            except ValueError as exc:
                raise ValueError("立绘目录路径超出角色包边界") from exc

        if ".." in rel.parts:
            raise ValueError("立绘目录路径超出角色包边界")

        cur = walk_base
        for part in rel.parts:
            cur = cur / part
            if _is_link(cur):
                if cur == portrait_path:
                    raise ValueError("立绘目录不能是符号链接")
                raise ValueError("立绘目录路径中不能包含符号链接")

    if _is_link(portrait_path):
        raise ValueError("立绘目录不能是符号链接")
    if not portrait_path.exists():
        if require_exists:
            raise ValueError("立绘目录不存在或无效")
        return None
    if not portrait_path.is_dir():
        raise ValueError("立绘目录不存在或无效")
    try:
        resolved_portrait = portrait_path.resolve()
    except OSError as exc:
        raise ValueError(f"无法访问立绘目录：{exc}") from exc
    if resolved_pack is not None and not resolved_portrait.is_relative_to(resolved_pack):
        raise ValueError("立绘目录路径超出角色包边界")
    return resolved_portrait


def _validate_target_file(portrait_root: Path, entry: Path) -> None:
    if _is_link(entry):
        raise ValueError("layer_offsets.json 不能是符号链接")
    if entry.exists() and not entry.is_file():
        raise ValueError("layer_offsets.json 不是有效的普通文件")
    try:
        resolved = entry.resolve()
    except OSError as exc:
        raise ValueError(f"无法解析 layer_offsets.json 路径：{exc}") from exc
    if not resolved.is_relative_to(portrait_root):
        raise ValueError("layer_offsets.json 路径超出立绘目录边界")


def load_layer_offsets(
    portrait_root: Path,
    valid_layer_ids: Collection[str],
    *,
    resolved_root: Path | None = None,
    package_root: Path | None = None,
) -> dict[str, dict[str, int]]:
    """Loads and validates optional ``portrait/layer_offsets.json``.

    Returns an empty dict if the file is absent or invalid. Invalid files log a WARNING
    without breaking portrait rendering.
    """
    try:
        resolved_dir = validate_portrait_root(
            portrait_root,
            package_root=package_root,
            require_exists=True,
        )
    except (OSError, ValueError) as exc:
        logger.warning("Ignoring layer_offsets.json in %s: %s", portrait_root, exc)
        return {}
    if resolved_dir is None:
        return {}
    if resolved_root is not None and resolved_dir != resolved_root:
        logger.warning("Ignoring layer_offsets.json in %s: resolved root mismatch", portrait_root)
        return {}

    matched, ambiguous = _match_path_ignoring_case(resolved_dir, LAYER_OFFSETS_FILENAME)
    if ambiguous:
        logger.warning("Ignoring layer_offsets.json in %s: multiple case-variant files exist", resolved_dir)
        return {}
    if matched is None:
        return {}

    try:
        _validate_target_file(resolved_dir, matched)
        resolved_file = matched.resolve()
        stat = resolved_file.stat()
    except (OSError, ValueError) as exc:
        logger.warning("Ignoring invalid layer_offsets.json in %s: %s", resolved_dir, exc)
        return {}

    if stat.st_size > MAX_LAYER_OFFSETS_BYTES:
        logger.warning(
            "Ignoring layer_offsets.json at %s: size %d exceeds %d bytes",
            resolved_file,
            stat.st_size,
            MAX_LAYER_OFFSETS_BYTES,
        )
        return {}

    try:
        raw = json.loads(read_manifest_text(resolved_file))
        if not isinstance(raw, dict) or "version" not in raw:
            raise ValueError("layer_offsets.json 缺少有效的 version 字段")
        return validate_layer_offsets_payload(raw, valid_layer_ids)
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("Ignoring invalid layer_offsets.json at %s: %s", resolved_file, exc)
        return {}


def apply_layer_offsets_to_layers(
    layers: dict[str, Any],
    offsets: dict[str, dict[str, int]],
) -> dict[str, Any]:
    """Returns a copy of ``layers`` with ``offsets`` added to matching ``rect.x`` / ``rect.y``."""
    if not offsets:
        return {
            lid: ({**layer, "rect": dict(layer["rect"])} if isinstance(layer, dict) and isinstance(layer.get("rect"), dict) else layer)
            for lid, layer in layers.items()
        }
    result: dict[str, Any] = {}
    for lid, layer in layers.items():
        if not isinstance(layer, dict) or not isinstance(layer.get("rect"), dict):
            result[lid] = layer
            continue
        rect = dict(layer["rect"])
        delta = offsets.get(lid)
        if delta is not None:
            rect["x"] = rect["x"] + delta["dx"]
            rect["y"] = rect["y"] + delta["dy"]
        result[lid] = {**layer, "rect": rect}
    return result


def save_layer_offsets(
    portrait_root: Path,
    offsets: dict[str, dict[str, int]],
    *,
    package_root: Path | None = None,
) -> tuple[Path | None, dict[str, dict[str, int]]]:
    """Atomically writes ``portrait/layer_offsets.json`` or removes it when ``offsets`` is empty."""
    resolved_root = validate_portrait_root(portrait_root, package_root=package_root, require_exists=True)
    assert resolved_root is not None

    raw_bytes = serialize_layer_offsets(offsets) if offsets else b""
    if len(raw_bytes) > MAX_LAYER_OFFSETS_BYTES:
        raise ValueError("图层偏移配置文件超过 512 KiB 上限")

    with _LAYER_OFFSETS_IO_LOCK:
        resolved_root = validate_portrait_root(portrait_root, package_root=package_root, require_exists=True)
        assert resolved_root is not None
        existing, ambiguous = _match_path_ignoring_case(resolved_root, LAYER_OFFSETS_FILENAME)
        if ambiguous:
            raise ValueError("目录中存在多个仅大小写不同的 layer_offsets.json 文件，请只保留一个")
        if existing is not None:
            _validate_target_file(resolved_root, existing)

        target = resolved_root / LAYER_OFFSETS_FILENAME
        _validate_target_file(resolved_root, target)

        if not offsets:
            if existing is not None:
                try:
                    existing.unlink()
                except FileNotFoundError:
                    pass
            return None, {}

        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=resolved_root,
                prefix=".layer_offsets.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(raw_bytes)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())

            os.replace(tmp_path, target)
            tmp_path = None

            if existing is not None and existing.name != LAYER_OFFSETS_FILENAME:
                if existing.exists() and not existing.is_symlink():
                    try:
                        same = os.path.samefile(existing, target)
                    except OSError:
                        same = False
                    if same:
                        matched_after, _ = _match_path_ignoring_case(resolved_root, LAYER_OFFSETS_FILENAME)
                        if matched_after is not None and matched_after.name != LAYER_OFFSETS_FILENAME:
                            os.replace(matched_after, target)
                    else:
                        existing.unlink(missing_ok=True)
        except BaseException:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            raise

    return target, offsets


__all__ = [
    "LAYER_OFFSETS_FILENAME",
    "LAYER_OFFSETS_VERSION",
    "LAYER_OFFSET_MAX",
    "LAYER_OFFSET_MIN",
    "MAX_LAYER_OFFSETS_BYTES",
    "apply_layer_offsets_to_layers",
    "load_layer_offsets",
    "save_layer_offsets",
    "serialize_layer_offsets",
    "validate_layer_offsets_payload",
    "validate_portrait_root",
]
