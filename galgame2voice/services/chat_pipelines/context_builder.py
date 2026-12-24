"""
Context Builder Pipeline Step.
Constructs system prompts, character lore, memory RAG blocks, and conversational history
into model-ready ChatMessage lists.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any, Sequence
import aiosqlite

from galgame2voice.adapters.base import ChatMessage
from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.schemas.character_behavior import CharacterBehaviorConfig, StoryEventRule
from galgame2voice.schemas.character_manifest import clean_character_work
from galgame2voice.services.background_manifest import load_background_pack, load_background_packs
from galgame2voice.services.chat_pipelines.acting_menu import attach_scenes_to_menu, build_acting_menu, other_work_scenes
from galgame2voice.services.chat_pipelines.pose_changes import pose_rest
from galgame2voice.services.chat_pipelines.scene_moves import find_move_proposal, format_move_hint
from galgame2voice.services.chat_pipelines.emotion_continuity import build_emotion_continuity_hint
from galgame2voice.services.chat_pipelines.last_chat import build_last_chat_block
from galgame2voice.services.chat_pipelines.lore import build_lore_block
from galgame2voice.services.chat_pipelines.old_chat_lookup import build_old_chat_block
from galgame2voice.services.chat_pipelines.narration import build_narration_hint, wants_narration, without_narration
from galgame2voice.services.chat_pipelines.guest import LISTENING, build_guest_block, build_guest_moment_hint, is_guest_moment, load_guest
from galgame2voice.services.chat_pipelines.reply_length import build_reply_length_hint
from galgame2voice.services.chat_pipelines.reply_variety import without_repeats
from galgame2voice.services.chat_pipelines.silent_turn import build_silent_turn_hint
from galgame2voice.services.chat_pipelines.diary_recall import build_diary_block
from galgame2voice.services.chat_pipelines.due_plan import build_due_plan_hint
from galgame2voice.services.chat_pipelines.special_day import build_special_day_hint
from galgame2voice.services.chat_pipelines.story_clock import build_story_clock_hint, is_back_after_break, is_hours_ago, parse_said_at
from galgame2voice.services.chat_pipelines.player_action import build_player_action_hint
from galgame2voice.services.chat_pipelines.player_role import build_player_role_block
from galgame2voice.services.chat_pipelines.story_opening import build_story_opening_hint, get_story_opening
from galgame2voice.services.chat_pipelines.visit_memory import build_visit_block
from galgame2voice.services.chat_pipelines.voice_language import replay_for_voice, speaks_chinese
from galgame2voice.services.chat_pipelines.time_skip import build_time_skip_hint
from galgame2voice.services.chat_pipelines.weather import build_weather_hint
from galgame2voice.services.chat_pipelines.reply_contract import (
    render_lines_contract,
    strip_old_format_block,
)
from galgame2voice.services.builtin_characters import (
    BUILTIN_SHIORI_SCENE,
    get_builtin_portrait,
    is_builtin_profile,
)
from galgame2voice.services.character_behavior import (
    GENERIC_DEFAULT_BEHAVIOR,
    resolve_character_behavior,
    select_triggered_story_event,
)
from galgame2voice.services.character_identity import identity_key, memory_owner_id
from galgame2voice.services.character_manager import get_character_manager
from galgame2voice.services.session_manager import render_system_template
from galgame2voice.services.portrait_layer_offsets import _is_link, validate_portrait_root
from galgame2voice.services.portrait_manifest import load_portrait_manifest

logger = logging.getLogger(__name__)

# A persona may carry its own reply format; the lines contract appended after it is the one to follow.
PERSONA_FORMAT_OVERRIDE = "以下回复格式取代上文人设中任何输出格式要求，只按以下格式输出。"


class BuiltContext(list):
    """Message history list carrying the resolved turn acting menu, behavior config, and story event."""

    def __init__(
        self,
        messages: list[ChatMessage] | None = None,
        menu: dict | None = None,
        story_event: dict[str, Any] | None = None,
        behavior_config: CharacterBehaviorConfig | None = None,
        pending_once_story_event: tuple[str, int, str] | None = None,
        full_rows: int = 10,
        guest: Any | None = None,
    ):
        super().__init__(messages or [])
        self.menu: dict | None = menu
        self.story_event: dict[str, Any] | None = story_event
        self.behavior_config: CharacterBehaviorConfig | None = behavior_config
        self.pending_once_story_event: tuple[str, int, str] | None = pending_once_story_event
        # How many of the newest messages the model gets in full.
        self.full_rows = full_rows
        # The profile of a second character in this chat (see guest.py).
        self.guest = guest


async def _resolve_context_voice_profile(
    conn: aiosqlite.Connection,
    session: Any | None,
    character_name: str | None,
    active_profile: Any | None = None,
) -> Any | None:
    """Resolves target voice profile for context building: explicit -> session -> character_name -> global active."""
    if active_profile is not None:
        return active_profile
    target_profile_id = session.voice_profile_id if session else None
    if target_profile_id is not None:
        active_profile = await crud.get_voice_profile(conn, int(target_profile_id))
    if active_profile is None and character_name:
        active_profile = await crud.get_voice_profile_by_name(conn, character_name)
    if active_profile is None:
        active_profile = await crud.get_active_voice_profile(conn)
    return active_profile


_ACTING_MENU_CACHE: dict[tuple[Any, ...], dict | None] = {}
_ACTING_MENU_CACHE_LOCK = threading.Lock()
_ACTING_MENU_CACHE_MAX = 256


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
_RECALLED_MEMORIES = 12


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


def _stored_background(session: Any | None) -> str:
    """The session's advBackground: '' for auto, 'none' for the plain sky, else a background key."""
    raw_settings = getattr(session, "settings_json", None) if session is not None else None
    if isinstance(raw_settings, str) and raw_settings.strip():
        try:
            parsed = json.loads(raw_settings)
        except (ValueError, TypeError):
            return ""
        bg = parsed.get("advBackground") if isinstance(parsed, dict) else None
        if isinstance(bg, str):
            cleaned = bg.strip()
            return "none" if cleaned.lower() == "none" else cleaned
    return ""


