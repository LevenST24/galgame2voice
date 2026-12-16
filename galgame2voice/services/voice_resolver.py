"""
Voice Profile Resolver and In-Memory Resolved Context for galgame2voice.

Caches committed voice snapshots within their database and complete selector.
Cold loads coalesce, and reference/model path preparation runs in a worker.
Repository writes invalidate all affected selectors only after a durable commit.
"""

import asyncio
from collections import OrderedDict
import logging
import time
from typing import Any
from weakref import WeakValueDictionary

from galgame2voice.services.character_identity import AmbiguousProfileName, owned_package_for_profile
from galgame2voice.services.voice_context_builder import (
    DEFAULT_EMOTION_KEYS,
    ResolvedVoiceContext,
    VoiceContextChangedError,
    VoiceContextUnavailableError,
    _CacheEntry,
    _PACKAGE_UNSET,
    _ScopeGeneration,
    _extract_field,
    build_voice_context,
    database_scope,
)

logger = logging.getLogger("galgame2voice.services.voice_resolver")

__all__ = [
    "DEFAULT_EMOTION_KEYS",
    "ResolvedVoiceContext",
    "VoiceContextChangedError",
    "VoiceContextUnavailableError",
    "VoiceProfileResolver",
    "_CacheEntry",
    "_PACKAGE_UNSET",
    "_ScopeGeneration",
    "_extract_field",
    "database_scope",
    "get_voice_resolver",
]


class VoiceProfileResolver:
    """
    Maintains in-memory memoization of resolved voice profiles.
    Hot TTS paths query this resolver to avoid repeated SQLite transactions
    and filesystem duration probes.
    """

    def __init__(self, ttl_seconds: float = 300.0, *, negative_ttl_seconds: float = 1.0, max_entries: int = 256) -> None:
        self._ttl = ttl_seconds
        self._negative_ttl = negative_ttl_seconds
        self._max_entries = max_entries
        self._cache: OrderedDict[tuple[str, int | None, str | None], _CacheEntry] = OrderedDict()
        self._load_locks: WeakValueDictionary = WeakValueDictionary()
        self._scope_generations: WeakValueDictionary = WeakValueDictionary()
        self._generation = 0

    def invalidate(self, profile_id: int | None = None, name: str | None = None, *, db_path: str | None = None) -> None:
        """Evict a DB's selectors together; legacy unscoped calls evict all scopes."""
        if db_path is None:
            self._generation += 1
            self._cache.clear()
        else:
            scope = database_scope(db_path)
            pending = self._scope_generations.get(scope)
            if pending is not None:
                pending.value += 1
            for key in list(self._cache):
                if key[0] == scope:
                    self._cache.pop(key, None)

    def _cached(self, key: tuple[str, int | None, str | None]) -> tuple[bool, ResolvedVoiceContext | None]:
        entry = self._cache.get(key)
        if entry is not None:
            if time.monotonic() < entry.expires_at:
                self._cache.move_to_end(key)
                return True, entry.context
            self._cache.pop(key, None)
        return False, None

    async def resolve_context(
        self,
        db_path: str | None = None,
        profile_id: int | None = None,
        character_name: str | None = None,
    ) -> ResolvedVoiceContext | None:
        """
        Resolves a voice profile from memory cache, falling back to SQLite and package manifests.
        """
        scope = database_scope(db_path)
        cache_key = (scope, profile_id, character_name.strip() if character_name else None)
        found, context = self._cached(cache_key)
        if found:
            return context

        lock_key = (asyncio.get_running_loop(), cache_key)
        lock = self._load_locks.get(lock_key)
        if lock is None:
            lock = asyncio.Lock()
            self._load_locks[lock_key] = lock
        async with lock:
            found, context = self._cached(cache_key)
            if found:
                return context
            scope_generation = self._scope_generations.get(scope)
            if scope_generation is None:
                scope_generation = _ScopeGeneration()
                self._scope_generations[scope] = scope_generation
            # A commit may land during either the DB read or the worker's
            # filesystem probes. Never return that superseded snapshot to TTS.
            for _ in range(3):
                generation = (self._generation, scope_generation.value)
                try:
                    raw_profile = await self._fetch_raw_profile(db_path, profile_id, character_name)
                    context = None
                    if raw_profile is not None:
                        package = await self._package_for_profile(db_path, raw_profile)
                        context = await asyncio.to_thread(self._build_context, raw_profile, package)
                except AmbiguousProfileName:
                    if generation != (self._generation, scope_generation.value):
                        continue
                    raise
                except Exception as exc:
                    if generation != (self._generation, scope_generation.value):
                        continue
                    logger.warning("Voice context unavailable; the next request will retry: %s", exc)
                    raise VoiceContextUnavailableError("音色配置暂时无法读取，请稍后重试。") from exc
                if generation != (self._generation, scope_generation.value):
                    continue
                ttl = self._ttl if context is not None else self._negative_ttl
                self._cache[cache_key] = _CacheEntry(time.monotonic() + ttl, context)
                self._cache.move_to_end(cache_key)
                while len(self._cache) > max(0, self._max_entries):
                    self._cache.popitem(last=False)
                return context
            raise VoiceContextChangedError("音色配置正在更新，请稍后重试。")

    async def _fetch_raw_profile(
        self,
        db_path: str | None,
        profile_id: int | None,
        character_name: str | None,
    ) -> Any | None:
        from galgame2voice.database.session import get_db
        from galgame2voice.services.voice_selection import select_voice_profile

        async with get_db(db_path) as conn:
            return await select_voice_profile(conn, profile_id, character_name)

    async def _package_for_profile(self, db_path: str | None, raw: Any) -> Any | None:
        """Package resources belong to the profile the package owns, not a lookalike name."""
        from galgame2voice.database import crud
        from galgame2voice.database.session import get_db
        from galgame2voice.services.character_manager import get_character_manager

        manager = get_character_manager()
        name = _extract_field(raw, "name", "") or ""
        try:
            if manager.resolve_identity(name) is None:
                return None  # No package claims this name, so no profile list is needed.
        except Exception as exc:
            # Same as _build_context: an unreadable catalog leaves the voice without package resources.
            logger.debug("Failed looking up character package for '%s': %s", name, exc)
            return None
        async with get_db(db_path) as conn:
            profiles = await crud.list_voice_profiles(conn)
        return owned_package_for_profile(raw, profiles, manager)

    def _build_context(self, raw: Any, package: Any = _PACKAGE_UNSET) -> ResolvedVoiceContext:
        """Constructs a validated ResolvedVoiceContext from a raw DB model or dict."""
        return build_voice_context(raw, package)


_GLOBAL_VOICE_RESOLVER: VoiceProfileResolver | None = None


def get_voice_resolver() -> VoiceProfileResolver:
    """Returns application singleton VoiceProfileResolver."""
    global _GLOBAL_VOICE_RESOLVER
    if _GLOBAL_VOICE_RESOLVER is None:
        _GLOBAL_VOICE_RESOLVER = VoiceProfileResolver()
    return _GLOBAL_VOICE_RESOLVER
