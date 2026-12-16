"""E2E tests for FastAPI application lifespan startup, idempotent DB init, and shutdown."""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI

from galgame2voice import main as main_module


def _make_isolated_settings(tmp_path: Path) -> SimpleNamespace:
    data_dir = tmp_path / "data"
    audio_dir = tmp_path / "audio"
    logs_dir = tmp_path / "logs"
    characters_dir = tmp_path / "characters"
    db_path = data_dir / "galgame2voice.db"
    return SimpleNamespace(
        app_name="galgame2voice-test",
        host="127.0.0.1",
        port=8000,
        data_dir=data_dir,
        audio_dir=audio_dir,
        logs_dir=logs_dir,
        characters_dir=characters_dir,
        db_path=db_path,
        audio_cleanup_interval_seconds=3600,
        log_level="INFO",
        console_token="",
        cors_origins=["*"],
    )


def _patch_lifespan_dependencies(monkeypatch: pytest.MonkeyPatch, settings: SimpleNamespace) -> dict[str, AsyncMock]:
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)
    monkeypatch.setattr(main_module, "_init_logging_and_safety", lambda _s: None)
    monkeypatch.setattr(main_module, "_announce_console_token", AsyncMock())
    monkeypatch.setattr(main_module, "_init_gpt_sovits_client", AsyncMock())

    async def _idle_watch() -> None:
        try:
            await __import__("asyncio").sleep(60)
        except __import__("asyncio").CancelledError:
            raise

    monkeypatch.setattr(main_module, "watch_player_engine", _idle_watch)

    close_sovits = AsyncMock()
    drain_services = AsyncMock()
    close_http = AsyncMock()
    monkeypatch.setattr(main_module, "close_gpt_sovits_client", close_sovits)
    monkeypatch.setattr(main_module, "_drain_active_services", drain_services)
    monkeypatch.setattr(main_module, "close_shared_async_clients", close_http)

    return {
        "close_sovits": close_sovits,
        "drain_services": drain_services,
        "close_http": close_http,
    }


@pytest.mark.asyncio
async def test_lifespan_startup_and_shutdown_hooks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_isolated_settings(tmp_path)
    mocks = _patch_lifespan_dependencies(monkeypatch, settings)

    app = FastAPI()
    async with main_module.lifespan(app):
        assert isinstance(app.state.start_time, float)
        assert isinstance(app.state.start_time_iso, str)
        assert app.state.telemetry_jobs is not None
        assert settings.data_dir.is_dir()
        assert settings.audio_dir.is_dir()
        assert settings.db_path.is_file()

        with contextlib.closing(sqlite3.connect(settings.db_path)) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        assert "voice_profiles" in tables

    mocks["close_sovits"].assert_awaited_once()
    mocks["drain_services"].assert_awaited_once()
    mocks["close_http"].assert_awaited_once()


@pytest.mark.asyncio
async def test_lifespan_idempotent_db_init_across_repeated_cycles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_isolated_settings(tmp_path)
    _patch_lifespan_dependencies(monkeypatch, settings)

    app1 = FastAPI()
    async with main_module.lifespan(app1):
        with contextlib.closing(sqlite3.connect(settings.db_path)) as conn:
            conn.execute(
                "INSERT INTO voice_profiles (id, name, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (9991, "TestVoice", "gpt.ckpt", "sovits.pth", "dummy.wav", "hello"),
            )
            conn.commit()

    app2 = FastAPI()
    async with main_module.lifespan(app2):
        with contextlib.closing(sqlite3.connect(settings.db_path)) as conn:
            row = conn.execute(
                "SELECT id, name FROM voice_profiles WHERE id = ?",
                (9991,),
            ).fetchone()
        assert row == (9991, "TestVoice")


@pytest.mark.asyncio
async def test_lifespan_shutdown_runs_when_serving_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_isolated_settings(tmp_path)
    mocks = _patch_lifespan_dependencies(monkeypatch, settings)

    app = FastAPI()
    with pytest.raises(RuntimeError, match="boom"):
        async with main_module.lifespan(app):
            raise RuntimeError("boom")

    mocks["close_sovits"].assert_awaited_once()
    mocks["drain_services"].assert_awaited_once()
    mocks["close_http"].assert_awaited_once()
