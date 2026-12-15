"""
Voice Profile Manager for galgame2voice.
Coordinates SQLite voice_profiles persistence with GptSovitsClient model switching,
mutex locking, and atomic rollback on failure.
"""

import asyncio
import logging
from contextlib import aclosing
from typing import Any, AsyncGenerator

from galgame2voice.config import get_settings
from galgame2voice.database.session import get_db
from galgame2voice.database.models import (
    VoiceProfileResponse,
    VoiceProfileInDB,
)
from galgame2voice.services.gpt_sovits_client import (
    GptSovitsClient,
    get_gpt_sovits_client,
)
from galgame2voice.services.voice_profile_helpers import (
    WARMUP_PROBE_TEXT as WARMUP_PROBE_TEXT,
    execute_profile_switch,
    extract_profile_id,
    extract_profile_identity,
    is_active_profile_match,
    is_profile_already_warmed,
    normalize_warmup_target,
    resolve_active_options,
    resolve_profile_field,
    resolve_switch_target,
    resolve_warmup_target,
    restore_loaded_profile,
    run_profile_warmup,
)
from galgame2voice.utils.async_tasks import drain_background_tasks
from galgame2voice.services.voice_state import persist_active_voice_profile
from galgame2voice.utils.hardware import (
    get_system_memory_status,
    get_gpu_vram_status,
    release_system_memory,
)

from galgame2voice.services.voice_resources import (
    VoiceResourceGuard,
    InsufficientMemoryError as InsufficientMemoryError,
    _MIN_FREE_MEMORY_RATIO as _MIN_FREE_MEMORY_RATIO,
    _MIN_FREE_MEMORY_FLOOR_GB as _MIN_FREE_MEMORY_FLOOR_GB,
    _MIN_FREE_MEMORY_CEILING_GB as _MIN_FREE_MEMORY_CEILING_GB,
    _MIN_FREE_VRAM_FLOOR_GB as _MIN_FREE_VRAM_FLOOR_GB,
)

logger = logging.getLogger("galgame2voice.services.voice_manager")


