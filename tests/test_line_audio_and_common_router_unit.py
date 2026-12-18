"""Unit tests for galgame2voice.routers.common and galgame2voice.routers.line_audio."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from galgame2voice.routers import common as common_router
from galgame2voice.routers import line_audio as line_audio_router
from galgame2voice.services.tts_service import (
    VoiceModelMissingError,
    VoiceReferenceMissingError,
)
from galgame2voice.services.voice_manager import InsufficientMemoryError
from galgame2voice.services.voice_resolver import VoiceContextUnavailableError
from galgame2voice.services.voice_state import (
    ActiveVoicePersistenceError,
    VoiceProfileRemoved,
)


def test_validate_positive_profile_id_accepts_positive_and_rejects_non_positive(monkeypatch):
    monkeypatch.setattr(
        common_router.status,
        "HTTP_422_UNPROCESSABLE_CONTENT",
        common_router.status.HTTP_422_UNPROCESSABLE_ENTITY,
        raising=False,
    )
    assert common_router.validate_positive_profile_id(1) == 1
    assert common_router.validate_positive_profile_id(42) == 42

    with pytest.raises(HTTPException) as exc_info:
        common_router.validate_positive_profile_id(0, field_name="Voice ID")
    assert exc_info.value.status_code == 422
    assert "Voice ID" in exc_info.value.detail

    with pytest.raises(HTTPException) as exc_info_neg:
        common_router.validate_positive_profile_id(-5)
    assert exc_info_neg.value.status_code == 422


def test_validate_user_id_strips_and_rejects_empty(monkeypatch):
    monkeypatch.setattr(
        common_router.status,
        "HTTP_422_UNPROCESSABLE_CONTENT",
        common_router.status.HTTP_422_UNPROCESSABLE_ENTITY,
        raising=False,
    )
    assert common_router.validate_user_id("  alice  ") == "alice"

    for bad in ("", "   ", "\t\n"):
        with pytest.raises(HTTPException) as exc_info:
            common_router.validate_user_id(bad)
        assert exc_info.value.status_code == 422
        assert "empty" in exc_info.value.detail


@pytest.mark.asyncio
async def test_persist_active_voice_profile_or_raise_success_and_error(monkeypatch):
    persist_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(common_router, "persist_active_voice_profile", persist_mock)
    await common_router.persist_active_voice_profile_or_raise(7)
    persist_mock.assert_awaited_once_with(7)

    err = ActiveVoicePersistenceError("db write failed")
    err.code = "db_error"
    err.profile_id = 7
    monkeypatch.setattr(common_router, "persist_active_voice_profile", AsyncMock(side_effect=err))
    with pytest.raises(HTTPException) as exc_info:
        await common_router.persist_active_voice_profile_or_raise(7)
    assert exc_info.value.status_code == 500
    assert exc_info.value.detail["error_code"] == "db_error"
    assert exc_info.value.detail["voice_profile_id"] == 7


@pytest.mark.asyncio
async def test_switch_voice_profile_or_raise_error_mapping(monkeypatch):
    profile = SimpleNamespace(id=3, name="TestVoice")

    manager_ok = SimpleNamespace(switch_profile=AsyncMock(return_value=True))
    await common_router.switch_voice_profile_or_raise(manager_ok, profile, force=True)
    manager_ok.switch_profile.assert_awaited_once_with(
        profile, persist=True, _already_locked=True, force=True
    )

    manager_removed = SimpleNamespace(
        switch_profile=AsyncMock(side_effect=VoiceProfileRemoved("gone"))
    )
    with pytest.raises(HTTPException) as exc_404:
        await common_router.switch_voice_profile_or_raise(manager_removed, profile)
    assert exc_404.value.status_code == 404

    persist_err = ActiveVoicePersistenceError("fail")
    persist_err.code = "persist_err"
    persist_err.profile_id = 3
    manager_persist = SimpleNamespace(
        switch_profile=AsyncMock(side_effect=persist_err)
    )
    with pytest.raises(HTTPException) as exc_500:
        await common_router.switch_voice_profile_or_raise(manager_persist, profile)
    assert exc_500.value.status_code == 500
    assert exc_500.value.detail["error_code"] == "persist_err"

    manager_mem = SimpleNamespace(
        switch_profile=AsyncMock(side_effect=InsufficientMemoryError("oom"))
    )
    with pytest.raises(HTTPException) as exc_503:
        await common_router.switch_voice_profile_or_raise(manager_mem, profile)
    assert exc_503.value.status_code == 503

    manager_fail = SimpleNamespace(
        switch_profile=AsyncMock(return_value=False),
        client=SimpleNamespace(last_switch_error="engine error"),
    )
    monkeypatch.setattr(common_router, "missing_character_voice_message", lambda _p: "missing files")
    with pytest.raises(HTTPException) as exc_502_missing:
        await common_router.switch_voice_profile_or_raise(manager_fail, profile)
    assert exc_502_missing.value.status_code == 502
    assert exc_502_missing.value.detail == "missing files"

    monkeypatch.setattr(common_router, "missing_character_voice_message", lambda _p: None)
    with pytest.raises(HTTPException) as exc_502_switch:
        await common_router.switch_voice_profile_or_raise(manager_fail, profile)
    assert exc_502_switch.value.status_code == 502
    assert exc_502_switch.value.detail == "engine error"


def _make_request(disconnected: bool = False) -> SimpleNamespace:
    async def _receive():
        await asyncio.sleep(60)
        return {"type": "http.disconnect"}

    return SimpleNamespace(
        receive=_receive,
        is_disconnected=AsyncMock(return_value=disconnected),
        app=SimpleNamespace(state=SimpleNamespace()),
    )


async def _init_test_db(db_path: Path) -> None:
    async with aiosqlite.connect(db_path) as conn:
        await conn.execute(
            """
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content_chinese TEXT,
                content_japanese TEXT,
                audio_url TEXT,
                lines_json TEXT
            )
            """
        )
        await conn.commit()


def test_line_audio_request_validation():
    with pytest.raises(ValidationError):
        line_audio_router.LineAudioRequest(
            session_id="",
            line_index=0,
            text="こんにちは",
            voice_profile_id=1,
        )
    with pytest.raises(ValidationError):
        line_audio_router.LineAudioRequest(
            session_id="s1",
            message_id=0,
            line_index=0,
            text="こんにちは",
            voice_profile_id=1,
        )
    with pytest.raises(ValidationError):
        line_audio_router.LineAudioRequest(
            session_id="s1",
            line_index=-1,
            text="こんにちは",
            voice_profile_id=1,
        )


@pytest.mark.asyncio
async def test_regenerate_line_input_and_profile_guards(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    await _init_test_db(db_path)
    service = SimpleNamespace(
        db_path=str(db_path),
        audio_dir=tmp_path / "audio",
        synthesize_to_file=AsyncMock(),
    )
    manager = SimpleNamespace(tts_service=service)
    req_ws = line_audio_router.LineAudioRequest(
        session_id="   ",
        line_index=0,
        text="こんにちは",
        voice_profile_id=1,
    )
    with pytest.raises(HTTPException) as exc_ws:
        await line_audio_router.regenerate_line(req_ws, _make_request(), manager)
    assert exc_ws.value.status_code == 422

    req_punct = line_audio_router.LineAudioRequest(
        session_id="s1",
        line_index=0,
        text="...",
        voice_profile_id=1,
    )
    with pytest.raises(HTTPException) as exc_punct:
        await line_audio_router.regenerate_line(req_punct, _make_request(), manager)
    assert exc_punct.value.status_code == 422

    monkeypatch.setattr(line_audio_router.crud, "get_voice_profile", AsyncMock(return_value=None))
    req_ok = line_audio_router.LineAudioRequest(
        session_id="s1",
        line_index=0,
        text="こんにちは",
        voice_profile_id=99,
    )
    with pytest.raises(HTTPException) as exc_prof:
        await line_audio_router.regenerate_line(req_ok, _make_request(), manager)
    assert exc_prof.value.status_code == 404


@pytest.mark.asyncio
async def test_regenerate_line_browser_local_success_and_cleanup(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    await _init_test_db(db_path)
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    monkeypatch.setattr(
        line_audio_router.crud,
        "get_voice_profile",
        AsyncMock(return_value=SimpleNamespace(id=1, name="Aoi")),
    )
    discard_mock = AsyncMock()
    monkeypatch.setattr(line_audio_router, "discard_repair_audio", discard_mock)

    service = SimpleNamespace(
        db_path=str(db_path),
        audio_dir=audio_dir,
        synthesize_to_file=AsyncMock(return_value=("/audio/repair_1.wav", "repair_1.wav", 1024)),
    )
    manager = SimpleNamespace(tts_service=service)
    req = line_audio_router.LineAudioRequest(
        session_id="s1",
        message_id=None,
        line_index=0,
        text="こんにちは",
        voice_profile_id=1,
    )
    res = await line_audio_router.regenerate_line(req, _make_request(), manager)
    assert res["persisted"] is False
    assert res["audio"]["status"] == "ready"
    assert res["audio"]["voice_name"] == "Aoi"
    discard_mock.assert_not_awaited()

    # Empty audio (size <= 0) -> 502 and discards repair audio
    service.synthesize_to_file = AsyncMock(return_value=("/audio/repair_2.wav", "repair_2.wav", 0))
    with pytest.raises(HTTPException) as exc_empty:
        await line_audio_router.regenerate_line(req, _make_request(), manager)
    assert exc_empty.value.status_code == 502
    discard_mock.assert_awaited_once_with(audio_dir, "repair_2.wav")


@pytest.mark.asyncio
async def test_regenerate_line_stored_message_paths(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    await _init_test_db(db_path)
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    async with aiosqlite.connect(db_path) as conn:
        await conn.execute(
            "INSERT INTO messages (id, session_id, role, content_chinese, content_japanese, audio_url, lines_json) "
            "VALUES (1, 's1', 'assistant', '你好', 'こんにちは', '/old.wav', NULL)"
        )
        await conn.execute(
            "INSERT INTO messages (id, session_id, role, content_chinese, content_japanese, audio_url, lines_json) "
            "VALUES (2, 's1', 'assistant', '你好', 'こんにちは', '', 'not-json')"
        )
        await conn.commit()

    monkeypatch.setattr(
        line_audio_router.crud,
        "get_voice_profile",
        AsyncMock(return_value=SimpleNamespace(id=1, name="Aoi")),
    )
    service = SimpleNamespace(
        db_path=str(db_path),
        audio_dir=audio_dir,
        synthesize_to_file=AsyncMock(return_value=("/audio/r.wav", "r.wav", 512)),
    )
    manager = SimpleNamespace(tts_service=service)

    # Legacy row with wrong line_index -> 404
    with pytest.raises(HTTPException) as exc_idx:
        await line_audio_router.regenerate_line(
            line_audio_router.LineAudioRequest(
                session_id="s1", message_id=1, line_index=1, text="こんにちは", voice_profile_id=1
            ),
            _make_request(),
            manager,
        )
    assert exc_idx.value.status_code == 404

    # Legacy row with changed text -> 409
    with pytest.raises(HTTPException) as exc_diff:
        await line_audio_router.regenerate_line(
            line_audio_router.LineAudioRequest(
                session_id="s1", message_id=1, line_index=0, text="こんばんは", voice_profile_id=1
            ),
            _make_request(),
            manager,
        )
    assert exc_diff.value.status_code == 409

    # Corrupted lines_json -> 422
    with pytest.raises(HTTPException) as exc_corrupt:
        await line_audio_router.regenerate_line(
            line_audio_router.LineAudioRequest(
                session_id="s1", message_id=2, line_index=0, text="こんにちは", voice_profile_id=1
            ),
            _make_request(),
            manager,
        )
    assert exc_corrupt.value.status_code == 422

    # Legacy row success -> persists lines_json and clears audio_url
    res = await line_audio_router.regenerate_line(
        line_audio_router.LineAudioRequest(
            session_id="s1", message_id=1, line_index=0, text="こんにちは", voice_profile_id=1
        ),
        _make_request(),
        manager,
    )
    assert res["persisted"] is True
    async with aiosqlite.connect(db_path) as conn:
        row = await (
            await conn.execute("SELECT lines_json, audio_url FROM messages WHERE id=1")
        ).fetchone()
    assert row[1] == ""
    saved_lines = json.loads(row[0])
    assert saved_lines[0]["audio"]["chunks"][0]["audio_url"] == "/audio/r.wav"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_factory", "expected_status"),
    [
        (lambda: VoiceModelMissingError("no model"), 422),
        (lambda: VoiceReferenceMissingError("no ref"), 422),
        (lambda: VoiceContextUnavailableError("no ctx"), 503),
        (lambda: RuntimeError("boom"), 502),
    ],
)
async def test_regenerate_line_synthesis_error_mapping(
    tmp_path, monkeypatch, exc_factory, expected_status
):
    db_path = tmp_path / "test.db"
    await _init_test_db(db_path)
    monkeypatch.setattr(
        line_audio_router.crud,
        "get_voice_profile",
        AsyncMock(return_value=SimpleNamespace(id=1, name="Aoi")),
    )
    monkeypatch.setattr(line_audio_router, "describe_silent_audio_error", lambda *a, **k: None)
    monkeypatch.setattr(line_audio_router, "describe_tts_synthesis_error", lambda *a, **k: None)
    monkeypatch.setattr(line_audio_router, "describe_storage_error", lambda *a, **k: None)
    monkeypatch.setattr(line_audio_router, "get_engine_supervisor", MagicMock(return_value=None))

    service = SimpleNamespace(
        db_path=str(db_path),
        audio_dir=tmp_path / "audio",
        synthesize_to_file=AsyncMock(side_effect=exc_factory()),
    )
    manager = SimpleNamespace(tts_service=service)
    req = line_audio_router.LineAudioRequest(
        session_id="s1", message_id=None, line_index=0, text="こんにちは", voice_profile_id=1
    )
    with pytest.raises(HTTPException) as exc_info:
        await line_audio_router.regenerate_line(req, _make_request(), manager)
    assert exc_info.value.status_code == expected_status
