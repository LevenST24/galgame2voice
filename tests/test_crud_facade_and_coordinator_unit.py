"""Unit tests for galgame2voice.database.crud facade and StreamCoordinator."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from galgame2voice.database import crud, migrations
from galgame2voice.database.crud_modules import (
    memory_affection,
    providers,
    sessions,
    settings_cache,
    voice_profiles,
)
from galgame2voice.services.chat_pipelines import stream_coordinator as sc_mod
from galgame2voice.services.chat_pipelines.stream_coordinator import (
    REPLY_PROGRESS_MIN_INTERVAL_SECONDS,
    StreamCoordinator,
)


def test_crud_all_exports_exist_and_are_unique():
    assert len(crud.__all__) == len(set(crud.__all__))
    missing = [name for name in crud.__all__ if not hasattr(crud, name)]
    assert missing == []


def test_crud_facade_identity_matches_submodules():
    assert crud.CURRENT_SCHEMA_VERSION == migrations.CURRENT_SCHEMA_VERSION
    assert crud.run_schema_migrations is migrations.run_schema_migrations
    assert crud.init_schema_and_seeds is migrations.init_schema_and_seeds
    assert crud.create_provider is providers.create_provider
    assert crud.mask_api_key is providers.mask_api_key
    assert crud.create_voice_profile is voice_profiles.create_voice_profile
    assert crud.add_message is sessions.add_message
    assert crud.SessionDeletedError is sessions.SessionDeletedError
    assert crud.get_settings is settings_cache.get_settings
    assert crud.create_memory is memory_affection.create_memory
    assert crud.calculate_affection_level is memory_affection.calculate_affection_level


def test_crud_facade_pure_helpers_behave_identically():
    masked = crud.mask_api_key("sk-1234567890abcdef")
    assert crud.is_masked_key(masked)
    assert not crud.is_masked_key("sk-1234567890abcdef")
    assert crud.calculate_affection_level(0) == affection_level_0()


def affection_level_0():
    return memory_affection.calculate_affection_level(0)


def test_stream_coordinator_module_exports():
    assert set(sc_mod.__all__) == {
        "REPLY_PROGRESS_MIN_INTERVAL_SECONDS",
        "SseKeepAlive",
        "StreamCoordinator",
        "_StreamRun",
    }
    assert REPLY_PROGRESS_MIN_INTERVAL_SECONDS > 0


def _make_coordinator(**overrides) -> StreamCoordinator:
    adapter = overrides.pop("adapter", SimpleNamespace(reasoning_effort="low"))
    defaults = dict(
        adapter=adapter,
        messages=[{"role": "user", "content": "hi"}],
        model_name="test-model",
        actual_provider_id="prov-1",
        session_id="sess-1",
        prompt="hi",
        tts_service=MagicMock(),
        db_path=":memory:",
        metrics_collector=MagicMock(),
        affection_service=MagicMock(),
    )
    defaults.update(overrides)
    return StreamCoordinator(**defaults)


def test_stream_coordinator_init_defaults_and_overrides():
    coord = _make_coordinator()
    assert coord.user_id == "default_user"
    assert coord.ai_adaptive_voice is True
    assert coord.t_start > 0
    assert coord.reasoning_effort == "low"
    assert coord.turn_store.session_id == "sess-1"

    coord2 = _make_coordinator(t_start=123.45, reasoning_effort="high", user_id="u2")
    assert coord2.t_start == 123.45
    assert coord2.reasoning_effort == "high"
    assert coord2.user_id == "u2"


@pytest.mark.asyncio
async def test_stream_coordinator_pre_cancelled_event_terminates_cleanly():
    cancel_event = asyncio.Event()
    cancel_event.set()
    coord = _make_coordinator(cancel_event=cancel_event)

    events = []
    async for ev in coord.stream():
        events.append(ev)

    assert isinstance(events, list)
