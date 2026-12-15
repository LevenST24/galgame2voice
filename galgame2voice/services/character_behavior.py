"""Character Behavior Pack loader, mtime cache, and declarative builtin presets.

Resolves the active character's `CharacterBehaviorConfig` in priority order:
1. Custom `characters/<pack>/behavior.json` (strictly validated; invalid files log a warning
   and fall back safely to `GENERIC_DEFAULT_BEHAVIOR`).
2. Declarative builtin Shiki Natsume preset ONLY when the character matches legacy Natsume
   and has no custom `behavior.json`.
3. Clean generic defaults (`GENERIC_DEFAULT_BEHAVIOR`) with zero Natsume-specific strings.
"""

from __future__ import annotations

from collections.abc import Iterable
import json
import logging
import os
import tempfile
import threading
from pathlib import Path

from pydantic import ValidationError

from galgame2voice.schemas.character_behavior import (
    MAX_BEHAVIOR_BYTES,
    CharacterBehaviorConfig,
    StoryEventRule,
)
from galgame2voice.services.character_behavior_schema import (
    BEHAVIOR_FILENAME,
    DEFAULT_COMPLIMENT_KEYWORDS,
    GENERIC_DEFAULT_BEHAVIOR,
    NATSUME_BUILTIN_BEHAVIOR,
    _LEGACY_NATSUME_KEYS,
    _validate_behavior_pack_dir,
    _validate_behavior_target,
    format_behavior_validation_error,
    validate_behavior_file,
)
from galgame2voice.services.character_identity import _bilingual_parts, identity_key
from galgame2voice.services.character_package import _match_path_ignoring_case
from galgame2voice.text_encoding import decode_text

logger = logging.getLogger("galgame2voice.services.character_behavior")

_BEHAVIOR_CACHE_MAX = 256

# Cache entry: resolved behavior.json path -> ((mtime_ns, size), validated config or None if invalid)
_BEHAVIOR_CACHE: dict[str, tuple[tuple[int, int], CharacterBehaviorConfig | None]] = {}
_BEHAVIOR_CACHE_LOCK = threading.Lock()
_BEHAVIOR_IO_LOCK = threading.Lock()


def clear_behavior_cache() -> None:
    """Clears cached behavior.json configs (used by tests and rescan hooks)."""
    with _BEHAVIOR_CACHE_LOCK:
        _BEHAVIOR_CACHE.clear()


def clear_behavior_config_cache() -> None:
    """Alias for ``clear_behavior_cache`` used by rescan and import hooks."""
    clear_behavior_cache()


def is_legacy_natsume_character(character_name: str | None) -> bool:
    """Whether ``character_name`` matches legacy Shiki Natsume (or None for legacy unspecified callers)."""
    if character_name is None:
        return True
    if not isinstance(character_name, str) or not character_name.strip():
        return False
    if identity_key(character_name) in _LEGACY_NATSUME_KEYS:
        return True
    parts = _bilingual_parts(character_name)
    return bool(parts) and all(part in _LEGACY_NATSUME_KEYS for part in parts)


def _find_behavior_file(pack_dir: Path) -> Path | None:
    """Locates behavior.json inside ``pack_dir`` (with case-insensitive fallback for cross-OS packs)."""
    direct = pack_dir / BEHAVIOR_FILENAME
    if direct.is_file():
        return direct
    matched, _ambiguous = _match_path_ignoring_case(pack_dir, BEHAVIOR_FILENAME)
    return matched if matched is not None and matched.is_file() else None


