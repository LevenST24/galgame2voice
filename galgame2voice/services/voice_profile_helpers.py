"""Stateless voice profile resolution, identity, and warmup helpers."""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any, Awaitable, Callable

from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileInDB, VoiceProfileResponse
from galgame2voice.database.session import get_db
from galgame2voice.services.voice_state import VoiceProfileRemoved
from galgame2voice.utils.async_tasks import await_protected

logger = logging.getLogger("galgame2voice.services.voice_profile_helpers")

WARMUP_PROBE_TEXT = "はい。"


def resolve_profile_field(p: Any, name: str, alias: str | None = None) -> Any:
    """Resolves profile field with attribute, fallback alias, and dict key lookups."""
    p_dict = p if isinstance(p, dict) else None
    val = getattr(p, name, None) or (p_dict.get(name) if p_dict else None)
    if not val and alias:
        val = getattr(p, alias, None) or (p_dict.get(alias) if p_dict else None)
    return val


def extract_profile_identity(p: Any) -> tuple[Any, ...]:
    """Extracts (id, weights, reference, prompt text, prompt language, text language)."""
    return (
        resolve_profile_field(p, "id"),
        resolve_profile_field(p, "gpt_weights_path"),
        resolve_profile_field(p, "sovits_weights_path"),
        resolve_profile_field(p, "ref_audio_path", "refer_audio_path"),
        resolve_profile_field(p, "prompt_text", "refer_text"),
        resolve_profile_field(p, "prompt_lang", "refer_language"),
        resolve_profile_field(p, "text_lang", "text_language"),
    )


def stored_profile_id(profile_obj: Any) -> int | None:
    """Database voice rows are the only targets a concurrent delete can remove."""
    if isinstance(profile_obj, (VoiceProfileResponse, VoiceProfileInDB)):
        profile_id = profile_obj.id
        if isinstance(profile_id, int) and profile_id >= 1:
            return profile_id
    return None


def extract_profile_id(profile_obj: Any) -> int | None:
    """Extracts a truthy profile ID from an object or dict."""
    if hasattr(profile_obj, "id") and profile_obj.id is not None:
        return profile_obj.id
    if isinstance(profile_obj, dict) and "id" in profile_obj:
        return profile_obj["id"]
    return None


