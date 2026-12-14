"""Tests for PATCH /api/chat/sessions/{session_id} and crud.rename_session."""

from __future__ import annotations

from types import SimpleNamespace

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.database import crud
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app


@pytest.fixture
async def api(tmp_path, monkeypatch):
    db = tmp_path / "session_rename.db"
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(db))
    await init_db(db)
    async with AsyncClient(
        transport=ASGITransport(app=create_app(), raise_app_exceptions=False),
        base_url="http://127.0.0.1:8080",
    ) as client:
        yield SimpleNamespace(db=db, client=client)


async def test_patch_session_rename_persists_and_preserves_other_fields(api):
    created = await api.client.post(
        "/api/chat/sessions",
        json={
            "id": "s_rename_ok",
            "title": "初始标题",
            "custom_system_prompt": "Keep this prompt",
            "settings": {"temperature": 0.7},
        },
    )
    assert created.status_code == 200

    res = await api.client.patch(
        "/api/chat/sessions/s_rename_ok",
        json={"title": "  新的冒险标题  "},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["id"] == "s_rename_ok"
    assert body["title"] == "新的冒险标题"
    assert body["custom_system_prompt"] == "Keep this prompt"

    # Verify DB persistence directly and via GET /api/chat/sessions
    async with get_db(api.db) as conn:
        row = await crud.get_session(conn, "s_rename_ok")
    assert row is not None
    assert row.title == "新的冒险标题"
    assert row.custom_system_prompt == "Keep this prompt"

    listed = await api.client.get("/api/chat/sessions")
    assert listed.status_code == 200
    sessions_by_id = {s["id"]: s for s in listed.json()["sessions"]}
    assert sessions_by_id["s_rename_ok"]["title"] == "新的冒险标题"


async def test_patch_session_rename_max_length_boundary(api):
    created = await api.client.post("/api/chat/sessions", json={"id": "s_rename_max", "title": "old"})
    assert created.status_code == 200

    title_120 = "a" * 120
    res_ok = await api.client.patch(
        "/api/chat/sessions/s_rename_max",
        json={"title": f"  {title_120}  "},
    )
    assert res_ok.status_code == 200
    assert res_ok.json()["title"] == title_120


async def test_patch_session_rename_missing_session_returns_404(api):
    res = await api.client.patch(
        "/api/chat/sessions/s_does_not_exist",
        json={"title": "有效标题"},
    )
    assert res.status_code == 404


@pytest.mark.parametrize(
    "payload",
    [
        {"title": ""},
        {"title": "   \t\n  "},
        {"title": "x" * 121},
        {},
        {"title": None},
    ],
)
async def test_patch_session_rename_invalid_title_returns_422(api, payload):
    created = await api.client.post("/api/chat/sessions", json={"id": "s_rename_422", "title": "原标题"})
    assert created.status_code == 200

    res = await api.client.patch("/api/chat/sessions/s_rename_422", json=payload)
    assert res.status_code == 422

    # Ensure original title was not modified
    async with get_db(api.db) as conn:
        row = await crud.get_session(conn, "s_rename_422")
    assert row is not None
    assert row.title == "原标题"


async def test_crud_rename_session_direct(api):
    async with get_db(api.db) as conn:
        await crud.upsert_session(conn, "s_crud_rename", title="Before")
        updated = await crud.rename_session(conn, "s_crud_rename", "  After  ")
        missing = await crud.rename_session(conn, "s_missing_crud", "Anything")

    assert updated is not None
    assert updated["id"] == "s_crud_rename"
    assert updated["title"] == "After"
    assert missing is None
