"""Filename sanitization, content-disposition, relative asset ref, and manifest helpers."""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from pathlib import Path
import re
from typing import Any, Literal
from urllib.parse import quote

from galgame2voice.schemas.character_manifest import (
    CHARACTER_IDENTITY_MAX_LENGTH,
    clean_character_work,
    is_manifest_weight_undeclared,
    read_manifest_text,
)
from galgame2voice.services.character_package import _match_path_ignoring_case
from galgame2voice.services.character_voice_helpers import _resolved_path
from galgame2voice.text_encoding import decode_text
from galgame2voice.utils.path_guard import contains_traversal_payload, get_authorized_roots, resolve_weight_file_path

logger = logging.getLogger("galgame2voice.services.character_package_export")

WEIGHT_FIELDS: tuple[tuple[str, str], ...] = (
    ("gpt_weights", "gpt_weights_path"),
    ("sovits_weights", "sovits_weights_path"),
)
_WEIGHT_PROFILE_ATTR: dict[str, str] = dict(WEIGHT_FIELDS)

WeightSource = Literal["manifest", "profile"]
# "bundled": the character speaks with a file kept elsewhere (usually the engine folder); a full export copies it in.
WeightStatus = Literal["unconfigured", "in_pack", "bundled", "outside_pack", "missing", "path_escape"]
_WEIGHT_SUFFIX: dict[str, str] = {"gpt_weights": ".ckpt", "sovits_weights": ".pth"}


@dataclass(frozen=True)
class ResolvedPackWeight:
    """Normalized weight resolution shared between pack check and export."""

    field_key: str
    source: WeightSource | None
    status: WeightStatus
    raw_value: str | None = None
    manifest_ref: str | None = None
    resolved_file: Path | None = None
    display_name: str | None = None

_UNSAFE_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_ASCII_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})


def _sanitize_utf8_stem(raw_name: str, fallback: str) -> str:
    cleaned = _UNSAFE_FILENAME_CHARS_RE.sub("_", (raw_name or "").strip()).strip(". ")
    cleaned = cleaned[:80].rstrip(". ")
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    if cleaned.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        return f"_{cleaned}"
    return cleaned


def _sanitize_ascii_stem(raw_name: str, fallback: str) -> str:
    cleaned = _ASCII_SAFE_RE.sub("_", (raw_name or "").strip()).strip("._-")
    cleaned = cleaned[:80].rstrip("._-")
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    if cleaned.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        return f"_{cleaned}"
    return cleaned


def build_download_filenames(
    character_name: str,
    character_id: int,
    *,
    manifest_id: str | None = None,
) -> tuple[str, str]:
    """Returns ``(utf8_filename, ascii_fallback_filename)`` ending in ``.zip``."""
    fallback = f"character-{character_id}"
    utf8_stem = _sanitize_utf8_stem(character_name, fallback)
    ascii_stem = _sanitize_ascii_stem(character_name, "")
    if not ascii_stem and manifest_id:
        ascii_stem = _sanitize_ascii_stem(manifest_id, "")
    if not ascii_stem:
        ascii_stem = fallback
    return f"{utf8_stem}.zip", f"{ascii_stem}.zip"


def build_content_disposition(utf8_filename: str, ascii_filename: str) -> str:
    """Builds an RFC 6266 Content-Disposition header with ASCII fallback and UTF-8 filename*."""
    safe_ascii = _ASCII_SAFE_RE.sub("_", ascii_filename).strip("._-") or "character.zip"
    if not safe_ascii.lower().endswith(".zip"):
        safe_ascii = f"{safe_ascii}.zip"
    encoded_utf8 = quote(utf8_filename, safe="")
    return f'attachment; filename="{safe_ascii}"; filename*=UTF-8\'\'{encoded_utf8}'


def _is_windows_drive_path(value: str) -> bool:
    return len(value) >= 2 and value[1] == ":" and value[0].isalpha()


