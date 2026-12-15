"""Tests for POST /api/chat/sessions/{session_id}/fork and crud.fork_session."""

from __future__ import annotations

import json
from types import SimpleNamespace

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate, VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app


@pytest.fixture
async def api(tmp_path, monkeypatch):
    db = tmp_path / "session_fork.db"
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(db))
    await init_db(db)
    async with AsyncClient(
        transport=ASGITransport(app=create_app(), raise_app_exceptions=False),
        base_url="http://127.0.0.1:8080",
    ) as client:
        yield SimpleNamespace(db=db, client=client)


async def _seed_two_turn_session(db, session_id: str = "s_orig", title: str = "天台红茶约定"):
    async with get_db(db) as conn:
        profile = await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(
                name=f"支线测试角色_{session_id}",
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
            title=title,
            voice_profile_id=profile.id,
            custom_system_prompt="保持温柔语气",
            settings_json=json.dumps({"voiceProfileId": profile.id, "temperature": 0.65}),
            update_voice_binding=True,
        )
        u1 = await crud.add_message(
            conn,
            MessageCreate(session_id=session_id, role="user", content_chinese="去天台喝茶吗？"),
        )
        a1 = await crud.add_message(
            conn,
            MessageCreate(
                session_id=session_id,
                role="assistant",
                content_chinese="好呀，现在走吧。",
                content_japanese="いいよ、今行こう。",
                audio_url="/audio/a1.wav",
                lines=[{
                    "index": 0,
                    "zh": "好呀，现在走吧。",
                    "ja": "いいよ、今行こう。",
                    "emotion": "happy",
                    "act": {},
                    "audio": {
                        "status": "ready",
                        "chunks": [{"index": 0, "line": 0, "audio_url": "/audio/a1.wav", "sentence": "いいよ、今行こう。"}],
                    },
                }],
                reply_to_message_id=u1.id,
            ),
        )
        u2 = await crud.add_message(
            conn,
            MessageCreate(session_id=session_id, role="user", content_chinese="我带了抹茶蛋糕。"),
        )
        a2 = await crud.add_message(
            conn,
            MessageCreate(
                session_id=session_id,
                role="assistant",
                content_chinese="太棒了，我最喜欢抹茶。",
                content_japanese="やった、抹茶が一番好き。",
                audio_url="/audio/a2.wav",
                lines=[{
                    "index": 0,
                    "zh": "太棒了，我最喜欢抹茶。",
                    "ja": "やった、抹茶が一番好き。",
                    "emotion": "happy",
                    "act": {},
                    "audio": {
                        "status": "ready",
                        "chunks": [{"index": 0, "line": 0, "audio_url": "/audio/a2.wav", "sentence": "やった、抹茶が一番好き。"}],
                    },
                }],
                reply_to_message_id=u2.id,
            ),
        )
    return profile, [u1, a1, u2, a2]


async def test_fork_session_at_mid_history_truncates_remaps_and_preserves_source(api):
    profile, [u1, a1, _u2, _a2] = await _seed_two_turn_session(api.db)

    res = await api.client.post(
        "/api/chat/sessions/s_orig/fork",
        json={"up_to_message_id": a1.id},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["source_session_id"] == "s_orig"
    assert body["up_to_message_id"] == a1.id
    assert body["copied_messages"] == 2
    fork_sess = body["session"]
    assert fork_sess["id"] != "s_orig"
    assert fork_sess["title"] == "天台红茶约定 · 分支"
    assert fork_sess["voice_profile_id"] == profile.id
    assert fork_sess["custom_system_prompt"] == "保持温柔语气"
    assert fork_sess["settings"]["temperature"] == 0.65
    assert fork_sess["message_count"] == 2

    # Verify remapped reply_to_message_id and intact lines_json in DB
    id_map = {int(k): int(v) for k, v in body["message_id_map"].items()}
    assert set(id_map.keys()) == {u1.id, a1.id}

    async with get_db(api.db) as conn:
        fork_msgs = await crud.get_recent_messages(conn, fork_sess["id"], limit=20)
        orig_msgs = await crud.get_recent_messages(conn, "s_orig", limit=20)
        lookup = await crud.lookup_turn_reply(conn, fork_sess["id"], id_map[u1.id])

    assert len(orig_msgs) == 4, "source session must remain untouched"
    assert len(fork_msgs) == 2
    assert fork_msgs[0].id == id_map[u1.id]
    assert fork_msgs[1].id == id_map[a1.id]
    assert fork_msgs[1].reply_to_message_id == id_map[u1.id]
    assert fork_msgs[1].content_japanese == "いいよ、今行こう。"
    assert fork_msgs[1].audio_url == "/audio/a1.wav"
    assert lookup == {
        "session_id": fork_sess["id"],
        "user_message_id": id_map[u1.id],
        "status": "ready",
        "message_id": id_map[a1.id],
    }

    # Forked session is immediately queryable via GET /api/chat/history with intact lines
    hist = await api.client.get(f"/api/chat/history?session_id={fork_sess['id']}&limit=50")
    assert hist.status_code == 200
    hist_msgs = hist.json()["messages"]
    assert len(hist_msgs) == 2
    assert hist_msgs[1]["lines"][0]["zh"] == "好呀，现在走吧。"


async def test_fork_session_full_copy_and_custom_title(api):
    await _seed_two_turn_session(api.db, session_id="s_full", title="星海灯塔")

    res = await api.client.post(
        "/api/chat/sessions/s_full/fork",
        json={"title": "  另一条星海路线  "},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["copied_messages"] == 4
    assert body["session"]["title"] == "另一条星海路线"


async def test_fork_session_long_source_title_stays_within_120_chars(api):
    long_title = "星" * 120
    await _seed_two_turn_session(api.db, session_id="s_long_title", title=long_title)

    res = await api.client.post("/api/chat/sessions/s_long_title/fork", json={})
    assert res.status_code == 200
    fork_title = res.json()["session"]["title"]
    assert len(fork_title) <= 120
    assert fork_title.endswith(" · 分支")


async def test_fork_session_missing_session_or_foreign_anchor_returns_404(api):
    _, [u1, _a1, _u2, _a2] = await _seed_two_turn_session(api.db, session_id="s_one")
    await _seed_two_turn_session(api.db, session_id="s_two")

    r_missing = await api.client.post("/api/chat/sessions/s_nonexistent/fork", json={})
    assert r_missing.status_code == 404

    r_foreign = await api.client.post(
        "/api/chat/sessions/s_two/fork",
        json={"up_to_message_id": u1.id},
    )
    assert r_foreign.status_code == 404

    r_missing_msg = await api.client.post(
        "/api/chat/sessions/s_one/fork",
        json={"up_to_message_id": 999999},
    )
    assert r_missing_msg.status_code == 404

    # Verify no partial/orphan forked session was created on error
    listed = await api.client.get("/api/chat/sessions")
    assert {s["id"] for s in listed.json()["sessions"]} == {"s_one", "s_two"}


@pytest.mark.parametrize(
    "payload",
    [
        {"title": ""},
        {"title": "   "},
        {"title": "x" * 121},
        {"up_to_message_id": 0},
        {"up_to_message_id": -5},
    ],
)
async def test_fork_session_invalid_payload_returns_422(api, payload):
    await _seed_two_turn_session(api.db, session_id="s_422")
    res = await api.client.post("/api/chat/sessions/s_422/fork", json=payload)
    assert res.status_code == 422
