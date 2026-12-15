"""
Context Builder Pipeline Step.
Constructs system prompts, character lore, memory RAG blocks, and conversational history
into model-ready ChatMessage lists.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
import aiosqlite

from galgame2voice.adapters.base import ChatMessage
from galgame2voice.config import get_settings as get_settings
from galgame2voice.database import crud
from galgame2voice.schemas.character_behavior import CharacterBehaviorConfig
from galgame2voice.services.chat_pipelines.acting_menu import (
    attach_scenes_to_menu,
    build_acting_menu as build_acting_menu,
)
from galgame2voice.services.chat_pipelines.context_story_events import (
    _ACTING_MENU_CACHE as _ACTING_MENU_CACHE,
    _build_acting_menu,
    _dir_file_names as _dir_file_names,
    _format_story_event_instruction,
    _load_available_scenes,
    _portrait_menu_cache_key as _portrait_menu_cache_key,
    _record_story_event_in_memory as _record_story_event_in_memory,
    _resolve_recent_session_scene,
    _resolve_session_scene_id,
    _sanitize_story_text as _sanitize_story_text,
    _select_story_event,
    _story_event_meta,
    clear_acting_menu_cache as clear_acting_menu_cache,
    clear_story_event_history as clear_story_event_history,
    extract_seen_story_event_ids as extract_seen_story_event_ids,
    record_story_event_seen as record_story_event_seen,
)
from galgame2voice.services.chat_pipelines.emotion_continuity import build_emotion_continuity_hint
from galgame2voice.services.chat_pipelines.reply_contract import (
    render_lines_contract,
    strip_old_format_block,
)
from galgame2voice.services.character_behavior import (
    GENERIC_DEFAULT_BEHAVIOR,
    resolve_character_behavior,
)
from galgame2voice.services.character_identity import identity_key, memory_owner_id
from galgame2voice.services.character_manager import get_character_manager
from galgame2voice.services.portrait_manifest import load_portrait_manifest as load_portrait_manifest
from galgame2voice.services.session_manager import render_system_template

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
    ):
        super().__init__(messages or [])
        self.menu: dict | None = menu
        self.story_event: dict[str, Any] | None = story_event
        self.behavior_config: CharacterBehaviorConfig | None = behavior_config
        self.pending_once_story_event: tuple[str, int, str] | None = pending_once_story_event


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
            top_k=5,
            conn=conn,
        )
        affection = await crud.get_or_create_character_affection(conn, user_id=user_id, character_id=profile_id)
        level_name = affection.level_name
        aff_info: dict[str, Any] = {
            "score": affection.affection_score,
            "level": affection.affection_level,
            "level_name": level_name,
            "emotion": affection.current_emotion,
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
        behavior_config = await asyncio.to_thread(resolve_character_behavior, char_name)
    # Fill in the persona before the reply contract joins it.
    system_prompt = render_system_template(strip_old_format_block(system_prompt), char_name)
    contract = render_lines_contract(menu)
    system_prompt = (
        f"{system_prompt.rstrip()}\n\n{PERSONA_FORMAT_OVERRIDE}\n{contract}" if system_prompt.strip() else contract
    )

    if max_history_override:
        max_history = max_history_override
    else:
        settings_raw = db_settings if db_settings is not None else await crud.get_settings_raw(conn)
        max_history = settings_raw.max_history_messages

    user_id = session.user_id if session and session.user_id else "default_user"
    profile_id = memory_owner_id(active_profile.id if active_profile else None)
    menu_scenes = set(menu.get("scenes") or ()) if isinstance(menu, dict) else set()
    recent_scene_id = None
    if not scene_id and menu_scenes:
        recent_scene_id = await _resolve_recent_session_scene(conn, session_id, menu_scenes)
    active_scene_id = _resolve_session_scene_id(
        session,
        menu,
        explicit_scene_id=scene_id,
        recent_scene_id=recent_scene_id,
    )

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

    raw_messages = await session_manager.build_chat_messages(
        session_id=session_id,
        user_prompt=user_prompt,
        character_name=char_name,
        custom_system_prompt=system_prompt,
        max_messages=max_history,
        memory_prompt_block=memory_block,
        conn=conn,
    )
    continuity_hint = build_emotion_continuity_hint(raw_messages)
    if continuity_hint and raw_messages and raw_messages[0].role == "system":
        raw_messages[0] = ChatMessage(
            role=raw_messages[0].role,
            content=f"{raw_messages[0].content.rstrip()}\n\n{continuity_hint}",
        )
    return BuiltContext(
        raw_messages,
        menu=menu,
        story_event=turn_meta.get("story_event"),
        behavior_config=behavior_config,
        pending_once_story_event=turn_meta.get("pending_once_story_event"),
    )
