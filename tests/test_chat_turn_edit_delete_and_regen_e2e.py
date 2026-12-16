"""E2E tests for chat turn CRUD, history recalculation, fork truncation, and turn-reply regeneration."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from types import SimpleNamespace

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate, VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app


@pytest.fixture
async def api(tmp_path, monkeypatch):
    db = tmp_path / "chat_turn_e2e.db"
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(db))
    await init_db(db)
    async with AsyncClient(
        transport=ASGITransport(app=create_app(), raise_app_exceptions=False),
        base_url="http://127.0.0.1:8080",
    ) as client:
        yield SimpleNamespace(db=db, client=client)


async def _seed_dialogue(db, session_id: str = "s_turn_e2e"):
    async with get_db(db) as conn:
        profile = await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(
                name="测试角色",
                gpt_weights_path="models/g.ckpt",
                sovits_weights_path="models/s.pth",
                ref_audio_path="ref.wav",
                prompt_text="こんにちは",
                prompt_lang="ja",
            ),
        )
        await crud.upsert_session(
            conn,
            session_id=session_id,
            title="多轮对话测试",
            voice_profile_id=profile.id,
            settings_json=json.dumps({"voiceProfileId": profile.id}),
            update_voice_binding=True,
        )
        u1 = await crud.add_message(
            conn,
            MessageCreate(session_id=session_id, role="user", content_chinese="今天天气真好。"),
        )
        a1 = await crud.add_message(
            conn,
            MessageCreate(
                session_id=session_id,
                role="assistant",
                content_chinese="是啊，一起去散步吧。",
                content_japanese="そうだね、一緒に散歩しよう。",
                reply_to_message_id=u1.id,
            ),
        )
        u2 = await crud.add_message(
            conn,
            MessageCreate(session_id=session_id, role="user", content_chinese="好啊，去公园吗？"),
        )
        a2 = await crud.add_message(
            conn,
            MessageCreate(
                session_id=session_id,
                role="assistant",
                content_chinese="嗯，公园的樱花应该开了。",
                content_japanese="うん、公園の桜が咲いているはずだよ。",
                reply_to_message_id=u2.id,
            ),
        )
    return SimpleNamespace(profile=profile, u1=u1, a1=a1, u2=u2, a2=a2)


@pytest.mark.asyncio
async def test_delete_turn_recalculates_history_cleanly(api):
    seeded = await _seed_dialogue(api.db, "s_delete_turn")

    resp = await api.client.get("/api/chat/history", params={"session_id": "s_delete_turn"})
    assert resp.status_code == 200
    assert [m["id"] for m in resp.json()["messages"]] == [
        seeded.u1.id,
        seeded.a1.id,
        seeded.u2.id,
        seeded.a2.id,
    ]

    async with get_db(api.db) as conn:
        await crud.delete_message(conn, seeded.u2.id)
        await crud.delete_message(conn, seeded.a2.id)

    resp_after = await api.client.get("/api/chat/history", params={"session_id": "s_delete_turn"})
    assert resp_after.status_code == 200
    msgs_after = resp_after.json()["messages"]
    assert [m["id"] for m in msgs_after] == [seeded.u1.id, seeded.a1.id]

    with contextlib.closing(sqlite3.connect(api.db)) as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id = ?",
            ("s_delete_turn",),
        ).fetchone()[0]
        assert count == 2


@pytest.mark.asyncio
async def test_regenerate_turn_does_not_duplicate_user_message(api):
    seeded = await _seed_dialogue(api.db, "s_regen_turn")

    ready = await api.client.get(
        "/api/chat/turn-reply",
        params={"session_id": "s_regen_turn", "user_message_id": seeded.u2.id},
    )
    assert ready.status_code == 200
    assert ready.json()["status"] == "ready"
    assert ready.json()["message_id"] == seeded.a2.id

    async with get_db(api.db) as conn:
        await crud.delete_message(conn, seeded.a2.id)

    missing = await api.client.get(
        "/api/chat/turn-reply",
        params={"session_id": "s_regen_turn", "user_message_id": seeded.u2.id},
    )
    assert missing.status_code == 200
    assert missing.json()["status"] == "unanswered"

    async with get_db(api.db) as conn:
        regen_a2 = await crud.add_message(
            conn,
            MessageCreate(
                session_id="s_regen_turn",
                role="assistant",
                content_chinese="或者去海边吹吹风也不错。",
                content_japanese="それとも海辺で風に当たるのもいいね。",
                reply_to_message_id=seeded.u2.id,
            ),
        )

    ready_again = await api.client.get(
        "/api/chat/turn-reply",
        params={"session_id": "s_regen_turn", "user_message_id": seeded.u2.id},
    )
    assert ready_again.status_code == 200
    assert ready_again.json()["status"] == "ready"
    assert ready_again.json()["message_id"] == regen_a2.id

    history = await api.client.get("/api/chat/history", params={"session_id": "s_regen_turn"})
    assert history.status_code == 200
    msgs = history.json()["messages"]
    user_msgs = [m for m in msgs if m["role"] == "user"]
    assert [m["id"] for m in user_msgs] == [seeded.u1.id, seeded.u2.id]
    assert [m["id"] for m in msgs] == [seeded.u1.id, seeded.a1.id, seeded.u2.id, regen_a2.id]


@pytest.mark.asyncio
async def test_fork_at_turn_and_clear_history_preserve_isolation(api):
    seeded = await _seed_dialogue(api.db, "s_fork_src")

    fork_resp = await api.client.post(
        "/api/chat/sessions/s_fork_src/fork",
        json={"up_to_message_id": seeded.a1.id, "title": "分支一"},
    )
    assert fork_resp.status_code == 200
    fork_id = fork_resp.json()["session"]["id"]

    fork_hist = await api.client.get("/api/chat/history", params={"session_id": fork_id})
    assert fork_hist.status_code == 200
    assert len(fork_hist.json()["messages"]) == 2

    clear_resp = await api.client.delete("/api/chat/history", params={"session_id": "s_fork_src"})
    assert clear_resp.status_code == 200

    src_hist = await api.client.get("/api/chat/history", params={"session_id": "s_fork_src"})
    assert src_hist.status_code == 200
    assert src_hist.json()["messages"] == []

    fork_hist_after = await api.client.get("/api/chat/history", params={"session_id": fork_id})
    assert fork_hist_after.status_code == 200
    assert len(fork_hist_after.json()["messages"]) == 2