def _resolve_session_scene_id(
    session: Any | None,
    menu: dict[str, Any] | None,
    explicit_scene_id: str | None = None,
    recent_scene_id: str | None = None,
) -> str | None:
    """Resolves active scene ID from explicit override, session advBackground, recent act.scene, or default scene."""
    if isinstance(explicit_scene_id, str) and explicit_scene_id.strip():
        return explicit_scene_id.strip()

    stored = _stored_background(session)
    if stored == "none":
        return None
    # The menu only still lists scenes when the stage is in auto mode, which includes a chosen
    # background that is no longer installed.
    if isinstance(menu, dict) and menu.get("scenes"):
        return recent_scene_id or menu.get("default_scene")
    return stored or None


async def _resolve_recent_session_scene(
    conn: aiosqlite.Connection,
    session_id: str,
    valid_scenes: set[str],
) -> tuple[str | None, str | None]:
    """The session's latest ``act.scene`` or pictureless ``act.place``, however long ago: ``(scene, place)``."""
    if not valid_scenes:
        return None, None
    try:
        recent = await crud.list_recent_scene_lines(conn, session_id)
    except Exception as exc:
        logger.warning("Failed to read the last scene of session %s: %s", session_id, exc)
        return None, None
    for lines in recent:
        for line in reversed(lines):
            scene, place = line["act"].get("scene"), line["act"].get("place")
            if isinstance(scene, str) and scene in valid_scenes:
                return scene, None
            if isinstance(place, str) and place:
                return None, place
    return None, None


