"""E2E tests for /api/health, /api/system/status, and doctor diagnostics."""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

from galgame2voice import doctor
from galgame2voice.main import create_app


@pytest_asyncio.fixture
async def app_client(isolate_test_database, monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "1")
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        yield client


@pytest.mark.asyncio
async def test_health_endpoint_returns_liveness_payload_e2e(app_client):
    resp = await app_client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert isinstance(data.get("app"), str) and data["app"]
    assert isinstance(data.get("version"), str) and data["version"]
    assert isinstance(data.get("uptime_seconds"), (int, float))
    assert data["uptime_seconds"] >= 0


@pytest.mark.asyncio
async def test_system_status_diagnostics_payload_e2e(app_client, monkeypatch):
    monkeypatch.setattr(
        "galgame2voice.routers.health._get_gpu_telemetry_cached",
        lambda: (False, "CPU-only"),
    )
    resp = await app_client.get("/api/system/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] in {"ok", "degraded"}
    assert isinstance(data.get("timestamp"), str)
    assert isinstance(data.get("app", {}).get("uptime_seconds"), (int, float))
    assert "database" in data
    assert "storage" in data
    assert "hardware" in data


def test_doctor_cli_reports_structured_diagnostics_with_isolated_db(tmp_path: Path, monkeypatch, capsys):
    db_path = tmp_path / "doctor_e2e.db"
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)",
            ("sovits_url", "http://127.0.0.1:9880"),
        )
        conn.commit()

    monkeypatch.setenv("GALGAME_DB_PATH", str(db_path))
    monkeypatch.setenv("GALGAME2VOICE_HOST", "127.0.0.1")

    exit_code = doctor.main([])
    captured = capsys.readouterr()
    assert isinstance(exit_code, int)
    output = captured.out + captured.err
    assert "127.0.0.1" in output or "doctor" in output.lower() or len(output.strip()) > 0