def _normalize_relative_asset_ref(value: object, pack_root: Path | None) -> str | None:
    """Normalizes a relative manifest path to POSIX slashes; strips host-absolute leaks."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    posix = raw.replace("\\", "/")
    if posix.startswith("/") or _is_windows_drive_path(posix):
        if pack_root is not None:
            try:
                resolved = Path(raw).resolve()
                if resolved.is_relative_to(pack_root):
                    return resolved.relative_to(pack_root).as_posix()
            except OSError:
                return None
        return None
    parts = [part for part in posix.split("/") if part and part != "."]
    if not parts or any(part == ".." for part in parts):
        return None
    return "/".join(parts)


def _display_filename(raw_path: str) -> str:
    """Extracts only the basename for user-facing messages without leaking host directories."""
    normalized = str(raw_path or "").strip().strip("\"'").replace("\\", "/").rstrip("/")
    return normalized.rsplit("/", 1)[-1]


def _resolve_profile_weight_path(raw_val: str) -> Path | None:
    """Resolves a DB voice-profile weight path (project-relative or absolute) to a real Path."""
    try:
        resolved_str = resolve_weight_file_path(raw_val)
        return _resolved_path(resolved_str)
    except (OSError, ValueError):
        return None


def _bundled_weight_ref(pack_root: Path, file_name: str) -> str:
    """Archive path for a copied-in weight that no file already in the pack uses."""
    try:
        taken = {entry.name.lower() for entry in (pack_root / "weights").iterdir()}
    except OSError:
        taken = set()
    name, number = file_name, 2
    while name.lower() in taken:
        name = f"{Path(file_name).stem}_{number}{Path(file_name).suffix}"
        number += 1
    return f"weights/{name}"


def _weight_in_use(field_key: str, profile: Any, pack_root: Path) -> ResolvedPackWeight | None:
    """The weight file the character speaks with now, when it is one an export may copy.

    Only a complete .ckpt/.pth under a folder the app already reads models from counts: a pack
    from someone else could name any path on this computer, and that file must not be shared.
    """
    raw = getattr(profile, _WEIGHT_PROFILE_ATTR[field_key], None)
    if not isinstance(raw, str) or not raw.strip():
        return None
    resolved = _resolve_profile_weight_path(raw.strip())
    try:
        if (resolved is None or resolved.suffix.lower() != _WEIGHT_SUFFIX[field_key]
                or not resolved.is_file() or resolved.stat().st_size == 0):
            return None
        inside = resolved.is_relative_to(pack_root)
        if not inside and not any(resolved.is_relative_to(root) for root in get_authorized_roots()):
            return None
    except OSError:
        return None
    return ResolvedPackWeight(
        field_key=field_key,
        source="profile",
        status="in_pack" if inside else "bundled",
        raw_value=raw.strip(),
        manifest_ref=resolved.relative_to(pack_root).as_posix() if inside else _bundled_weight_ref(pack_root, resolved.name),
        resolved_file=resolved,
        display_name=resolved.name,
    )


def resolve_pack_weight(
    field_key: str,
    raw_manifest: dict[str, Any],
    profile: Any,
    pack_root: Path | None,
) -> ResolvedPackWeight:
    """Resolves one weight slot (gpt_weights/sovits_weights) to what a full export ships.

    The file the character speaks with now wins, so the shared pack sounds the same. Without a
    usable one, ``manifest.json`` decides, then the profile value when the manifest is silent.
    """
    declared = _resolve_declared_weight(field_key, raw_manifest, profile, pack_root)
    if pack_root is None or declared.status == "path_escape":
        return declared
    in_use = _weight_in_use(field_key, profile, pack_root.resolve())
    if in_use is None or in_use.resolved_file == declared.resolved_file:
        return declared
    return in_use


def _resolve_declared_weight(
    field_key: str,
    raw_manifest: dict[str, Any],
    profile: Any,
    pack_root: Path | None,
) -> ResolvedPackWeight:
    """Resolves one weight slot from the manifest, or from the profile when the manifest does not declare it."""
    pack_root_resolved = pack_root.resolve() if pack_root is not None else None
    raw_manifest_val = raw_manifest.get(field_key)
    manifest_undeclared = is_manifest_weight_undeclared(raw_manifest_val)

    if not manifest_undeclared:
        if not isinstance(raw_manifest_val, str):
            return ResolvedPackWeight(field_key=field_key, source=None, status="unconfigured")
        raw_val = raw_manifest_val.strip()
        rel_weight = _normalize_relative_asset_ref(raw_val, pack_root_resolved)
        if rel_weight is None:
            return ResolvedPackWeight(
                field_key=field_key,
                source="manifest",
                status="outside_pack",
                raw_value=raw_val,
                manifest_ref=None,
            )
        if contains_traversal_payload(raw_val):
            return ResolvedPackWeight(
                field_key=field_key,
                source="manifest",
                status="path_escape",
                raw_value=raw_val,
                manifest_ref=rel_weight,
            )
        if pack_root_resolved is None:
            return ResolvedPackWeight(
                field_key=field_key,
                source="manifest",
                status="outside_pack",
                raw_value=raw_val,
                manifest_ref=rel_weight,
            )
        direct = pack_root_resolved / rel_weight
        found = direct if (direct.is_file() and not direct.is_symlink()) else None
        if found is None:
            matched, _amb = _match_path_ignoring_case(pack_root_resolved, rel_weight)
            if matched is not None and matched.is_file() and not matched.is_symlink():
                found = matched
        if found is None:
            return ResolvedPackWeight(
                field_key=field_key,
                source="manifest",
                status="missing",
                raw_value=raw_val,
                manifest_ref=rel_weight,
            )
        try:
            resolved_file = found.resolve()
        except OSError:
            resolved_file = None
        if resolved_file is None or not resolved_file.is_relative_to(pack_root_resolved) or not resolved_file.is_file():
            return ResolvedPackWeight(
                field_key=field_key,
                source="manifest",
                status="missing",
                raw_value=raw_val,
                manifest_ref=rel_weight,
            )
        return ResolvedPackWeight(
            field_key=field_key,
            source="manifest",
            status="in_pack",
            raw_value=raw_val,
            manifest_ref=rel_weight,
            resolved_file=resolved_file,
        )

    profile_attr = _WEIGHT_PROFILE_ATTR[field_key]
    raw_profile_val = getattr(profile, profile_attr, None) if profile is not None else None
    if not isinstance(raw_profile_val, str) or not raw_profile_val.strip():
        return ResolvedPackWeight(field_key=field_key, source=None, status="unconfigured")

    raw_val = raw_profile_val.strip()
    display_name = _display_filename(raw_val)
    if pack_root_resolved is None:
        return ResolvedPackWeight(
            field_key=field_key,
            source="profile",
            status="outside_pack",
            raw_value=raw_val,
            manifest_ref=None,
            display_name=display_name,
        )

    resolved = _resolve_profile_weight_path(raw_val)
    if resolved is None or not resolved.is_relative_to(pack_root_resolved):
        return ResolvedPackWeight(
            field_key=field_key,
            source="profile",
            status="outside_pack",
            raw_value=raw_val,
            manifest_ref=None,
            display_name=display_name,
        )
    if not resolved.is_file():
        return ResolvedPackWeight(
            field_key=field_key,
            source="profile",
            status="missing",
            raw_value=raw_val,
            manifest_ref=None,
            display_name=display_name,
        )

    rel_weight = resolved.relative_to(pack_root_resolved).as_posix()
    return ResolvedPackWeight(
        field_key=field_key,
        source="profile",
        status="in_pack",
        raw_value=raw_val,
        manifest_ref=rel_weight,
        resolved_file=resolved,
        display_name=display_name,
    )


def _load_existing_manifest(pack_root: Path) -> dict[str, Any]:
    """Reads and parses root ``manifest.json`` (case-insensitive) from ``pack_root`` if present and safe."""
    from galgame2voice.services.character_package_export import CharacterExportUnsafePackError

    manifest_path: Path | None = None
    exact = pack_root / "manifest.json"
    if exact.exists() or exact.is_symlink():
        manifest_path = exact
    else:
        for entry in sorted(pack_root.iterdir(), key=lambda p: p.name.lower()):
            if entry.name.lower() == "manifest.json":
                manifest_path = entry
                break
    if manifest_path is None:
        return {}
    if manifest_path.is_symlink():
        raise CharacterExportUnsafePackError("manifest.json 不能是符号链接")
    try:
        resolved = manifest_path.resolve()
    except OSError as exc:
        raise CharacterExportUnsafePackError(f"无法解析 manifest.json 路径：{exc}") from exc
    if not resolved.is_relative_to(pack_root) or not resolved.is_file():
        raise CharacterExportUnsafePackError("manifest.json 路径超出角色包目录边界")

    try:
        raw_text = read_manifest_text(resolved)
        raw_data = json.loads(raw_text)
    except Exception as exc:
        logger.warning("Failed to parse existing manifest.json at %s: %s", resolved, exc)
        return {}
    return dict(raw_data) if isinstance(raw_data, dict) else {}


def _load_system_prompt_fallback(pack_root: Path) -> str:
    from galgame2voice.services.character_package_export import CharacterExportUnsafePackError

    prompt_path = pack_root / "system_prompt.txt"
    if prompt_path.is_symlink():
        raise CharacterExportUnsafePackError("system_prompt.txt 不能是符号链接")
    if not prompt_path.is_file():
        return ""
    try:
        resolved = prompt_path.resolve()
        if not resolved.is_relative_to(pack_root):
            raise CharacterExportUnsafePackError("system_prompt.txt 路径超出角色包目录边界")
        return decode_text(resolved.read_bytes()).strip()
    except CharacterExportUnsafePackError:
        raise
    except Exception:
        return ""


def _build_normalized_manifest(
    profile: Any,
    existing: dict[str, Any],
    pack_root: Path | None,
    *,
    include_assets: bool = True,
    include_weights: bool = True,
) -> dict[str, Any]:
    """Merges on-disk pack manifest with DB profile metadata into a clean re-importable manifest."""
    manifest: dict[str, Any] = dict(existing)

    raw_id = manifest.get("id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        fallback_id = _sanitize_ascii_stem(getattr(profile, "name", ""), "") or f"character_{profile.id}"
        manifest["id"] = fallback_id[:CHARACTER_IDENTITY_MAX_LENGTH]
    else:
        manifest["id"] = raw_id.strip()[:CHARACTER_IDENTITY_MAX_LENGTH]

    prof_name = (getattr(profile, "name", "") or "").strip()
    if prof_name:
        manifest["name"] = prof_name[:CHARACTER_IDENTITY_MAX_LENGTH]
    elif not isinstance(manifest.get("name"), str) or not manifest["name"].strip():
        manifest["name"] = manifest["id"]

    manifest.setdefault("manifest_version", "2.0")
    manifest.setdefault("version", "1.0.0")

    prof_desc = getattr(profile, "description", None)
    if isinstance(prof_desc, str) and prof_desc.strip():
        manifest["description"] = prof_desc
    else:
        manifest.setdefault("description", "")

    prof_prompt = getattr(profile, "system_prompt", None)
    if isinstance(prof_prompt, str) and prof_prompt.strip():
        manifest["system_prompt"] = prof_prompt
    elif not isinstance(manifest.get("system_prompt"), str) or not manifest["system_prompt"].strip():
        fallback_prompt = _load_system_prompt_fallback(pack_root) if pack_root is not None else ""
        manifest["system_prompt"] = fallback_prompt

    pack_weights = include_assets and include_weights
    for weight_key, _profile_attr in WEIGHT_FIELDS:
        if not pack_weights:
            manifest.pop(weight_key, None)
            continue
        resolved_weight = resolve_pack_weight(weight_key, existing, profile, pack_root)
        if resolved_weight.manifest_ref is not None:
            manifest[weight_key] = resolved_weight.manifest_ref
        else:
            manifest.pop(weight_key, None)

    if not pack_weights:
        manifest["weights_included"] = False
    elif "weights_included" in manifest:
        raw_wi = manifest["weights_included"]
        if isinstance(raw_wi, bool):
            if raw_wi is False and manifest.get("gpt_weights") and manifest.get("sovits_weights"):
                manifest["weights_included"] = True
        else:
            manifest.pop("weights_included", None)

    if not include_assets:
        manifest.pop("portrait", None)
    elif isinstance(manifest.get("portrait"), str):
        norm_portrait = _normalize_relative_asset_ref(manifest["portrait"], pack_root)
        if norm_portrait is not None:
            manifest["portrait"] = norm_portrait
        else:
            manifest.pop("portrait", None)
    elif isinstance(manifest.get("portrait"), dict):
        cleaned_portrait: dict[str, Any] = {}
        for pk, pv in manifest["portrait"].items():
            if isinstance(pv, str) and (Path(pv).is_absolute() or "/" in pv or "\\" in pv):
                norm_pv = _normalize_relative_asset_ref(pv, pack_root)
                if norm_pv is not None:
                    cleaned_portrait[pk] = norm_pv
            else:
                cleaned_portrait[pk] = pv
        manifest["portrait"] = cleaned_portrait

    raw_emotions = manifest.get("emotions")
    normalized_emotions: dict[str, Any] = {}
    if isinstance(raw_emotions, dict):
        for emo_key, emo_val in raw_emotions.items():
            if not isinstance(emo_key, str) or not isinstance(emo_val, dict):
                continue
            emo_copy = dict(emo_val)
            if not include_assets:
                emo_copy.pop("audio", None)
            else:
                audio_ref = _normalize_relative_asset_ref(emo_copy.get("audio"), pack_root)
                if audio_ref is not None:
                    emo_copy["audio"] = audio_ref
                else:
                    emo_copy.pop("audio", None)
            normalized_emotions[emo_key] = emo_copy
    manifest["emotions"] = normalized_emotions

    if not manifest.get("default_emotion"):
        manifest["default_emotion"] = next(iter(normalized_emotions), "gentle")

    if "work" in manifest:
        cleaned_work = clean_character_work(manifest.get("work"))
        if cleaned_work is not None:
            manifest["work"] = cleaned_work
        else:
            manifest.pop("work", None)

    # Strip any accidental sensitive keys that should never be exported in a portable pack.
    for forbidden_key in ("api_key", "api_keys", "secret", "secrets", "console_token", "memories", "history"):
        manifest.pop(forbidden_key, None)

    return manifest