class VoiceManager:
    """
    Coordinates character voice profile management and atomic model switching with GPT-SoVITS.
    Ensures thread-safe operations via an inference mutex and atomic SQLite persistence.

    By default binds to the application-wide shared GptSovitsClient singleton so
    that synthesis and switching are serialized against the GPU by a single lock.
    """

    def __init__(
        self,
        gpt_sovits_client_or_server: GptSovitsClient | Any | str | None = None,
        db_path: str | None = None,
    ):
        settings = get_settings()
        self.db_path = db_path or str(settings.db_path)

        if isinstance(gpt_sovits_client_or_server, GptSovitsClient):
            self.client = gpt_sovits_client_or_server
        elif isinstance(gpt_sovits_client_or_server, str):
            self.client = GptSovitsClient(base_url=gpt_sovits_client_or_server)
        elif gpt_sovits_client_or_server is not None and hasattr(gpt_sovits_client_or_server, "handle_request"):
            # MockGptSovitsServer or test simulator
            self.client = GptSovitsClient(server=gpt_sovits_client_or_server)
        else:
            # Shared application singleton: one lock to rule them all.
            self.client = get_gpt_sovits_client()

        from galgame2voice.services.tts_service import TtsService
        self.tts_service = TtsService(client=self.client, db_path=self.db_path)

        self._switch_lock = asyncio.Lock()
        self._switching_profile_id: int | None = None
        self._bg_tasks: set[asyncio.Task] = set()
        self._warmup_tasks: dict[int, set[asyncio.Task[Any]]] = {}
        self._warmup_generation: int = 0
        self._active_warmup_task: asyncio.Task[Any] | None = None
        self._active_warmup_key: str | None = None
        self._active_warmup_generation: int = 0
        self._last_warmed_identity: tuple[Any, ...] | None = None
        self._last_warmed_revision: tuple[Any, Any] | None = None
        self._closing: bool = False

    def _register_warmup_task(self, profile_id: int | None, task: Any) -> None:
        """Associates an in-flight warm-up Task with profile_id for targeted cancellation."""
        if profile_id is None or not isinstance(task, asyncio.Task) or task.done():
            return
        for existing_id in list(self._warmup_tasks):
            if existing_id != profile_id:
                other = self._warmup_tasks[existing_id]
                other.discard(task)
                if not other:
                    self._warmup_tasks.pop(existing_id, None)
        bucket = self._warmup_tasks.setdefault(profile_id, set())
        if task in bucket:
            return
        bucket.add(task)

        def _cleanup(done_task: asyncio.Task[Any]) -> None:
            for existing_id in list(self._warmup_tasks):
                tasks = self._warmup_tasks[existing_id]
                tasks.discard(done_task)
                if not tasks:
                    self._warmup_tasks.pop(existing_id, None)

        task.add_done_callback(_cleanup)

    @property
    def warmup_generation(self) -> int:
        """Monotonic generation counter incremented whenever a warmup/switch supersedes prior ones."""
        return getattr(self, "_warmup_generation", 0)

    def _client_state_revision(self) -> tuple[Any, Any]:
        client = getattr(self, "client", None)
        return (
            getattr(client, "_endpoint_generation", None),
            getattr(client, "_model_state_revision", None),
        )

    def _clear_warmed_state(self) -> None:
        self._last_warmed_identity = None
        self._last_warmed_revision = None

    def _mark_profile_warmed(self, profile: Any) -> None:
        self._last_warmed_identity = self._extract_profile_identity(profile)
        self._last_warmed_revision = self._client_state_revision()

    def _is_stale_warmup(self, generation: int | None) -> bool:
        return generation is not None and generation != getattr(self, "_warmup_generation", 0)

    def _normalize_warmup_target(
        self,
        profile_or_id: int | str | VoiceProfileResponse | VoiceProfileInDB | dict[str, Any] | Any | None,
    ) -> tuple[int | None, str, Any | None] | None:
        """Normalizes warmup target into (profile_id, dedup_key, explicit_target), or None if invalid."""
        return normalize_warmup_target(profile_or_id)

    def _is_profile_already_warmed(self, target_pid: int | None, explicit_target: Any) -> bool:
        """Non-blocking in-memory check whether the requested profile is already loaded and warmed."""
        return is_profile_already_warmed(
            last_identity=getattr(self, "_last_warmed_identity", None),
            last_revision=getattr(self, "_last_warmed_revision", None),
            client=getattr(self, "client", None),
            current_revision=self._client_state_revision(),
            active_profile=self.active_profile,
            target_pid=target_pid,
            explicit_target=explicit_target,
        )

    def cancel_scheduled_warmup(self, *, keep_if_key: str | None = None) -> None:
        """Advances warmup generation and cancels the active scheduled warm-up task.

        When ``keep_if_key`` matches the active warmup and ``switch_lock`` is not held,
        preserves the in-flight warmup so redundant requests for the same profile coalesce.
        """
        active = getattr(self, "_active_warmup_task", None)
        active_key = getattr(self, "_active_warmup_key", None)
        if (
            keep_if_key is not None
            and active_key == keep_if_key
            and isinstance(active, asyncio.Task)
            and not active.done()
            and not self._switch_lock.locked()
        ):
            return
        self._warmup_generation = getattr(self, "_warmup_generation", 0) + 1
        self._active_warmup_task = None
        self._active_warmup_key = None
        if isinstance(active, asyncio.Task) and not active.done():
            active.cancel()

    def cancel_all_warmups(self) -> None:
        """Cancels all queued or in-flight background warm-up tasks."""
        active = getattr(self, "_active_warmup_task", None)
        self._active_warmup_task = None
        self._active_warmup_key = None
        if isinstance(active, asyncio.Task) and not active.done():
            active.cancel()
        warmup_tasks = getattr(self, "_warmup_tasks", None)
        if warmup_tasks:
            for pid in list(warmup_tasks):
                for task in list(warmup_tasks.pop(pid, ())):
                    if isinstance(task, asyncio.Task) and not task.done():
                        task.cancel()

    def cancel_warmup(self, profile_id: int) -> None:
        """Cancels all queued or in-flight warm-up tasks targeting profile_id."""
        last_identity = getattr(self, "_last_warmed_identity", None)
        if last_identity is not None and last_identity[0] == profile_id:
            self._clear_warmed_state()
        active = getattr(self, "_active_warmup_task", None)
        tasks = list(self._warmup_tasks.pop(profile_id, ()))
        matched_active = (
            getattr(self, "_active_warmup_key", None) == f"id:{profile_id}"
            or (active is not None and active in tasks)
        )
        if matched_active:
            self._warmup_generation = getattr(self, "_warmup_generation", 0) + 1
            self._active_warmup_task = None
            self._active_warmup_key = None
            if isinstance(active, asyncio.Task) and not active.done():
                active.cancel()
        for task in tasks:
            if not task.done():
                task.cancel()

    def schedule_profile_warmup(
        self,
        profile_or_id: int | str | VoiceProfileResponse | VoiceProfileInDB | dict[str, Any] | Any | None = None,
        *,
        force: bool = False,
    ) -> asyncio.Task[Any] | None:
        """Schedules a non-blocking, deduplicated, single-flight profile warm-up.

        - If an identical target warm-up is already in flight (and ``force=False``),
          returns that existing Task without spawning duplicate work.
        - If the target is already active and warmed (and ``force=False``), skips cleanly.
        - When switching rapidly (A -> B -> C), increments the monotonic generation and
          cancels superseded warm-up tasks so stale weight loads never queue up.
        - Never blocks callers and never raises when no event loop is running or closing.
        """
        if getattr(self, "_closing", False):
            return None
        normalized = self._normalize_warmup_target(profile_or_id)
        if normalized is None:
            return None
        target_pid, dedup_key, explicit_target = normalized

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            logger.debug("Warm-up skipped: no running event loop.")
            return None

        active_task = getattr(self, "_active_warmup_task", None)
        if (
            not force
            and isinstance(active_task, asyncio.Task)
            and not active_task.done()
            and getattr(self, "_active_warmup_key", None) == dedup_key
        ):
            return active_task

        if not force and self._is_profile_already_warmed(target_pid, explicit_target):
            return None

        self.cancel_scheduled_warmup()
        generation = self._warmup_generation

        coro = (
            self.warmup_current_profile(_generation=generation)
            if explicit_target is None
            else self.warmup_current_profile(
                profile_id=target_pid,
                _target=explicit_target,
                _generation=generation,
            )
        )
        try:
            task = self._spawn_background(coro)
        except Exception as exc:
            coro.close()
            logger.debug("Could not schedule warm-up task: %s", exc)
            return None

        if isinstance(task, asyncio.Task):
            self._active_warmup_task = task
            self._active_warmup_key = dedup_key
            self._active_warmup_generation = generation
            if target_pid is not None:
                self._register_warmup_task(target_pid, task)

            def _clear_active_slot(done_task: asyncio.Task[Any]) -> None:
                if getattr(self, "_active_warmup_task", None) is done_task:
                    self._active_warmup_task = None
                    self._active_warmup_key = None

            task.add_done_callback(_clear_active_slot)
            return task
        return None

    def _spawn_background(self, coro: Any) -> asyncio.Task:
        """Spawns and retains a strong reference to a background task, preventing GC mid-execution.

        The done-callback also consumes the task's result. Without that, a failed
        fire-and-forget task keeps its exception unretrieved and the interpreter
        reports a bare "Task exception was never retrieved" whenever the task is
        collected — long after the context that could explain it is gone.
        """
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._on_background_done)
        return task

    def _on_background_done(self, task: asyncio.Task) -> None:
        self._bg_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning(
                "Background voice task failed: %s: %s",
                type(exc).__name__,
                exc,
                exc_info=exc,
            )

    async def aclose(self) -> None:
        """Gracefully drains and cancels pending background warmup tasks upon service shutdown."""
        self._closing = True
        self._warmup_generation = getattr(self, "_warmup_generation", 0) + 1
        self.cancel_all_warmups()
        await drain_background_tasks(self._bg_tasks, timeout=3.0)
        self._warmup_tasks.clear()
        self._active_warmup_task = None
        self._active_warmup_key = None
        self._clear_warmed_state()

    @property
    def lock(self) -> asyncio.Lock:
        """Shared inference and model switching mutex."""
        return self.client.lock

    @property
    def switch_lock(self) -> asyncio.Lock:
        """Lock for serializing voice profile switch transactions and state persistence."""
        return self._switch_lock

    @property
    def switching_profile_id(self) -> int | None:
        """Voice whose weights are loading now. Read without waiting for the switch lock."""
        return self._switching_profile_id

    @property
    def server(self) -> Any | None:
        """Access mock/internal server if configured."""
        return self.client.server

    @server.setter
    def server(self, val: Any) -> None:
        self.client.server = val

    @property
    def active_profile(self) -> Any | None:
        """Currently active voice profile model."""
        return self.client.active_profile

    @active_profile.setter
    def active_profile(self, val: Any) -> None:
        self.client.active_profile = val
        last_warmed = getattr(self, "_last_warmed_identity", None)
        if last_warmed is not None and (val is None or self._extract_profile_identity(val) != last_warmed):
            self._clear_warmed_state()

    @property
    def is_switching(self) -> bool:
        """Whether a model switch is currently in progress."""
        return self.client.is_switching

    # ========================================================================
    # Voice Profile Switching (Atomic 3-Step + Persistence)
    # ========================================================================

    @staticmethod
    def _resolve_profile_field(p: Any, name: str, alias: str | None = None) -> Any:
        """Resolves profile field with attribute, fallback alias, and dict key lookups."""
        return resolve_profile_field(p, name, alias)

    @staticmethod
    def _extract_profile_identity(p: Any) -> tuple[Any, ...]:
        """Extracts (id, weights, reference, prompt text, prompt language, text language)."""
        return extract_profile_identity(p)

    def is_active_profile(self, profile: Any, force: bool = False) -> bool:
        """
        Check if the given profile matches the currently active voice profile.
        Uses canonical fallback-chain semantics: attribute access, then
        refer_audio_path/refer_text/refer_language/text_language legacy aliases,
        then dict-key fallback.
        """
        return is_active_profile_match(self.active_profile, profile, self.client, force=force)

    async def switch_profile(
        self,
        target: int | str | VoiceProfileResponse | VoiceProfileInDB | dict[str, Any] | Any,
        persist: bool = True,
        _already_locked: bool = False,
        force: bool = False,
    ) -> bool:
        """
        Switches GPT-SoVITS weights, then confirms the saved default selection.
        If target is an int ID or string ID/name, looks up profile from SQLite DB.
        On success, updates SQLite active profile if persist=True.
        Model-load failure rolls back weights. Persistence failure is reported
        separately and keeps the known loaded models available for a retry.
        Serialized with self._switch_lock.
        """
        if _already_locked:
            return await self._execute_switch(target, persist=persist, force=force)
        keep_key = None
        if not force:
            norm = self._normalize_warmup_target(target)
            keep_key = norm[1] if norm is not None else None
        self.cancel_scheduled_warmup(keep_if_key=keep_key)
        async with self._switch_lock:
            return await self._execute_switch(target, persist=persist, force=force)

    async def switch_active_profile(
        self,
        target: int | str | VoiceProfileResponse | VoiceProfileInDB | dict[str, Any] | Any,
        persist: bool = True,
        force: bool = False,
    ) -> bool:
        """Alias for switch_profile to preserve backwards compatibility."""
        return await self.switch_profile(target, persist=persist, force=force)

    async def _resolve_warmup_target(
        self,
        profile_id: int | None,
        explicit_target: Any,
    ) -> Any | None:
        """Resolves and verifies the profile targeted by warm-up without resurrecting deleted rows."""
        def _clear_active() -> None:
            self.active_profile = None

        return await resolve_warmup_target(
            profile_id=profile_id,
            explicit_target=explicit_target,
            db_path=self.db_path,
            get_active_profile=lambda: self.active_profile,
            clear_active_profile=_clear_active,
            catalog_get_profile=self._catalog_get_profile,
            catalog_get_active_profile=self._catalog_get_active_profile,
        )

    async def warmup_current_profile(
        self,
        profile_id: int | None = None,
        *,
        _target: Any = None,
        _generation: int | None = None,
    ) -> bool:
        """Warm the target (or current active) profile in the low-priority worker, after engine ACK."""
        return await run_profile_warmup(
            self,
            profile_id=profile_id,
            _target=_target,
            _generation=_generation,
        )

    async def _resolve_switch_target(
        self,
        target: int | str | VoiceProfileResponse | VoiceProfileInDB | dict[str, Any] | Any,
    ) -> Any | None:
        """Resolves target identifier into a DB voice profile model or object."""
        return await resolve_switch_target(target, self.db_path)

    def _check_switch_memory_guard(self, force: bool) -> None:
        """Keep manual and per-inference model loads on the same resource policy."""
        VoiceResourceGuard(memory_status=get_system_memory_status, gpu_status=get_gpu_vram_status,
                           release=release_system_memory, engine_url=getattr(self.client, "base_url", None)).check(force=force)

    async def _persist_active_switch_profile(self, profile_obj: Any) -> None:
        """Persists the newly active voice profile ID into SQLite settings."""
        profile_id = extract_profile_id(profile_obj)
        if profile_id:
            await persist_active_voice_profile(profile_id, db_path=self.db_path)

    async def _execute_switch(
        self,
        target: int | str | VoiceProfileResponse | VoiceProfileInDB | dict[str, Any] | Any,
        persist: bool = True,
        force: bool = False,
    ) -> bool:
        return await execute_profile_switch(
            self,
            target,
            persist=persist,
            force=force,
            release_memory_fn=release_system_memory,
        )

    async def _restore_loaded_profile(self, previous: Any, removed_id: int) -> None:
        """Put the engine back on the voice it had before a removed profile was loaded."""
        await restore_loaded_profile(self.client, previous, removed_id, self._catalog_get_profile)

    # ========================================================================
    # Synthesis & Streaming
    # ========================================================================

    async def _resolve_active_options(self, options: dict[str, Any] | None) -> dict[str, Any]:
        """Normalize legacy selection; TtsService resolves the actual snapshot."""
        return resolve_active_options(options)

    async def stream_tts(
        self,
        text: str,
        options: dict[str, Any] | None = None,
        chunk_size: int = 4096,
        use_cache: bool = True,
    ) -> AsyncGenerator[bytes, None]:
        """Use the same cache, identity, scheduling and cancellation path as TtsService."""
        opts = await self._resolve_active_options(options)
        effective_use_cache = bool(opts.get("use_cache", use_cache))
        async with aclosing(self.tts_service.stream_tts(
            text, options=opts, chunk_size=chunk_size, use_cache=effective_use_cache,
        )) as stream:
            async for chunk in stream:
                yield chunk

    async def _catalog_get_profile(self, profile_id: int) -> VoiceProfileResponse | None:
        """Read one profile from this manager's database via the catalog."""
        from galgame2voice.services.character_voice_catalog import get_character_voice_catalog

        return await get_character_voice_catalog().get_profile(
            profile_id,
            db_factory=lambda: get_db(self.db_path),
        )

    async def _catalog_get_active_profile(self) -> VoiceProfileResponse | None:
        """Read the active profile from this manager's database via the catalog."""
        from galgame2voice.services.character_voice_catalog import get_character_voice_catalog

        return await get_character_voice_catalog().get_active_profile(
            db_factory=lambda: get_db(self.db_path),
        )


# ============================================================================
# Global Singleton Accessor
# ============================================================================

_global_voice_manager: VoiceManager | None = None


def get_voice_manager() -> VoiceManager:
    """Returns application singleton VoiceManager instance."""
    global _global_voice_manager
    if _global_voice_manager is None:
        _global_voice_manager = VoiceManager()
    return _global_voice_manager


def get_initialized_voice_manager() -> VoiceManager | None:
    """Returns the global VoiceManager only if it has already been initialized."""
    return _global_voice_manager


def set_voice_manager(manager: VoiceManager | None) -> None:
    """Sets or resets application singleton VoiceManager instance (useful for tests)."""
    global _global_voice_manager
    _global_voice_manager = manager


__all__ = [
    "VoiceManager",
    "get_initialized_voice_manager",
    "get_voice_manager",
    "set_voice_manager",
]
