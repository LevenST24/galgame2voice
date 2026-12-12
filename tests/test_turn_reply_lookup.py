"""Turn reply linkage (reply_to_message_id) and the turn-reply status lookup endpoint."""

import asyncio
from contextlib import closing
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.database import crud
from galgame2voice.database.migrations import CURRENT_SCHEMA_VERSION, run_schema_migrations
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.services.chat_service import ChatService


@pytest.fixture
async def lookup_db(tmp_path, monkeypatch):
    db_path = tmp_path / "lookup_test.db"
    await init_db(db_path)
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(db_path))
    return db_path


@pytest.fixture
async def client(lookup_db):
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as http:
        yield http


async def _add(db, session_id, role, text, reply_to=None):
    async with get_db(db) as conn:
        return await crud.add_message(conn, MessageCreate(
            session_id=session_id, role=role, content_chinese=text, reply_to_message_id=reply_to))


async def test_lookup_status_gone(lookup_db, client):
    user_msg = await _add(lookup_db, "sess_gone", "user", "删除测试")
    async with get_db(lookup_db) as conn:
        await crud.delete_message(conn, user_msg.id)
    for message_id in (user_msg.id, 999999):
        resp = await client.get(f"/api/chat/turn-reply?session_id=sess_gone&user_message_id={message_id}")
        assert resp.status_code == 200
        assert resp.json()["status"] == "gone"


async def test_lookup_cross_session_isolation(lookup_db, client):
    """Another session's valid user message ID is gone and leaks nothing about that record."""
    user_msg_a = await _add(lookup_db, "session_A", "user", "隐私提问")
    await _add(lookup_db, "session_A", "assistant", "隐私回答", user_msg_a.id)
    resp = await client.get(f"/api/chat/turn-reply?session_id=session_B&user_message_id={user_msg_a.id}")
    assert resp.status_code == 200
    data = resp.json()
    assert (data["status"], data["session_id"]) == ("gone", "session_B")
    assert "message_id" not in data


@pytest.mark.parametrize("query", [
    "session_id=&user_message_id=1", "session_id=%20%20%20&user_message_id=1",
    "session_id=valid&user_message_id=0", "session_id=valid&user_message_id=-5",
])
async def test_lookup_validation_and_errors(client, query):
    assert (await client.get(f"/api/chat/turn-reply?{query}")).status_code == 422


async def test_migration_idempotency_and_schema_version(lookup_db):
    """Schema version remains 7, migrations can run repeatedly without altering existing rows."""
    async with get_db(lookup_db) as conn:
        assert await run_schema_migrations(conn) == CURRENT_SCHEMA_VERSION == 7
        assert await run_schema_migrations(conn) == CURRENT_SCHEMA_VERSION == 7
        await crud.get_or_create_session(conn, "legacy")
        await conn.execute("INSERT INTO messages (session_id, role, content_chinese) VALUES ('legacy', 'assistant', '旧数据');")
        rows = await (await conn.execute("SELECT reply_to_message_id FROM messages WHERE session_id='legacy';")).fetchall()
        assert rows[0][0] is None


async def test_legacy_v0_migration_without_reply_to_column(tmp_path):
    """A user_version=0 messages table without reply_to_message_id upgrades without premature index creation."""
    v0_path = tmp_path / "legacy_v0.db"
    with closing(sqlite3.connect(str(v0_path))) as sync_conn:
        sync_conn.executescript("""
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY, channel TEXT NOT NULL DEFAULT 'web', user_id TEXT NOT NULL DEFAULT '',
                voice_profile_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                role TEXT NOT NULL, content_chinese TEXT NOT NULL, content_japanese TEXT NOT NULL DEFAULT '',
                audio_url TEXT NOT NULL DEFAULT '', latency_ms INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            PRAGMA user_version = 0;
        """)
        sync_conn.commit()
    async with get_db(v0_path) as conn:
        assert await run_schema_migrations(conn) == CURRENT_SCHEMA_VERSION == 7
        cols = {row["name"] for row in await (await conn.execute("PRAGMA table_info(messages);")).fetchall()}
        assert "reply_to_message_id" in cols
        indices = {row["name"] for row in await (await conn.execute("PRAGMA index_list(messages);")).fetchall()}
        assert "idx_messages_session_reply_to" in indices


