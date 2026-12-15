"""
Story-event tracking/formatting/selection and acting-menu/scene cache helpers
extracted from ``context_builder.py``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
from pathlib import Path
from typing import Any, Sequence
import aiosqlite

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.schemas.character_behavior import CharacterBehaviorConfig, StoryEventRule
from galgame2voice.schemas.character_manifest import clean_character_work
from galgame2voice.services.background_manifest import load_background_pack, load_background_packs
from galgame2voice.services.character_behavior import select_triggered_story_event
from galgame2voice.services.character_manager import get_character_manager
from galgame2voice.services.chat_pipelines.acting_menu import build_acting_menu
from galgame2voice.services.portrait_manifest import load_portrait_manifest

logger = logging.getLogger(__name__)

_ACTING_MENU_CACHE: dict[tuple[Any, ...], dict | None] = {}
_ACTING_MENU_CACHE_LOCK = threading.Lock()
_ACTING_MENU_CACHE_MAX = 256


def _cb_attr(name: str, default: Any) -> Any:
    """Reads an attribute from context_builder if loaded so test monkeypatches on context_builder apply."""
    cb = sys.modules.get("galgame2voice.services.chat_pipelines.context_builder")
    return getattr(cb, name, default) if cb is not None else default


def clear_acting_menu_cache() -> None:
    """Clears cached acting menus."""
    with _ACTING_MENU_CACHE_LOCK:
        _ACTING_MENU_CACHE.clear()


_SEEN_STORY_EVENTS: dict[tuple[str, int], set[str]] = {}
_SEEN_STORY_EVENTS_LOCK = threading.Lock()
_SEEN_STORY_EVENTS_MAX_OWNERS = 1024
_SEEN_STORY_EVENTS_MAX_PER_OWNER = 128
_RE_STORY_CONTROL_AND_BIDI = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")
_RE_STORY_WS = re.compile(r"\s+")


def clear_story_event_history() -> None:
    """Clears in-memory once-only story event tracking (used by tests)."""
    with _SEEN_STORY_EVENTS_LOCK:
        _SEEN_STORY_EVENTS.clear()


def _sanitize_story_text(text: str, *, max_len: int) -> str:
    """Sanitizes a single-line story event title or hint for prompt injection."""
    cleaned = _RE_STORY_WS.sub(" ", text)
    cleaned = _RE_STORY_CONTROL_AND_BIDI.sub("", cleaned)
    cleaned = _RE_STORY_WS.sub(" ", cleaned).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].strip()
    return cleaned


def _format_story_event_instruction(event: StoryEventRule) -> str:
    """Formats one triggered story event as a single-line system instruction."""
    clean_hint = _sanitize_story_text(event.prompt_hint, max_len=300)
    if not clean_hint:
        return ""
    clean_title = _sanitize_story_text(event.title, max_len=100)
    title_prefix = f"（{clean_title}）" if clean_title else ""
    return f"【触发剧情事件】{title_prefix}{clean_hint}"


def _story_event_meta(event: StoryEventRule) -> dict[str, Any]:
    """Lightweight public metadata of a story event injected into this turn's prompt."""
    meta: dict[str, Any] = {"id": event.id, "title": event.title}
    if len(event.choices) >= 2:
        meta["choices"] = list(event.choices)
    return meta


STORY_EVENT_UNLOCK_PREFIX = "story_event:"


def extract_seen_story_event_ids(unlocked_dialogues: Sequence[str] | None) -> set[str]:
    """Extracts persisted once-only story event IDs from ``character_affection.unlocked_dialogues``."""
    return {
        item[len(STORY_EVENT_UNLOCK_PREFIX):]
        for item in (unlocked_dialogues or ())
        if isinstance(item, str) and item.startswith(STORY_EVENT_UNLOCK_PREFIX)
    }