def _load_behavior_file_with_status(pack_dir: Path) -> tuple[CharacterBehaviorConfig | None, bool]:
    """Loads and validates `behavior.json` from ``pack_dir``.

    Returns `(config, file_present)`:
    - `(config, True)` when a valid `behavior.json` was loaded.
    - `(None, True)` when `behavior.json` exists but is invalid/unreadable (logged warning).
    - `(None, False)` when no `behavior.json` exists in ``pack_dir``.
    """
    try:
        resolved_dir = Path(pack_dir).resolve()
        if not resolved_dir.is_dir():
            return None, False
        behavior_path = _find_behavior_file(resolved_dir)
        if behavior_path is None:
            return None, False
        resolved_file = behavior_path.resolve()
        if not resolved_file.is_relative_to(resolved_dir):
            logger.warning("Rejected out-of-package behavior.json path: %s", resolved_file)
            return None, True
        stat = resolved_file.stat()
    except OSError as exc:
        logger.warning("Could not access behavior.json in %s: %s", pack_dir, exc)
        return None, True

    cache_key = os.fspath(resolved_file)
    sig = (stat.st_mtime_ns, stat.st_size)

    with _BEHAVIOR_CACHE_LOCK:
        cached = _BEHAVIOR_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig:
            return cached[1], True

    config: CharacterBehaviorConfig | None = None
    if stat.st_size > MAX_BEHAVIOR_BYTES:
        logger.warning(
            "Ignoring behavior.json at %s: file size %d exceeds limit (%d bytes); falling back to defaults.",
            resolved_file, stat.st_size, MAX_BEHAVIOR_BYTES,
        )
    else:
        try:
            raw_text = decode_text(resolved_file.read_bytes())
            raw_json = json.loads(raw_text)
            if not isinstance(raw_json, dict):
                raise ValueError("behavior.json root must be a JSON object")
            config = CharacterBehaviorConfig.model_validate(raw_json)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValidationError, ValueError, TypeError) as exc:
            logger.warning(
                "Invalid behavior.json at %s (%s); falling back to generic defaults.",
                resolved_file, exc,
            )
            config = None

    with _BEHAVIOR_CACHE_LOCK:
        if len(_BEHAVIOR_CACHE) >= _BEHAVIOR_CACHE_MAX and cache_key not in _BEHAVIOR_CACHE:
            _BEHAVIOR_CACHE.pop(next(iter(_BEHAVIOR_CACHE)), None)
        _BEHAVIOR_CACHE[cache_key] = (sig, config)

    return config, True


def load_character_behavior(pack_dir: Path) -> CharacterBehaviorConfig | None:
    """Loads and validates `behavior.json` from a character pack directory, or returns None."""
    config, _present = _load_behavior_file_with_status(pack_dir)
    return config


def _lookup_package_dir(character_name: str) -> tuple[Path | None, str | None]:
    """Resolves a discovered character package directory and canonical manifest name, if available."""
    try:
        from galgame2voice.services.character_manager import get_character_manager

        pkg = get_character_manager().get_character(character_name)
    except Exception as exc:
        logger.debug("Character package lookup skipped for %r: %s", character_name, exc)
        return None, None
    if pkg is None or not getattr(pkg, "is_valid", True):
        return None, None
    folder = getattr(pkg, "folder", None)
    if folder is None:
        return None, None
    own_name = getattr(getattr(pkg, "manifest", None), "name", None)
    return Path(folder), own_name if isinstance(own_name, str) else None


def resolve_character_behavior_with_source(
    character_name: str | None = None,
    *,
    pack_dir: Path | None = None,
) -> tuple[CharacterBehaviorConfig, bool]:
    """Resolves ``(behavior_config, has_behavior_pack)`` for a character.

    ``has_behavior_pack`` is True only when a valid custom ``behavior.json`` was loaded
    from the character's package directory.
    """
    if pack_dir is not None:
        config, file_present = _load_behavior_file_with_status(pack_dir)
        if config is not None:
            return config, True
        if file_present:
            return GENERIC_DEFAULT_BEHAVIOR, False
        if character_name is not None and is_legacy_natsume_character(character_name):
            return NATSUME_BUILTIN_BEHAVIOR, False
        return GENERIC_DEFAULT_BEHAVIOR, False

    if character_name is None:
        return NATSUME_BUILTIN_BEHAVIOR, False

    clean_name = character_name.strip() if isinstance(character_name, str) else ""
    if not clean_name:
        return GENERIC_DEFAULT_BEHAVIOR, False

    discovered_dir, own_name = _lookup_package_dir(clean_name)
    if discovered_dir is not None:
        config, file_present = _load_behavior_file_with_status(discovered_dir)
        if config is not None:
            return config, True
        if file_present:
            return GENERIC_DEFAULT_BEHAVIOR, False
        if is_legacy_natsume_character(clean_name) or (
            own_name is not None and is_legacy_natsume_character(own_name)
        ):
            return NATSUME_BUILTIN_BEHAVIOR, False
        return GENERIC_DEFAULT_BEHAVIOR, False

    if is_legacy_natsume_character(clean_name):
        return NATSUME_BUILTIN_BEHAVIOR, False
    return GENERIC_DEFAULT_BEHAVIOR, False