async def test_sequential_status_transition_ready_to_gone_on_clear(lookup_db):
    user_msg = await _add(lookup_db, "sess_seq", "user", "顺序测试")
    asst_msg = await _add(lookup_db, "sess_seq", "assistant", "回答", user_msg.id)
    async with get_db(lookup_db) as conn:
        lookup_before = await crud.lookup_turn_reply(conn, "sess_seq", user_msg.id)
        assert (lookup_before["status"], lookup_before["message_id"]) == ("ready", asst_msg.id)
        await crud.clear_session_messages(conn, "sess_seq")
        assert (await crud.lookup_turn_reply(conn, "sess_seq", user_msg.id))["status"] == "gone"


async def test_stream_chat_turn_started_and_interrupted_reply_link(tmp_path):
    """turn_started carries user_message_id before any line; an interrupted reply still links to it."""
    database = tmp_path / "stream_link.db"
    await init_db(database)
    release_hang = asyncio.Event()

    async def fake_stream_tokens(*args, **kwargs):
        yield '{"chinese": "你好啊", "japanese": "こんにちは", "lines": [{"zh": "你好啊", "ja": "こんにちは", "emotion": "happy"}]}'
        await release_hang.wait()

    service = ChatService(db_path=database)
    service._get_active_llm_adapter = AsyncMock(return_value=(
        SimpleNamespace(stream_chat=fake_stream_tokens, api_key="synthetic"), "test", "custom"))
    service._extract_memory_safe = AsyncMock()
    cancel = asyncio.Event()
    stream = service.stream_chat("测试问题", session_id="stream_sess", cancel_event=cancel)
    try:
        turn_started_ev = await asyncio.wait_for(stream.__anext__(), 2)
        assert turn_started_ev["event"] == "turn_started"
        user_msg_id = turn_started_ev["data"]["user_message_id"]
        assert isinstance(user_msg_id, int) and user_msg_id > 0
        assert turn_started_ev["data"]["session_id"] == "stream_sess"
        while (await asyncio.wait_for(stream.__anext__(), 2)).get("event") != "line":
            pass
        cancel.set()
        async for _ in stream:
            pass
        async with get_db(database) as conn:
            rows = await (await conn.execute(
                "SELECT id, role, reply_to_message_id FROM messages WHERE session_id='stream_sess' ORDER BY id"
            )).fetchall()
            assert len(rows) >= 2
            assert (rows[0]["role"], rows[0]["id"]) == ("user", user_msg_id)
            assert (rows[1]["role"], rows[1]["reply_to_message_id"]) == ("assistant", user_msg_id)
            lookup = await crud.lookup_turn_reply(conn, "stream_sess", user_msg_id)
            assert (lookup["status"], lookup["message_id"]) == ("ready", rows[1]["id"])
    finally:
        release_hang.set()
        await stream.aclose()
        await service.aclose()


async def test_import_chat_does_not_populate_reply_to_link(lookup_db, client):
    """Importing a portable backup does not link old reply_to IDs to new DB records."""
    resp = await client.post("/api/chat/import", json={"sessions": [{
        "id": "s_import_test1", "title": "导入测试", "settings": {}, "createdAt": 1700000000000, "updatedAt": 1700000000000,
        "messages": [
            {"role": "user", "content": "历史用户", "japanese": "", "ts": 1700000000000},
            {"role": "assistant", "content": "历史回复", "japanese": "", "ts": 1700000001000},
        ],
    }]})
    assert resp.status_code == 200
    async with get_db(lookup_db) as conn:
        rows = await (await conn.execute(
            "SELECT id, role, reply_to_message_id FROM messages WHERE session_id='s_import_test1' ORDER BY id"
        )).fetchall()
    assert len(rows) == 2
    assert (rows[1]["role"], rows[1]["reply_to_message_id"]) == ("assistant", None)


