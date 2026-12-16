"""E2E tests for chat_backup export, import, and restore roundtrip."""

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.main import create_app
from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate, VoiceProfileCreate
from galgame2voice.database.session import get_db
from galgame2voice.services.chat_backup import restore_companion_backup


def _make_client() -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=create_app()),
        base_url="http://127.0.0.1:8080",
    )


@pytest.mark.asyncio
async def test_chat_backup_export_import_roundtrip_and_dedup():
    session_id = "s_backup_1"
    async with _make_client() as client:
        async with get_db() as conn:
            vp = await crud.create_voice_profile(
                conn,
                VoiceProfileCreate(
                    name="Kanna",
                    gpt_weights_path="kanna.ckpt",
                    sovits_weights_path="kanna.pth",
                    ref_audio_path="kanna.wav",
                    prompt_text="おはよう",
                ),
            )
            vp_id = vp.id
            await crud.upsert_session(
                conn,
                session_id,
                title="Backup Route",
                voice_profile_id=vp_id,
                settings_json='{"advWindowOpacity": 80}',
            )
            await crud.add_message(
                conn,
                MessageCreate(
                    session_id=session_id,
                    role="user",
                    content_chinese="你好",
                    content_japanese="こんにちは",
                ),
            )
            await crud.add_message(
                conn,
                MessageCreate(
                    session_id=session_id,
                    role="assistant",
                    content_chinese="早安",
                    content_japanese="おはよう",
                ),
            )

        export_resp = await client.get("/api/chat/export")
        assert export_resp.status_code == 200
        backup = export_resp.json()
        assert backup["version"] >= 1
        assert len(backup["sessions"]) == 1
        assert backup["sessions"][0]["id"] == session_id
        assert len(backup["sessions"][0]["messages"]) == 2

        # Delete session, then restore via /api/chat/sessions/import
        del_resp = await client.delete(f"/api/chat/sessions/{session_id}")
        assert del_resp.status_code == 200
        assert del_resp.json()["success"] is True

        import_resp = await client.post(
            "/api/chat/import",
            json={"sessions": backup["sessions"]},
        )
        assert import_resp.status_code == 200, import_resp.text

        hist_resp = await client.get("/api/chat/history", params={"session_id": session_id})
        assert hist_resp.status_code == 200
        assert hist_resp.json()["count"] == 2

        # Re-importing the exact same backup should be rejected as conflict without duplicating messages
        dup_resp = await client.post(
            "/api/chat/import",
            json={"sessions": backup["sessions"]},
        )
        assert dup_resp.status_code == 409
        hist_after_dup = await client.get("/api/chat/history", params={"session_id": session_id})
        assert hist_after_dup.json()["count"] == 2


@pytest.mark.asyncio
async def test_chat_backup_invalid_payload_rejection_and_restore_companion():
    async with _make_client() as client:
        # Missing required 'sessions' field
        bad_missing = await client.post("/api/chat/import", json={})
        assert bad_missing.status_code == 422

        # Invalid 'sessions' type
        bad_type = await client.post("/api/chat/import", json={"sessions": "not-a-list"})
        assert bad_type.status_code == 422

    # restore_companion_backup should safely ignore empty/invalid payloads
    async with get_db() as conn:
        res_empty = await restore_companion_backup(conn, {})
        assert res_empty["restored_memories"] == 0
        assert res_empty["restored_affection"] == 0