def _format_current_place(name: str, *, can_move: bool) -> str:
    hint = f"【当前地点】你和玩家现在在「{name}」，说话和动作要符合这个地方。"
    if can_move:
        hint += "没有离开就一直在这里；真的去别处时才写新的 scene。"
    return hint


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
        package = get_character_manager().get_character(character_name)
        if package is None:
            return None
        portrait_dir = package.folder / "portrait"
        if _is_link(package.folder) or _is_link(portrait_dir) or portrait_dir.exists():
            if validate_portrait_root(portrait_dir, package_root=package.folder, require_exists=False) is None:
                return None
        cache_key = _portrait_menu_cache_key(portrait_dir, outfit)
        if cache_key is not None:
            with _ACTING_MENU_CACHE_LOCK:
                if cache_key in _ACTING_MENU_CACHE:
                    return _ACTING_MENU_CACHE[cache_key]
        portrait = load_portrait_manifest(portrait_dir)
    except Exception as exc:
        logger.warning("Failed to build acting menu for %s: %s", character_name, exc)
        return None
    menu = build_acting_menu(portrait, outfit)
    if cache_key is not None:
        with _ACTING_MENU_CACHE_LOCK:
            if len(_ACTING_MENU_CACHE) >= _ACTING_MENU_CACHE_MAX and cache_key not in _ACTING_MENU_CACHE:
                _ACTING_MENU_CACHE.pop(next(iter(_ACTING_MENU_CACHE)), None)
            _ACTING_MENU_CACHE[cache_key] = menu
    return menu


def _load_available_scenes(character_name: str | None) -> list[Any]:
    """Returns installed backgrounds for the character's work (or library fallback), or [] when none exist."""
    try:
        settings = get_settings()
        backgrounds_dir = getattr(settings, "backgrounds_dir", None)
        characters_dir = getattr(settings, "characters_dir", None)
        if not isinstance(backgrounds_dir, Path):
            return []
        work: str | None = None
        if character_name:
            package = get_character_manager().get_character(character_name)
            manifest = getattr(package, "manifest", None)
            work = clean_character_work(getattr(manifest, "work", None))
        if work:
            pack = load_background_pack(backgrounds_dir, work, characters_dir)
            if pack is not None and pack.backgrounds:
                # The stage opens on the pack's default, so it leads the list and is never cut.
                return sorted(pack.backgrounds, key=lambda bg: bg.key != pack.default_key)
        packs = load_background_packs(backgrounds_dir, characters_dir)
        return [bg for pack in packs for bg in pack.backgrounds]
    except Exception as exc:
        logger.warning("Failed to load available scenes for %s: %s", character_name, exc)
        return []


def with_bundled_scene(menu: dict | None) -> dict | None:
    """With no artwork installed the stage shows the bundled background behind any character."""
    menu = attach_scenes_to_menu(menu, [BUILTIN_SHIORI_SCENE])
    return {**menu, "default_scene": BUILTIN_SHIORI_SCENE[0]} if menu is not None else None


def _own_default_scene(character_name: str, scenes: list[Any]) -> str | None:
    """The scene the stage opens on: the first one of the character's own work, else None (plain sky)."""
    try:
        package = get_character_manager().get_character(character_name)
    except Exception:
        return None
    work = clean_character_work(getattr(getattr(package, "manifest", None), "work", None))
    first = scenes[0] if scenes else None
    return first.key if work and getattr(first, "work", None) == work else None


def _load_other_scenes(menu: dict[str, Any]) -> dict[str, str]:
    """Places of every installed work beyond the ones on the menu, by key."""
    try:
        settings = get_settings()
        packs = load_background_packs(settings.backgrounds_dir, settings.characters_dir)
    except Exception as exc:
        logger.warning("Failed to load other works' scenes: %s", exc)
        return {}
    return other_work_scenes((bg for pack in packs for bg in pack.backgrounds), menu["scenes"])


def _pinned_scene_name(key: str) -> str | None:
    """The name of a background the player chose by hand, or None once it is no longer installed."""
    work, _, bg_id = key.partition("/")
    if key == BUILTIN_SHIORI_SCENE[0]:
        return BUILTIN_SHIORI_SCENE[1]
    settings = get_settings()
    pack = load_background_pack(settings.backgrounds_dir, work, settings.characters_dir)
    return next((bg.name for bg in pack.backgrounds if bg.id == bg_id), None) if pack else None