def resolve_active_options(options: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize legacy selection; TtsService resolves the actual snapshot."""
    opts = dict(options or {})
    legacy_id = opts.pop("profile_id", None)
    if opts.get("voice_profile_id") is None and legacy_id is not None:
        opts["voice_profile_id"] = legacy_id
    return opts


def normalize_warmup_target(
    profile_or_id: int | str | VoiceProfileResponse | VoiceProfileInDB | dict[str, Any] | Any | None,
) -> tuple[int | None, str, Any | None] | None:
    """Normalizes warmup target into (profile_id, dedup_key, explicit_target), or None if invalid."""
    if profile_or_id is None:
        return None, "__active__", None
    if isinstance(profile_or_id, bool):
        return None
    if isinstance(profile_or_id, int):
        if profile_or_id < 1:
            return None
        return profile_or_id, f"id:{profile_or_id}", profile_or_id
    if isinstance(profile_or_id, str):
        cleaned = profile_or_id.strip()
        if not cleaned:
            return None
        if cleaned.isdigit():
            pid = int(cleaned)
            if pid < 1:
                return None
            return pid, f"id:{pid}", pid
        return None, f"name:{cleaned.casefold()}", cleaned
    pid = resolve_profile_field(profile_or_id, "id")
    if isinstance(pid, int) and not isinstance(pid, bool) and pid >= 1:
        return pid, f"id:{pid}", profile_or_id
    name = resolve_profile_field(profile_or_id, "name")
    if isinstance(name, str) and name.strip():
        return None, f"name:{name.strip().casefold()}", profile_or_id
    return None, f"obj:{id(profile_or_id)}", profile_or_id


def is_profile_already_warmed(
    *,
    last_identity: tuple[Any, ...] | None,
    last_revision: tuple[Any, Any] | None,
    client: Any,
    current_revision: tuple[Any, Any],
    active_profile: Any,
    target_pid: int | None,
    explicit_target: Any,
) -> bool:
    """Non-blocking in-memory check whether the requested profile is already loaded and warmed."""
    if last_identity is None or last_revision is None:
        return False
    if client is None or getattr(client, "_model_state_uncertain", False):
        return False
    if current_revision != last_revision:
        return False
    if active_profile is None or extract_profile_identity(active_profile) != last_identity:
        return False
    if explicit_target is None:
        return True
    if isinstance(explicit_target, int):
        return resolve_profile_field(active_profile, "id") == target_pid
    if isinstance(explicit_target, str):
        active_name = str(resolve_profile_field(active_profile, "name") or "").strip().casefold()
        return bool(active_name) and active_name == explicit_target.strip().casefold()
    return extract_profile_identity(explicit_target) == last_identity


def is_active_profile_match(
    active_prof: Any,
    profile: Any,
    client: Any,
    force: bool = False,
) -> bool:
    """Check if the given profile matches the currently active voice profile."""
    if force or not active_prof or not profile:
        return False
    if extract_profile_identity(active_prof) != extract_profile_identity(profile):
        return False
    if not client.models_unchanged():
        return False
    from galgame2voice.services.audio_identity import SourceFile

    for field, current in (
        ("gpt_weights_path", client.current_gpt_weights),
        ("sovits_weights_path", client.current_sovits_weights),
    ):
        expected = resolve_profile_field(profile, field)
        if (
            isinstance(current, str)
            and current
            and isinstance(expected, str)
            and expected
            and SourceFile.capture(current).path != SourceFile.capture(expected).path
        ):
            return False
    return True


async def resolve_switch_target(
    target: int | str | VoiceProfileResponse | VoiceProfileInDB | dict[str, Any] | Any,
    db_path: str,
) -> Any | None:
    """Resolves target identifier into a DB voice profile model or object."""
    if isinstance(target, int) or (isinstance(target, str) and target.isdigit()):
        profile_id = int(target)
        async with get_db(db_path) as conn:
            db_profile = await crud.get_voice_profile(conn, profile_id)
            if not db_profile:
                logger.error("Voice profile ID %d not found in database", profile_id)
                return None
            return db_profile

    if isinstance(target, str):
        async with get_db(db_path) as conn:
            db_profile = await crud.get_voice_profile_by_name(conn, target)
            if db_profile:
                return db_profile
            logger.warning("Voice profile name '%s' not found in database", target)
            logger.error("Cannot switch voice profile: unresolved string target '%s'", target)
            return None

    return target


async def restore_loaded_profile(
    client: Any,
    previous: Any,
    removed_id: int,
    catalog_get_profile: Callable[[int], Awaitable[VoiceProfileResponse | None]],
) -> None:
    """Put the engine back on the voice it had before a removed profile was loaded."""
    previous_id = resolve_profile_field(previous, "id")
    if previous is not None and previous_id != removed_id:
        prev_stored_id = stored_profile_id(previous)
        if prev_stored_id is None or await catalog_get_profile(prev_stored_id) is not None:
            if await client.switch_voice_profile(previous, force=True):
                return
    if resolve_profile_field(client.active_profile, "id") == removed_id:
        client.active_profile = None


async def resolve_warmup_target(
    *,
    profile_id: int | None,
    explicit_target: Any,
    db_path: str,
    get_active_profile: Callable[[], Any],
    clear_active_profile: Callable[[], None],
    catalog_get_profile: Callable[[int], Awaitable[VoiceProfileResponse | None]],
    catalog_get_active_profile: Callable[[], Awaitable[VoiceProfileResponse | None]],
) -> Any | None:
    """Resolves and verifies the profile targeted by warm-up without resurrecting deleted rows."""
    if explicit_target is not None:
        if isinstance(explicit_target, int):
            return await catalog_get_profile(explicit_target)
        if isinstance(explicit_target, str):
            async with get_db(db_path) as conn:
                return await crud.get_voice_profile_by_name(conn, explicit_target)
        stored_id = stored_profile_id(explicit_target)
        if stored_id is not None:
            verified = await catalog_get_profile(stored_id)
            if verified is None:
                if resolve_profile_field(get_active_profile(), "id") == stored_id:
                    clear_active_profile()
                return None
            return verified
        return explicit_target

    if profile_id is not None:
        verified = await catalog_get_profile(profile_id)
        if verified is None:
            if resolve_profile_field(get_active_profile(), "id") == profile_id:
                clear_active_profile()
            return None
        return verified

    profile = get_active_profile() or await catalog_get_active_profile()
    if not profile:
        return None
    pid = stored_profile_id(profile)
    if pid is not None:
        verified = await catalog_get_profile(pid)
        if verified is None:
            if resolve_profile_field(get_active_profile(), "id") == pid:
                clear_active_profile()
            return None
        return verified
    return profile


async def check_warmup_engine_ready(client: Any) -> bool:
    """Checks whether the GPT-SoVITS engine is configured and reachable for warm-up."""
    if (
        getattr(client, "server", None) is None
        and hasattr(client, "base_url")
        and not str(getattr(client, "base_url", "") or "").strip()
    ):
        logger.debug("Warm-up skipped: GPT-SoVITS endpoint is unconfigured.")
        return False

    try:
        health = await asyncio.wait_for(client.check_health(), timeout=2.0)
        if not health.get("connected"):
            logger.debug("Warm-up skipped: GPT-SoVITS engine is offline.")
            return False
    except Exception:
        logger.debug("Warm-up skipped: GPT-SoVITS engine unreachable.")
        return False
    return True


async def run_profile_warmup(
    manager: Any,
    profile_id: int | None = None,
    *,
    _target: Any = None,
    _generation: int | None = None,
) -> bool:
    """Executes the low-priority profile warm-up flow for a VoiceManager instance."""
    profile = None
    current_task = asyncio.current_task()
    manager._register_warmup_task(profile_id, current_task)
    try:
        if manager._is_stale_warmup(_generation):
            return False

        profile = await manager._resolve_warmup_target(profile_id, _target)
        if not profile:
            logger.debug("Warm-up skipped: target voice profile unavailable.")
            return False

        initial_target_id = profile_id if profile_id is not None else stored_profile_id(profile)
        manager._register_warmup_task(initial_target_id, current_task)

        if manager._is_stale_warmup(_generation):
            return False

        if not await check_warmup_engine_ready(manager.client):
            return False

        if manager._is_stale_warmup(_generation):
            return False

        async def prepare_and_probe() -> bool:
            nonlocal profile
            if manager._is_stale_warmup(_generation):
                return False
            async with manager.switch_lock:
                if manager._is_stale_warmup(_generation):
                    return False

                profile = await manager._resolve_warmup_target(profile_id, _target)
                if not profile:
                    return False

                pid = stored_profile_id(profile)
                if pid is not None:
                    manager._register_warmup_task(pid, current_task)

                already_active = await asyncio.to_thread(manager.is_active_profile, profile)
                already_loaded = (
                    already_active
                    and bool(getattr(manager.client, "current_gpt_weights", None))
                    and bool(getattr(manager.client, "current_sovits_weights", None))
                    and bool(getattr(manager.client, "current_refer_audio", None))
                )
                if not already_active:
                    await asyncio.to_thread(manager._check_switch_memory_guard, False)

                if manager._is_stale_warmup(_generation):
                    return False

                previous = manager.client.active_profile
                if not already_loaded:
                    try:
                        if pid is not None:
                            manager._switching_profile_id = pid
                        switched = await manager.client.switch_voice_profile(profile, force=False)
                        if switched and pid is not None:
                            async def verify_after_load() -> bool:
                                if await manager._catalog_get_profile(pid) is None:
                                    await manager._restore_loaded_profile(previous, pid)
                                    return False
                                return True

                            if not await await_protected(verify_after_load()):
                                logger.debug(
                                    "Warm-up aborted after load: profile %d was deleted.", pid
                                )
                                return False
                    finally:
                        if pid is not None and manager._switching_profile_id == pid:
                            manager._switching_profile_id = None

                    if not switched:
                        logger.debug(
                            "Warm-up model load failed for '%s'.",
                            getattr(profile, "name", "unknown"),
                        )
                        return False

                if manager._is_stale_warmup(_generation):
                    return False

                opts = await manager._resolve_active_options({
                    "voice_profile_id": getattr(profile, "id", None),
                    "ref_audio_path": getattr(profile, "ref_audio_path", ""),
                    "prompt_text": getattr(profile, "prompt_text", ""),
                    "prompt_lang": getattr(profile, "prompt_lang", "ja"),
                    "text_lang": getattr(profile, "text_lang", "ja"),
                })
                await asyncio.wait_for(
                    manager.client.synthesize(WARMUP_PROBE_TEXT, options=opts), timeout=15.0
                )
                if pid is not None and await manager._catalog_get_profile(pid) is None:
                    await await_protected(manager._restore_loaded_profile(previous, pid))
                    return False
                if not manager._is_stale_warmup(_generation):
                    manager._mark_profile_warmed(profile)
            logger.info(
                "GPT-SoVITS prompt audio cache warm-up succeeded for profile '%s'.",
                getattr(profile, "name", "unknown"),
            )
            return True

        from galgame2voice.services.tts_scheduler import TtsPriority, get_tts_scheduler

        return await asyncio.wait_for(
            get_tts_scheduler().schedule(
                prepare_and_probe,
                priority=TtsPriority.LOW,
                task_id=f"warmup_{getattr(profile, 'id', 'default')}_{uuid.uuid4().hex}",
            ),
            timeout=600.0,
        )
    except Exception as exc:
        prof_name = getattr(profile, "name", "unknown")
        logger.warning("Voice profile '%s' warm-up encountered error: %s", prof_name, exc)
        return False


async def execute_profile_switch(
    manager: Any,
    target: int | str | VoiceProfileResponse | VoiceProfileInDB | dict[str, Any] | Any,
    persist: bool = True,
    force: bool = False,
    release_memory_fn: Callable[[], Any] | None = None,
) -> bool:
    """Executes the 3-step atomic model switch with memory guard, rollback, and persistence."""
    profile_obj = await manager._resolve_switch_target(target)
    if profile_obj is None:
        return False

    if await asyncio.to_thread(manager.client.loads_new_weights, profile_obj, force):
        await asyncio.to_thread(manager._check_switch_memory_guard, force)

    manager.cancel_scheduled_warmup()
    manager._clear_warmed_state()

    if release_memory_fn is not None:
        await asyncio.to_thread(release_memory_fn)
    tracked_id = stored_profile_id(profile_obj)
    try:
        if tracked_id is not None:
            manager._switching_profile_id = tracked_id
        previous = manager.client.active_profile
        success = await manager.client.switch_voice_profile(profile_obj, force=force)

        async def finalize() -> None:
            if release_memory_fn is not None:
                await asyncio.to_thread(release_memory_fn)
            if success and tracked_id is not None and await manager._catalog_get_profile(tracked_id) is None:
                await manager._restore_loaded_profile(previous, tracked_id)
                raise VoiceProfileRemoved(tracked_id)
            if success and persist:
                await manager._persist_active_switch_profile(profile_obj)

        await await_protected(finalize())
    finally:
        if tracked_id is not None and manager._switching_profile_id == tracked_id:
            manager._switching_profile_id = None
    if not success:
        logger.error("Failed to switch GPT-SoVITS model weights for target: %s", target)
        return False

    try:
        manager.schedule_profile_warmup(profile_obj, force=force)
    except Exception as warmup_err:
        logger.debug("Could not schedule warm-up task on profile switch: %s", warmup_err)

    return True