def _record_story_event_in_memory(user_id: str, profile_id: int, event_id: str) -> None:
    """Records a seen once-only story event ID in the bounded in-process cache."""
    if not event_id:
        return
    owner_key = (user_id, profile_id)
    with _SEEN_STORY_EVENTS_LOCK:
        seen = _SEEN_STORY_EVENTS.get(owner_key)
        if seen is None:
            if len(_SEEN_STORY_EVENTS) >= _SEEN_STORY_EVENTS_MAX_OWNERS:
                _SEEN_STORY_EVENTS.pop(next(iter(_SEEN_STORY_EVENTS)), None)
            seen = set()
            _SEEN_STORY_EVENTS[owner_key] = seen
        if len(seen) < _SEEN_STORY_EVENTS_MAX_PER_OWNER:
            seen.add(event_id)


async def record_story_event_seen(
    conn: aiosqlite.Connection,
    user_id: str,
    profile_id: int,
    event_id: str,
) -> None:
    """Persists a played once-only story event ID to SQLite and updates the in-process cache."""
    if not event_id:
        return
    _record_story_event_in_memory(user_id, profile_id, event_id)
    await crud.get_or_create_character_affection(conn, user_id=user_id, character_id=profile_id)
    await crud.unlock_character_dialogues(
        conn,
        user_id,
        profile_id,
        [f"{STORY_EVENT_UNLOCK_PREFIX}{event_id}"],
    )


def _select_story_event(
    behavior_config: CharacterBehaviorConfig | None,
    *,
    user_id: str,
    profile_id: int,
    level: int,
    user_message: str,
    scene_id: str | None,
    persisted_unlocked: Sequence[str] | None = None,
) -> StoryEventRule | None:
    """Selects at most one eligible story event without mutating seen history before turn commit."""
    if behavior_config is None or not behavior_config.story_events:
        return None
    owner_key = (user_id, profile_id)
    with _SEEN_STORY_EVENTS_LOCK:
        mem_seen = set(_SEEN_STORY_EVENTS.get(owner_key) or ())
    seen = mem_seen | extract_seen_story_event_ids(persisted_unlocked)
    return select_triggered_story_event(
        behavior_config,
        level=level,
        user_message=user_message,
        scene_id=scene_id,
        seen_event_ids=seen,
    )


def _resolve_session_scene_id(
    session: Any | None,
    menu: dict[str, Any] | None,
    explicit_scene_id: str | None = None,
    recent_scene_id: str | None = None,
) -> str | None:
    """Resolves active scene ID from explicit override, session advBackground, recent act.scene, or default scene."""
    if isinstance(explicit_scene_id, str) and explicit_scene_id.strip():
        return explicit_scene_id.strip()

    explicit_none = False
    raw_settings = getattr(session, "settings_json", None) if session is not None else None
    if isinstance(raw_settings, str) and raw_settings.strip():
        try:
            parsed = json.loads(raw_settings)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            bg = parsed.get("advBackground")
            if isinstance(bg, str):
                cleaned = bg.strip()
                if cleaned.lower() == "none":
                    explicit_none = True
                elif cleaned:
                    return cleaned

    if not explicit_none and isinstance(menu, dict):
        scenes = menu.get("scenes")
        if isinstance(scenes, list):
            if isinstance(recent_scene_id, str) and recent_scene_id.strip() in scenes:
                return recent_scene_id.strip()
            if scenes and isinstance(scenes[0], str) and scenes[0].strip():
                return scenes[0].strip()
    return None


async def _resolve_recent_session_scene(
    conn: aiosqlite.Connection,
    session_id: str,
    valid_scenes: set[str],
) -> str | None:
    """Finds the latest valid ``act.scene`` from recent assistant messages in auto-background mode."""
    if not valid_scenes:
        return None
    try:
        recent = await crud.get_recent_messages(conn, session_id=session_id, limit=6)
    except Exception:
        return None
    for msg in reversed(recent):
        if getattr(msg, "role", None) != "assistant":
            continue
        lines = getattr(msg, "lines", None)
        if not lines:
            raw_lines = getattr(msg, "lines_json", None)
            if isinstance(raw_lines, str) and raw_lines.strip():
                try:
                    parsed_lines = json.loads(raw_lines)
                    if isinstance(parsed_lines, list):
                        lines = parsed_lines
                except (ValueError, TypeError):
                    lines = None
        if not isinstance(lines, list):
            continue
        for line in reversed(lines):
            act = line.get("act") if isinstance(line, dict) else getattr(line, "act", None)
            if isinstance(act, dict):
                scene = act.get("scene")
                if isinstance(scene, str) and scene.strip() in valid_scenes:
                    return scene.strip()
    return None