def _alias_package_name(character_name: str) -> str | None:
    """The package's own name when ``character_name`` reaches a package only by its alias or id."""
    try:
        package = get_character_manager().get_character(character_name)
    except Exception:
        return None
    own_name = getattr(getattr(package, "manifest", None), "name", None)
    if not isinstance(own_name, str) or identity_key(own_name) == identity_key(character_name):
        return None
    return own_name


async def _is_lookalike_voice(conn: aiosqlite.Connection, character_name: str, active_profile: Any | None) -> bool:
    """A voice named after a package's alias while a profile carries the package's own name is a separate
    voice the player made: like its portrait (_resolve_character_portrait), it gets no package acting menu."""
    profile_name = getattr(active_profile, "name", None)
    if not isinstance(profile_name, str) or identity_key(profile_name) != identity_key(character_name):
        return False
    own_name = await asyncio.to_thread(_alias_package_name, character_name)
    if own_name is None:
        return False
    own_key = identity_key(own_name)
    return any(identity_key(row.name) == own_key for row in await crud.list_voice_profiles(conn))


async def _build_memory_prompt_block(
    memory_service: Any,
    user_id: str,
    profile_id: int,
    user_prompt: str,
    conn: aiosqlite.Connection,
    *,
    behavior_config: CharacterBehaviorConfig | None = None,
    scene_id: str | None = None,
    turn_meta: dict[str, Any] | None = None,
) -> str | None:
    """Retrieves relevant memory facts, character affection, behavior stage/milestones, and story events.

    When ``turn_meta`` is given, an injected story event's metadata is stored under ``"story_event"``.
    """
    if memory_service is None:
        return None
    try:
        recalled_memories = await memory_service.retrieve_relevant_memories(
            user_id=user_id,
            character_id=profile_id,
            prompt=user_prompt,
            top_k=_RECALLED_MEMORIES,
            conn=conn,
        )
        affection = await crud.get_or_create_character_affection(conn, user_id=user_id, character_id=profile_id)
        level_name = affection.level_name
        aff_info: dict[str, Any] = {
            "score": affection.affection_score,
            "level": affection.affection_level,
            "level_name": level_name,
            # The mood of a reply hours ago, in this chat or another, is not today's.
            "emotion": "normal" if is_hours_ago(parse_said_at(affection.updated_at)) else affection.current_emotion,
            "nickname": affection.custom_nickname,
        }
        if behavior_config is not None:
            custom_stage = behavior_config.resolve_stage(affection.affection_score)
            if custom_stage is not None:
                aff_info["level_name"] = custom_stage.display_name
                aff_info["stage_guidance"] = custom_stage.prompt_guidance

            milestone_hints: list[str] = []
            for ms in behavior_config.unlocked_milestones(
                affection.affection_level,
                affection.affection_score,
                affection.unlocked_dialogues,
            ):
                if ms.prompt_unlock:
                    label = f"（{ms.title}）" if ms.title else ""
                    milestone_hints.append(f"{label}{ms.prompt_unlock}")
            if milestone_hints:
                aff_info["unlocked_milestones"] = milestone_hints

            if isinstance(user_prompt, str) and user_prompt and behavior_config.easter_eggs:
                prompt_lower = user_prompt[:4000].lower()
                for egg in behavior_config.easter_eggs:
                    if (
                        egg.is_eligible(affection.affection_level, affection.affection_score)
                        and egg.matches_text(prompt_lower)
                    ):
                        hint_parts = [p for p in (egg.reaction_hint, egg.unlock_note) if p]
                        if hint_parts:
                            title_prefix = f"（{egg.title}）" if egg.title else ""
                            aff_info["easter_egg_hint"] = f"{title_prefix}{'；'.join(hint_parts)}"
                        break

        block = memory_service.format_memory_prompt_block(recalled_memories, aff_info)
        story_event_line = ""
        if behavior_config is not None and behavior_config.story_events:
            triggered_story = _select_story_event(
                behavior_config,
                user_id=user_id,
                profile_id=profile_id,
                level=affection.affection_level,
                user_message=user_prompt,
                scene_id=scene_id,
                persisted_unlocked=affection.unlocked_dialogues,
            )
            if triggered_story is not None:
                story_event_line = _format_story_event_instruction(triggered_story)
                if story_event_line and turn_meta is not None:
                    turn_meta["story_event"] = _story_event_meta(triggered_story)
                    if triggered_story.once:
                        turn_meta["pending_once_story_event"] = (user_id, profile_id, triggered_story.id)
        if story_event_line:
            return f"{block}\n\n{story_event_line}" if block else story_event_line
        return block
    except Exception as e:
        logger.warning("Failed to retrieve memories for prompt injection: %s", e)
        return None


