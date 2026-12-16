"""End-to-end API CRUD lifecycle integration tests using isolated SQLite and TestClient."""

from contextlib import closing
from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient

from galgame2voice.config import get_settings
from galgame2voice.main import create_app


def _make_client() -> TestClient:
    app = create_app()
    return TestClient(app, base_url="http://127.0.0.1:8080")


def test_chat_session_crud_lifecycle_persists_in_sqlite():
    """Create, list, rename, export, and delete a chat session end-to-end."""
    with _make_client() as client:
        # 1. Create
        create_resp = client.post(
            "/api/chat/sessions",
            json={"id": "sess-crud-1", "title": "Initial Title"},
        )
        assert create_resp.status_code == 200
        created = create_resp.json()["session"]
        assert created["id"] == "sess-crud-1"
        assert created["title"] == "Initial Title"

        # 2. List
        list_resp = client.get("/api/chat/sessions")
        assert list_resp.status_code == 200
        sessions = list_resp.json()["sessions"]
        assert any(s["id"] == "sess-crud-1" and s["title"] == "Initial Title" for s in sessions)

        # 3. Rename (PATCH)
        patch_resp = client.patch(
            "/api/chat/sessions/sess-crud-1",
            json={"title": "Renamed Title"},
        )
        assert patch_resp.status_code == 200
        assert patch_resp.json()["title"] == "Renamed Title"

        # 4. Verify persistence directly in isolated SQLite
        db_path = Path(get_settings().data_dir) / "galgame2voice.db"
        with closing(sqlite3.connect(db_path)) as conn:
            row = conn.execute(
                "SELECT title FROM sessions WHERE id = ?",
                ("sess-crud-1",),
            ).fetchone()
        assert row is not None
        assert row[0] == "Renamed Title"

        # 5. Export includes the renamed session
        export_resp = client.get("/api/chat/export")
        assert export_resp.status_code == 200
        exported_ids = [s["id"] for s in export_resp.json().get("sessions", [])]
        assert "sess-crud-1" in exported_ids

        # 6. Delete
        del_resp = client.delete("/api/chat/sessions/sess-crud-1")
        assert del_resp.status_code == 200

        # 7. Confirm removed from list and DB
        list_after = client.get("/api/chat/sessions")
        assert list_after.status_code == 200
        assert all(s["id"] != "sess-crud-1" for s in list_after.json()["sessions"])

        with closing(sqlite3.connect(db_path)) as conn:
            row_after = conn.execute(
                "SELECT id FROM sessions WHERE id = ?",
                ("sess-crud-1",),
            ).fetchone()
        assert row_after is None


def test_voice_profile_crud_lifecycle():
    """Create, read, update, and delete a voice profile end-to-end."""
    with _make_client() as client:
        # 1. Create
        create_resp = client.post(
            "/api/voice/profiles",
            json={
                "name": "CRUD Test Voice",
                "gpt_weights_path": "models/gpt/test.ckpt",
                "sovits_weights_path": "models/sovits/test.pth",
                "ref_audio_path": "refs/test.wav",
                "prompt_text": "こんにちは",
                "prompt_lang": "ja",
            },
        )
        assert create_resp.status_code in (200, 201)
        profile = create_resp.json()
        profile_id = profile["id"]
        assert profile["name"] == "CRUD Test Voice"

        # 2. List
        list_resp = client.get("/api/voice/profiles")
        assert list_resp.status_code == 200
        assert any(p["id"] == profile_id for p in list_resp.json()["profiles"])

        # 3. Get by ID
        get_resp = client.get(f"/api/voice/profiles/{profile_id}")
        assert get_resp.status_code == 200
        assert get_resp.json()["profile"]["name"] == "CRUD Test Voice"

        # 4. Update (PUT)
        put_resp = client.put(
            f"/api/voice/profiles/{profile_id}",
            json={"name": "CRUD Updated Voice", "prompt_text": "おはよう"},
        )
        assert put_resp.status_code == 200
        updated_profile = put_resp.json().get("profile", put_resp.json())
        assert updated_profile["name"] == "CRUD Updated Voice"
        assert updated_profile["prompt_text"] == "おはよう"

        # 5. Delete
        del_resp = client.delete(f"/api/voice/profiles/{profile_id}")
        assert del_resp.status_code == 200

        # 6. Get after delete returns 404
        get_after = client.get(f"/api/voice/profiles/{profile_id}")
        assert get_after.status_code == 404