def resolve_character_behavior(
    character_name: str | None = None,
    *,
    pack_dir: Path | None = None,
) -> CharacterBehaviorConfig:
    """Resolves the effective `CharacterBehaviorConfig` for a character.

    - When ``pack_dir`` is provided (or discovered via ``CharacterManager``):
      - Valid ``behavior.json`` wins.
      - Invalid ``behavior.json`` falls back safely to ``GENERIC_DEFAULT_BEHAVIOR``.
      - Missing ``behavior.json`` uses ``NATSUME_BUILTIN_BEHAVIOR`` only if the character
        matches legacy Shiki Natsume (never when ``pack_dir`` is passed with ``character_name=None``).
    - When no package directory exists:
      - Uses ``NATSUME_BUILTIN_BEHAVIOR`` for legacy Natsume (or ``character_name=None``),
        else ``GENERIC_DEFAULT_BEHAVIOR``.
    """
    config, _has_pack = resolve_character_behavior_with_source(character_name, pack_dir=pack_dir)
    return config


def inspect_character_behavior(
    character_name: str | None = None,
    *,
    pack_dir: Path | None = None,
) -> tuple[CharacterBehaviorConfig, str, str | None]:
    """Inspects the effective behavior configuration, its source, and any on-disk validation warning.

    Returns ``(config, source, validation_warning)`` where ``source`` is:
    - ``"pack"`` when a valid ``behavior.json`` exists in ``pack_dir`` (or discovered via ``CharacterManager``).
    - ``"builtin_natsume"`` when no valid ``behavior.json`` exists and the character matches
      legacy Shiki Natsume (same rules as ``resolve_character_behavior_with_source``).
    - ``"default"`` otherwise (including safe fallback when an invalid ``behavior.json`` exists on disk).
    """
    if pack_dir is not None:
        config, _behavior_path, warning = validate_behavior_file(pack_dir)
        if config is not None:
            return config, "pack", None
        if warning is not None:
            return GENERIC_DEFAULT_BEHAVIOR, "default", warning
        if character_name is not None and is_legacy_natsume_character(character_name):
            return NATSUME_BUILTIN_BEHAVIOR, "builtin_natsume", None
        return GENERIC_DEFAULT_BEHAVIOR, "default", None

    if character_name is None:
        return NATSUME_BUILTIN_BEHAVIOR, "builtin_natsume", None

    clean_name = character_name.strip() if isinstance(character_name, str) else ""
    if not clean_name:
        return GENERIC_DEFAULT_BEHAVIOR, "default", None

    discovered_dir, own_name = _lookup_package_dir(clean_name)
    if discovered_dir is not None:
        config, _behavior_path, warning = validate_behavior_file(discovered_dir)
        if config is not None:
            return config, "pack", None
        if warning is not None:
            return GENERIC_DEFAULT_BEHAVIOR, "default", warning
        if is_legacy_natsume_character(clean_name) or (
            own_name is not None and is_legacy_natsume_character(own_name)
        ):
            return NATSUME_BUILTIN_BEHAVIOR, "builtin_natsume", None
        return GENERIC_DEFAULT_BEHAVIOR, "default", None

    if is_legacy_natsume_character(clean_name):
        return NATSUME_BUILTIN_BEHAVIOR, "builtin_natsume", None
    return GENERIC_DEFAULT_BEHAVIOR, "default", None