def _dir_file_names(path: str | os.PathLike[str]) -> tuple[str, ...]:
    with os.scandir(path) as entries:
        return tuple(sorted(entry.name for entry in entries if entry.is_file()))


def _portrait_menu_cache_key(portrait_dir: Path, outfit: str | None) -> tuple[Any, ...] | None:
    """Key on the folder, the outfit, each top-level manifest's name, mtime and size, and the file names
    present in each image folder (costume folders and layers/<canvas>); None if unreadable."""
    try:
        json_files: list[tuple[str, int, int]] = []
        image_dirs: list[tuple[str, tuple[str, ...]]] = []
        with os.scandir(portrait_dir) as entries:
            for entry in entries:
                if entry.name.lower().endswith(".json") and entry.is_file():
                    stat = entry.stat()
                    json_files.append((entry.name, stat.st_mtime_ns, stat.st_size))
                elif entry.is_dir():
                    if entry.name == "layers":
                        with os.scandir(entry.path) as canvases:
                            image_dirs.extend(
                                (f"layers/{canvas.name}", _dir_file_names(canvas.path))
                                for canvas in canvases if canvas.is_dir()
                            )
                    else:
                        image_dirs.append((entry.name, _dir_file_names(entry.path)))
    except OSError:
        return None
    json_files.sort()
    image_dirs.sort()
    return (os.fspath(portrait_dir), outfit, tuple(json_files), tuple(image_dirs))


def _build_acting_menu(character_name: str | None, outfit: str | None = None) -> dict | None:
    """Builds the acting menu from the active character's portrait pack, if any."""
    if not character_name:
        return None
    try:
        package = _cb_attr("get_character_manager", get_character_manager)().get_character(character_name)
        if package is None:
            return None
        portrait_dir = package.folder / "portrait"
        cache_key = _portrait_menu_cache_key(portrait_dir, outfit)
        cache = _cb_attr("_ACTING_MENU_CACHE", _ACTING_MENU_CACHE)
        if cache_key is not None:
            with _ACTING_MENU_CACHE_LOCK:
                if cache_key in cache:
                    return cache[cache_key]
        portrait = _cb_attr("load_portrait_manifest", load_portrait_manifest)(portrait_dir)
    except Exception as exc:
        logger.warning("Failed to build acting menu for %s: %s", character_name, exc)
        return None
    menu = _cb_attr("build_acting_menu", build_acting_menu)(portrait, outfit)
    if cache_key is not None:
        with _ACTING_MENU_CACHE_LOCK:
            if len(cache) >= _ACTING_MENU_CACHE_MAX and cache_key not in cache:
                cache.pop(next(iter(cache)), None)
            cache[cache_key] = menu
    return menu


def _load_available_scenes(character_name: str | None) -> list[Any]:
    """Returns installed backgrounds for the character's work (or library fallback), or [] when none exist."""
    try:
        settings = _cb_attr("get_settings", get_settings)()
        backgrounds_dir = getattr(settings, "backgrounds_dir", None)
        characters_dir = getattr(settings, "characters_dir", None)
        if not isinstance(backgrounds_dir, Path):
            return []
        work: str | None = None
        if character_name:
            package = _cb_attr("get_character_manager", get_character_manager)().get_character(character_name)
            manifest = getattr(package, "manifest", None)
            work = clean_character_work(getattr(manifest, "work", None))
        if work:
            pack = load_background_pack(backgrounds_dir, work, characters_dir)
            if pack is not None and pack.backgrounds:
                return list(pack.backgrounds)
        packs = load_background_packs(backgrounds_dir, characters_dir)
        return [bg for pack in packs for bg in pack.backgrounds]
    except Exception as exc:
        logger.warning("Failed to load available scenes for %s: %s", character_name, exc)
        return []