async def build_chat_context(
    conn: aiosqlite.Connection,
    session_id: str,
    user_prompt: str,
    session_manager: Any,
    memory_service: Any,
    character_name: str | None = None,
    system_prompt_override: str | None = None,
    max_history_override: int | None = None,
    active_profile: Any | None = None,
    session: Any | None = None,
    reply_format: str = "lines",
    outfit: str | None = None,
    db_settings: Any | None = None,
    scene_id: str | None = None,
    recall_earlier: bool = False,
    utc_offset_minutes: int | None = None,
) -> BuiltContext:
    """
    Builds the complete message history and prompt context for LLM execution:
    1. Resolves session and character voice profile.
    2. Resolves effective system prompt (override -> profile template -> default).
    3. Retrieves relevant long-term memory facts and affection status.
    4. Truncates dialogue history within the configured window.
    """
    if session is None:
        session = await crud.get_session(conn, session_id)

    active_profile = await _resolve_context_voice_profile(
        conn, session, character_name, active_profile=active_profile
    )

    # 人设提示词只有一个权威源：角色包 manifest.json（DB voice_profiles 是它的镜像）。
    # 会话级 custom_system_prompt 已废弃：它让同一角色在不同会话里说不同人设，
    # 而且设置面板不再展示它，留着只会造成看不见的设定分叉。
    if system_prompt_override and system_prompt_override.strip():
        system_prompt = system_prompt_override.strip()
    else:
        system_prompt = (
            active_profile.system_prompt
            if active_profile and active_profile.system_prompt
            else session_manager.DEFAULT_SYSTEM_TEMPLATE
        )

    char_name = character_name or (active_profile.name if active_profile else "Character")
    unbound_generic = active_profile is None and not (character_name and character_name.strip())

    if is_builtin_profile(active_profile):
        menu = build_acting_menu(get_builtin_portrait(active_profile), outfit)
        scenes = await asyncio.to_thread(_load_available_scenes, None)
        menu = attach_scenes_to_menu(menu, [BUILTIN_SHIORI_SCENE, *scenes])
        if menu is not None:
            menu["default_scene"] = BUILTIN_SHIORI_SCENE[0]
        behavior_config = GENERIC_DEFAULT_BEHAVIOR
    else:
        is_lookalike = await _is_lookalike_voice(conn, char_name, active_profile)
        if is_lookalike:
            scenes = await asyncio.to_thread(_load_available_scenes, None)
            menu = attach_scenes_to_menu(None, scenes)
            behavior_config = GENERIC_DEFAULT_BEHAVIOR
        elif unbound_generic:
            menu = await asyncio.to_thread(_build_acting_menu, None, outfit)
            scenes = await asyncio.to_thread(_load_available_scenes, None)
            menu = attach_scenes_to_menu(menu, scenes)
            behavior_config = GENERIC_DEFAULT_BEHAVIOR
        else:
            menu = await asyncio.to_thread(_build_acting_menu, char_name, outfit)
            scenes = await asyncio.to_thread(_load_available_scenes, char_name)
            menu = attach_scenes_to_menu(menu, scenes)
            default_scene = await asyncio.to_thread(_own_default_scene, char_name, scenes)
            if menu is not None and default_scene:
                menu = {**menu, "default_scene": default_scene}
            behavior_config = await asyncio.to_thread(resolve_character_behavior, char_name)
        if not scenes:
            menu = with_bundled_scene(menu)
    # A background the player chose by hand stays put, so the character is not offered other places.
    pinned_scene = _stored_background(session)
    pinned_name = None
    if "/" in pinned_scene:
        pinned_name = await asyncio.to_thread(_pinned_scene_name, pinned_scene)
    if menu is not None and (pinned_name or pinned_scene == "none"):
        menu = {key: value for key, value in menu.items() if key not in ("scenes", "scene_names", "default_scene")}
    if menu is not None and menu.get("scenes"):
        menu = {**menu, "other_scenes": await asyncio.to_thread(_load_other_scenes, menu)}
    # Fill in the persona before the reply contract joins it.
    system_prompt = render_system_template(strip_old_format_block(system_prompt), char_name)
    system_prompt = "\n\n".join(filter(None, [system_prompt.rstrip(), build_player_role_block(active_profile, session)]))
    chinese_voice = speaks_chinese(active_profile)
    contract = render_lines_contract(menu, chinese_voice=chinese_voice)
    system_prompt = (
        f"{system_prompt.rstrip()}\n\n{PERSONA_FORMAT_OVERRIDE}\n{contract}" if system_prompt.strip() else contract
    )

    guest = await load_guest(conn, session, active_profile)
    if guest is not None:
        system_prompt = f"{system_prompt.rstrip()}\n\n{build_guest_block(guest, char_name)}"

    if max_history_override:
        max_history = max_history_override
    else:
        settings_raw = db_settings if db_settings is not None else await crud.get_settings_raw(conn)
        max_history = settings_raw.max_history_messages

    user_id = session.user_id if session and session.user_id else "default_user"
    profile_id = memory_owner_id(active_profile.id if active_profile else None)
    menu_scenes = {*(menu.get("scenes") or ()), *(menu.get("other_scenes") or ())} if isinstance(menu, dict) else set()
    recent_scene_id = recent_place = None
    if not scene_id and menu_scenes:
        recent_scene_id, recent_place = await _resolve_recent_session_scene(conn, session_id, menu_scenes)
    active_scene_id = _resolve_session_scene_id(
        session,
        menu,
        explicit_scene_id=scene_id,
        recent_scene_id=recent_scene_id,
    )
    if recent_place:
        active_scene_id = None

    turn_meta: dict[str, Any] = {}
    memory_block = await _build_memory_prompt_block(
        memory_service=memory_service,
        user_id=user_id,
        profile_id=profile_id,
        user_prompt=user_prompt,
        conn=conn,
        behavior_config=behavior_config,
        scene_id=active_scene_id,
        turn_meta=turn_meta,
    )
    if memory_service is None and behavior_config.story_events:
        try:
            affection = await crud.get_character_affection(conn, user_id=user_id, character_id=profile_id)
            aff_level = affection.affection_level if affection is not None else 1
            persisted_unlocked = affection.unlocked_dialogues if affection is not None else ()
            triggered_story = _select_story_event(
                behavior_config,
                user_id=user_id,
                profile_id=profile_id,
                level=aff_level,
                user_message=user_prompt,
                scene_id=active_scene_id,
                persisted_unlocked=persisted_unlocked,
            )
            if triggered_story is not None:
                story_line = _format_story_event_instruction(triggered_story)
                if story_line:
                    memory_block = story_line
                    turn_meta["story_event"] = _story_event_meta(triggered_story)
                    if triggered_story.once:
                        turn_meta["pending_once_story_event"] = (user_id, profile_id, triggered_story.id)
        except Exception as exc:
            logger.warning("Failed to evaluate story events without memory service: %s", exc)

    if recall_earlier and active_profile is not None:
        last_chat = await build_last_chat_block(
            conn, session_id, active_profile.id, char_name, session_manager.estimate_tokens, utc_offset_minutes
        )
        memory_block = "\n\n".join(filter(None, [last_chat, memory_block]))

    raw_messages = await session_manager.build_chat_messages(
        session_id=session_id,
        user_prompt=user_prompt,
        character_name=char_name,
        custom_system_prompt=system_prompt,
        max_messages=max_history,
        memory_prompt_block=memory_block,
        conn=conn,
        recall_earlier=recall_earlier,
    )
    place_name = pinned_name or recent_place
    if place_name is None and active_scene_id and isinstance(menu, dict):
        place_name = {**(menu.get("other_scenes") or {}), **(menu.get("scene_names") or {})}.get(active_scene_id)
    current = recent_place or active_scene_id
    history = [m for m in raw_messages[:-1] if m.role != "system"]
    proposal = find_move_proposal(user_prompt, history, menu, current=current)
    if proposal and menu is not None:
        menu = {**menu, "move_proposal": proposal, "current_scene": current}
    if menu is not None and len(menu.get("poses") or ()) >= 2:
        menu = {**menu, "pose_rest": pose_rest(history)}
    old_chat = own_diary = visit = None
    if recall_earlier and active_profile is not None:
        old_chat = await build_old_chat_block(
            conn, session_id, active_profile.id, char_name, user_prompt,
            shown_rows=max_history, shown_text=raw_messages[0].content, utc_offset_minutes=utc_offset_minutes,
        )
        visit = await build_visit_block(conn, session_id, active_profile.id, char_name, user_prompt, utc_offset_minutes)
        # Also the message before, so that a follow-up such as 「真的吗」 still has it.
        said = [m.content for m in history if m.role == "user"][-1:] + [user_prompt]
        own_diary = await build_diary_block(conn, session, active_profile.id, said, utc_offset_minutes)
    # Pages say what time it is for the player; other callers have no use for the look-up.
    back_after_break = (utc_offset_minutes is not None or "…" in user_prompt) and await is_back_after_break(
        conn, session_id, user_prompt)
    beginning = not any(m.role == "assistant" for m in history)
    can_name_place = bool(menu and menu.get("scenes")) and pinned_name is None
    guest_moment = build_guest_moment_hint(history, user_prompt, guest, char_name)
    hints = [
        build_story_opening_hint(
            session, beginning=beginning, can_name_place=can_name_place,
            written=behavior_config.openings),
        build_lore_block(behavior_config.lore, [*(m.content for m in history), user_prompt]),
        old_chat,
        visit,
        own_diary,
        await build_story_clock_hint(conn, session_id, session, user_prompt, utc_offset_minutes),
        await build_special_day_hint(conn, session_id, user_id, profile_id, utc_offset_minutes),
        await build_due_plan_hint(conn, session_id, user_id, profile_id, utc_offset_minutes),
        _format_current_place(place_name, can_move=pinned_name is None) if place_name else None,
        build_weather_hint(session),
        build_emotion_continuity_hint(raw_messages, after_break=back_after_break),
        format_move_hint(proposal) if proposal else None,
        build_silent_turn_hint(
            user_prompt,
            opening=beginning,
            staged=bool(get_story_opening(session)),
            returning="…" in user_prompt and back_after_break,
        ),
        build_player_action_hint(user_prompt),
        guest_moment,
        None if is_guest_moment(user_prompt, guest_moment) else build_time_skip_hint(user_prompt, can_name_place=can_name_place),
        build_narration_hint(session, char_name, chinese_voice=speaks_chinese(active_profile)),
        None if guest is not None and user_prompt.strip() == LISTENING else build_reply_length_hint(session),
    ]
    for hint in filter(None, hints):
        if raw_messages and raw_messages[0].role == "system":
            raw_messages[0] = ChatMessage(
                role=raw_messages[0].role,
                content=f"{raw_messages[0].content.rstrip()}\n\n{hint}",
            )
    # The persona and the reply format come first and are the same every turn; the notes after them are not.
    if raw_messages and raw_messages[0].role == "system" and raw_messages[0].content.startswith(system_prompt):
        raw_messages[0].stable_chars = len(system_prompt)
    replayed = without_repeats(raw_messages if wants_narration(session) else without_narration(raw_messages))
    return BuiltContext(
        replay_for_voice(replayed, chinese_voice=chinese_voice),
        menu=menu,
        story_event=turn_meta.get("story_event"),
        behavior_config=behavior_config,
        pending_once_story_event=turn_meta.get("pending_once_story_event"),
        full_rows=max_history,
        guest=guest,
    )