def save_character_behavior(pack_dir: Path, config: CharacterBehaviorConfig) -> Path:
    """Atomically writes ``config`` to canonical ``behavior.json`` inside ``pack_dir`` and clears cache."""
    if not isinstance(config, CharacterBehaviorConfig):
        raise ValueError("无效的行为配置对象")
    pack_root = _validate_behavior_pack_dir(pack_dir)

    serialized = json.dumps(config.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"
    raw_bytes = serialized.encode("utf-8")
    if len(raw_bytes) > MAX_BEHAVIOR_BYTES:
        raise ValueError("行为配置文件超过 512 KiB 上限")

    with _BEHAVIOR_IO_LOCK:
        existing, ambiguous = _match_path_ignoring_case(pack_root, BEHAVIOR_FILENAME)
        if ambiguous:
            raise ValueError("目录中存在多个仅大小写不同的 behavior.json 文件，请只保留一个")
        if existing is not None:
            _validate_behavior_target(pack_root, existing)

        target = pack_root / BEHAVIOR_FILENAME
        _validate_behavior_target(pack_root, target)

        tmp_path: Path | None = None
        replaced = False
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=pack_root,
                prefix=".behavior.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(raw_bytes)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())

            os.replace(tmp_path, target)
            tmp_path = None
            replaced = True

            if existing is not None and existing.name != BEHAVIOR_FILENAME:
                if existing.exists() and not existing.is_symlink():
                    try:
                        same = os.path.samefile(existing, target)
                    except OSError:
                        same = False
                    if same:
                        matched_after, _ = _match_path_ignoring_case(pack_root, BEHAVIOR_FILENAME)
                        if matched_after is not None and matched_after.name != BEHAVIOR_FILENAME:
                            os.replace(matched_after, target)
                    else:
                        existing.unlink(missing_ok=True)
        except BaseException:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            raise
        finally:
            if replaced:
                clear_behavior_cache()

    return target


def reset_character_behavior(pack_dir: Path) -> bool:
    """Removes ``behavior.json`` (case-insensitive) from ``pack_dir`` and clears cache.

    Returns ``True`` when an existing file was removed, or ``False`` when absent.
    """
    pack_root = _validate_behavior_pack_dir(pack_dir)
    with _BEHAVIOR_IO_LOCK:
        existing, ambiguous = _match_path_ignoring_case(pack_root, BEHAVIOR_FILENAME)
        if ambiguous:
            raise ValueError("目录中存在多个仅大小写不同的 behavior.json 文件，请只保留一个")
        if existing is None:
            direct = pack_root / BEHAVIOR_FILENAME
            if direct.is_symlink():
                raise ValueError("behavior.json 不能是符号链接")
            clear_behavior_cache()
            return False

        _validate_behavior_target(pack_root, existing)
        try:
            existing.unlink()
        except FileNotFoundError:
            clear_behavior_cache()
            return False
        clear_behavior_cache()
        return True


def _scene_matches(rule_scene: str, active_scene_lower: str | None) -> bool:
    """Matches an event rule's required scene against the current scene key (exact or `<work>/<scene>` suffix)."""
    if not active_scene_lower:
        return False
    target = rule_scene.strip().lower()
    if not target:
        return True
    if active_scene_lower == target:
        return True
    if "/" not in target and active_scene_lower.endswith(f"/{target}"):
        return True
    return False


def select_triggered_story_event(
    config: CharacterBehaviorConfig | None,
    *,
    level: int,
    user_message: str,
    scene_id: str | None = None,
    seen_event_ids: Iterable[str] = (),
) -> StoryEventRule | None:
    """Selects at most one triggered declarative story event for the current turn.

    Rules are evaluated in declaration order:
    - ``once=True`` rules whose ID is already in ``seen_event_ids`` are skipped.
    - Affection ``level`` must lie within ``[min_level, max_level]``.
    - If ``scene`` is declared, ``scene_id`` must match (exact or short suffix of ``<work>/<scene>``).
    - If ``keywords`` is non-empty, at least one keyword must appear case-insensitively in ``user_message``.
    """
    if config is None or not config.story_events:
        return None
    try:
        curr_level = int(level)
    except (TypeError, ValueError):
        curr_level = 1

    seen = set(seen_event_ids or ())
    msg_lower = user_message[:4000].lower() if isinstance(user_message, str) else ""
    active_scene_lower = (
        scene_id.strip().lower() if isinstance(scene_id, str) and scene_id.strip() else None
    )

    for rule in config.story_events:
        if rule.once and rule.id in seen:
            continue
        if curr_level < rule.min_level:
            continue
        if rule.max_level is not None and curr_level > rule.max_level:
            continue
        if rule.scene is not None and not _scene_matches(rule.scene, active_scene_lower):
            continue
        if rule.keywords:
            if not msg_lower or not any(kw.lower() in msg_lower for kw in rule.keywords):
                continue
        return rule
    return None


__all__ = [
    "BEHAVIOR_FILENAME",
    "DEFAULT_COMPLIMENT_KEYWORDS",
    "GENERIC_DEFAULT_BEHAVIOR",
    "NATSUME_BUILTIN_BEHAVIOR",
    "clear_behavior_cache",
    "clear_behavior_config_cache",
    "format_behavior_validation_error",
    "inspect_character_behavior",
    "is_legacy_natsume_character",
    "load_character_behavior",
    "reset_character_behavior",
    "resolve_character_behavior",
    "resolve_character_behavior_with_source",
    "save_character_behavior",
    "select_triggered_story_event",
    "validate_behavior_file",
]