async def test_retry_while_first_turn_in_flight_adopts_saved_reply(tmp_path):
    """
    When a dropped client resends with retry_of_message_id while the original
    turn is still running, the retry waits on the session turn lock and adopts
    the reply saved by the first turn instead of duplicating the question.
    """
    database = tmp_path / "retry_in_flight.db"
    await init_db(database)

    release_first = asyncio.Event()
    calls = 0

    async def fake_stream_tokens(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            await release_first.wait()
        yield f'{{"chinese": "第{calls}次回答", "japanese": "返答{calls}", "lines": [{{"zh": "第{calls}次回答", "ja": "返答{calls}", "emotion": "happy"}}]}}'

    service = ChatService(db_path=database)
    service._get_active_llm_adapter = AsyncMock(return_value=(
        SimpleNamespace(stream_chat=fake_stream_tokens, api_key="synthetic"), "test", "custom",
    ))
    service._extract_memory_safe = AsyncMock()

    async def drain(gen):
        return [ev async for ev in gen]

    first = service.stream_chat("今天去哪里玩？", session_id="race_sess")
    first_task = None
    try:
        started = await asyncio.wait_for(first.__anext__(), 2)
        assert started["event"] == "turn_started"
        user_msg_id = started["data"]["user_message_id"]

        first_task = asyncio.create_task(drain(first))
        retry_task = asyncio.create_task(drain(service.stream_chat(
            "今天去哪里玩？",
            session_id="race_sess",
            retry_of_message_id=user_msg_id,
        )))
        await asyncio.sleep(0.05)

        release_first.set()
        _, retry_events = await asyncio.gather(first_task, retry_task)

        assert calls == 1
        assert [ev["event"] for ev in retry_events] == ["done"]
        done_data = retry_events[0]["data"]
        assert done_data["chinese"] == "第1次回答"
        assert done_data["japanese"] == "返答1"
        assert isinstance(done_data["message_id"], int) and done_data["message_id"] > user_msg_id
        assert isinstance(done_data["lines"], list) and len(done_data["lines"]) == 1

        async with get_db(database) as conn:
            rows = await (await conn.execute(
                "SELECT id, role, content_chinese, reply_to_message_id FROM messages WHERE session_id='race_sess' ORDER BY id"
            )).fetchall()
        assert [(r["role"], r["content_chinese"], r["reply_to_message_id"]) for r in rows] == [
            ("user", "今天去哪里玩？", None),
            ("assistant", "第1次回答", user_msg_id),
        ]
    finally:
        release_first.set()
        if first_task is not None and not first_task.done():
            await first_task
        await first.aclose()
        await service.aclose()


async def test_lookup_unanswered_after_process_restart(lookup_db):
    """
    The app was closed while a reply's voice was still being made: the question row was
    committed at turn start and the reply row never was. No turn for the session runs in
    this process, so the reply can never arrive and the lookup must not say 'pending'.
    """
    async with get_db(lookup_db) as conn:
        user_msg = await crud.add_message(conn, MessageCreate(
            session_id="sess_killed", role="user", content_chinese="你好"
        ))

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        resp = await client.get(f"/api/chat/turn-reply?session_id=sess_killed&user_message_id={user_msg.id}")
    assert resp.status_code == 200
    assert resp.json() == {"session_id": "sess_killed", "user_message_id": user_msg.id, "status": "unanswered"}


async def test_lookup_pending_while_turn_runs(lookup_db):
    """A turn that still owns the session may yet commit its reply, so it stays 'pending'."""
    from galgame2voice.services.chat_pipelines.turn_ownership import _turn_lock

    async with get_db(lookup_db) as conn:
        user_msg = await crud.add_message(conn, MessageCreate(
            session_id="sess_live", role="user", content_chinese="你好"
        ))

    app = create_app()
    lock = _turn_lock(lookup_db, "sess_live")
    async with lock:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
            resp = await client.get(f"/api/chat/turn-reply?session_id=sess_live&user_message_id={user_msg.id}")
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"
