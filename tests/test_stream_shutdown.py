"""Cancelled/failed turns persist once and finish owned asynchronous cleanup."""

import asyncio
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import anyio
from fastapi import FastAPI
import pytest
from starlette.requests import ClientDisconnect

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.routers import chat as chat_router
from galgame2voice.routers.chat import sse_event_formatter
from galgame2voice.services.chat_pipelines import stream_coordinator
from galgame2voice.services.chat_pipelines.llm_pipeline import LlmStreamPipeline
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator
from galgame2voice.services.chat_service import ChatService
from galgame2voice.utils.active_turns import stop_active_turns
from galgame2voice.utils.async_tasks import gather_owned


async def _consume(stream):
    return [event async for event in stream]


async def _service(tmp_path, tokens, name="chat.db", **kwargs):
    database = tmp_path / name
    await init_db(database)
    service = ChatService(db_path=database, **kwargs)
    service._get_active_llm_adapter = AsyncMock(return_value=(
        SimpleNamespace(stream_chat=tokens, api_key="synthetic"), "test", "custom",
    ))
    service._extract_memory_safe = AsyncMock()
    return service, database


async def _rows(database, session_id, columns="role, content_chinese"):
    async with get_db(database) as conn:
        rows = await (await conn.execute(
            f"SELECT {columns} FROM messages WHERE session_id=? ORDER BY id", (session_id,),
        )).fetchall()
    return [tuple(row) for row in rows]


def _http_scope(spec_version):
    return {
        "type": "http", "asgi": {"version": "3.0", "spec_version": spec_version},
        "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/api/chat/stream", "raw_path": b"/api/chat/stream",
        "query_string": b"", "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 12345), "server": ("127.0.0.1", 8000), "root_path": "",
    }


def _chat_app(monkeypatch, stream_chat):
    monkeypatch.setattr(chat_router, "get_chat_service", lambda: SimpleNamespace(stream_chat=stream_chat))
    app = FastAPI()
    app.include_router(chat_router.router)
    return app


def _bare_coordinator(database, user):
    coordinator = StreamCoordinator.__new__(StreamCoordinator)
    coordinator.db_path, coordinator.session_id, coordinator.user_msg = database, "test", user
    coordinator.persisted_assistant, coordinator.persisted_message_id = False, None
    return coordinator


async def _database_with_question(tmp_path, name):
    database = tmp_path / name
    await init_db(database)
    async with get_db(database) as conn:
        user = await crud.add_message(conn, MessageCreate(session_id="test", role="user", content_chinese="Question"))
    return database, user


@pytest.mark.parametrize("ending", ["cancel", "error"])
async def test_partial_reply_is_persisted_exactly_once(tmp_path, ending):
    release = asyncio.Event()

    async def tokens(*args, **kwargs):
        yield '{"chinese": "已经收到的内容'
        await release.wait()
        raise RuntimeError("synthetic provider disconnect")

    service, database = await _service(tmp_path, tokens)
    cancel = asyncio.Event()
    stream = service.stream_chat("问题", session_id="partial", cancel_event=cancel)
    try:
        assert (await asyncio.wait_for(stream.__anext__(), 2))["event"] == "turn_started"
        assert (await asyncio.wait_for(stream.__anext__(), 2))["event"] == "text"
        (cancel if ending == "cancel" else release).set()
        await asyncio.wait_for(_consume(stream), 2)
        await service.aclose()
        assert await _rows(database, "partial") == [("user", "问题"), ("assistant", "已经收到的内容")]
    finally:
        release.set()
        await stream.aclose()
        await service.aclose()


async def test_stop_waits_for_upstream_finally_without_cancelling_it_twice(tmp_path):
    cleanup_started, release_cleanup, cleanup_done, cancelled_twice = (asyncio.Event() for _ in range(4))

    async def tokens(*args, **kwargs):
        try:
            yield '{"chinese": "部分回复'
            await asyncio.Event().wait()
        finally:
            cleanup_started.set()
            try:
                await release_cleanup.wait()
            except asyncio.CancelledError:
                cancelled_twice.set()
                raise
            cleanup_done.set()

    service, _ = await _service(tmp_path, tokens)
    cancel = asyncio.Event()
    stream = service.stream_chat("问题", session_id="cleanup", cancel_event=cancel)
    consumer = None
    try:
        assert (await asyncio.wait_for(stream.__anext__(), 2))["event"] == "turn_started"
        assert (await asyncio.wait_for(stream.__anext__(), 2))["event"] == "text"
        cancel.set()
        consumer = asyncio.create_task(_consume(stream))
        await asyncio.wait_for(cleanup_started.wait(), 2)
        # A loop barrier allows the coordinator to reach teardown while cleanup is gated.
        for _ in range(5):
            await asyncio.sleep(0)
        assert not consumer.done(), "stream returned while its upstream cleanup was unfinished"
        assert not cancelled_twice.is_set(), "a second cancel interrupted the upstream finally"
        release_cleanup.set()
        await asyncio.wait_for(consumer, 2)
        assert cleanup_done.is_set()
    finally:
        release_cleanup.set()
        if consumer is not None:
            await asyncio.gather(consumer, return_exceptions=True)
        await stream.aclose()
        await service.aclose()


async def test_sse_close_sets_cancel_and_closes_source():
    source_closed = asyncio.Event()

    async def source():
        try:
            yield {"event": "text", "data": {"delta_chinese": "你好"}}
            await asyncio.Event().wait()
        finally:
            source_closed.set()

    iterator = source()
    cancel = asyncio.Event()
    formatted = sse_event_formatter(iterator, cancel)
    try:
        await formatted.__anext__()
        await formatted.aclose()
        assert cancel.is_set() and source_closed.is_set()
    finally:
        await iterator.aclose()


@pytest.mark.parametrize("watcher_stops_first", [False, True])
async def test_teardown_reaps_cancelled_tasks_and_preserves_their_finally(monkeypatch, watcher_stops_first):
    started, cleanup_started, release, cleanup_done = (asyncio.Event() for _ in range(4))
    lock = asyncio.Lock()

    async def producer():
        async with lock:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleanup_started.set()
                await release.wait()
                cleanup_done.set()

    task = asyncio.create_task(producer())
    await started.wait()
    cancel = asyncio.Event()
    cancel.set()
    run = SimpleNamespace(
        stream_gen_id="test", producer_task=task, worker_task=None,
        cancel_monitor=None, cancel_event=cancel, cancel_requested=set(),
        shutdown_event=asyncio.Event(), tts_queue=asyncio.Queue(), event_queue=asyncio.Queue(),
        profiler=SimpleNamespace(print_waterfall=lambda: None),
    )
    coordinator = StreamCoordinator.__new__(StreamCoordinator)
    coordinator.persisted_assistant, coordinator.user_msg = True, None
    monkeypatch.setattr(stream_coordinator, "get_tts_scheduler", lambda: SimpleNamespace(cancel_generation=lambda _: None))
    teardown = None
    try:
        if watcher_stops_first:
            await coordinator._watch_cancel(run)
            await cleanup_started.wait()
        teardown = asyncio.create_task(coordinator._teardown(run))
        await asyncio.wait_for(cleanup_started.wait(), 1)
        for _ in range(5):
            await asyncio.sleep(0)
        assert not teardown.done(), "teardown must wait until inference cleanup releases its lock"
        assert lock.locked()
        release.set()
        await asyncio.wait_for(teardown, 1)
        assert task.done()
        assert cleanup_done.is_set(), "a repeated cancellation must not interrupt the finally block"
        assert not lock.locked()
    finally:
        release.set()
        if teardown is not None:
            await asyncio.gather(teardown, return_exceptions=True)
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_cancelled_event_pump_leaves_no_queue_or_event_waiters():
    entered = asyncio.Event()

    class ObservedQueue(asyncio.Queue):
        async def get(self):
            entered.set()
            return await super().get()

    existing = asyncio.all_tasks()
    coordinator = StreamCoordinator.__new__(StreamCoordinator)
    pump = coordinator._pump_events(SimpleNamespace(event_queue=ObservedQueue(), cancel_event=asyncio.Event()))
    consumer = asyncio.create_task(pump.__anext__())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        await pump.aclose()
        leaked = asyncio.all_tasks() - existing - {consumer}
        assert not leaked, f"stream left queue/event waiters running: {leaked}"
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        await pump.aclose()
        remaining = asyncio.all_tasks() - existing
        for task in remaining:
            task.cancel()
        if remaining:
            await asyncio.gather(*remaining, return_exceptions=True)


async def test_llm_pipeline_owns_upstream_close_after_cancel():
    cleanup_started, release, closed = (asyncio.Event() for _ in range(3))

    async def upstream(*args, **kwargs):
        try:
            yield "token"
        finally:
            cleanup_started.set()
            await release.wait()
            closed.set()

    cancel = asyncio.Event()
    pipeline = LlmStreamPipeline(adapter=SimpleNamespace(stream_chat=upstream), messages=[], model_name="test", cancel_event=cancel)
    stream = pipeline.stream_tokens()
    await stream.__anext__()
    cancel.set()
    closing = asyncio.create_task(stream.aclose())
    try:
        await cleanup_started.wait()
        assert not closing.done(), "upstream close must not be abandoned in an unowned task"
        release.set()
        await asyncio.wait_for(closing, 1)
        assert closed.is_set()
    finally:
        release.set()
        await asyncio.gather(closing, return_exceptions=True)


async def test_sse_close_propagates_source_cancellation():
    async def source():
        try:
            yield {"event": "text", "data": {}}
        finally:
            raise asyncio.CancelledError()

    formatted = sse_event_formatter(source(), asyncio.Event())
    await formatted.__anext__()
    with pytest.raises(asyncio.CancelledError):
        await formatted.aclose()


@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
async def test_real_response_disconnect_preserves_partial_history(tmp_path, monkeypatch, spec_version):
    disconnect, upstream_closed = asyncio.Event(), asyncio.Event()

    async def tokens(*args, **kwargs):
        try:
            yield '{"chinese": "断连前的回复'
            await asyncio.Event().wait()
        finally:
            upstream_closed.set()

    service, database = await _service(tmp_path, tokens, "http-disconnect.db")
    monkeypatch.setattr(chat_router, "get_chat_service", lambda: service)
    response = await chat_router.chat_stream_endpoint(chat_router.ChatRequest(prompt="问题", session_id="http-disconnect"), None)

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and b"event: text" in message.get("body", b""):
            disconnect.set()
            if spec_version == "2.4":
                raise OSError("synthetic disconnected socket")

    try:
        try:
            await asyncio.wait_for(response({"type": "http", "asgi": {"spec_version": spec_version}}, receive, send), 3)
        except ClientDisconnect:
            assert spec_version == "2.4"
        assert disconnect.is_set()
        assert upstream_closed.is_set(), "response returned before closing the provider connection"
        assert await _rows(database, "http-disconnect") == [("user", "问题"), ("assistant", "断连前的回复")]
    finally:
        await response.body_iterator.aclose()
        await service.aclose()


async def test_chat_response_start_failure_cleans_up_disconnect_monitor(monkeypatch):
    captured = {}

    async def source(**kwargs):
        yield {"event": "text", "data": {"delta_chinese": "synthetic"}}

    def stream_chat(**kwargs):
        captured["cancel_event"] = kwargs["cancel_event"]
        return source(**kwargs)

    app = _chat_app(monkeypatch, stream_chat)
    body_sent = False

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": b'{"prompt":"synthetic"}', "more_body": False}
        await asyncio.Event().wait()

    async def send(message):
        if message["type"] == "http.response.start":
            raise OSError("synthetic disconnected socket")

    before = set(asyncio.all_tasks())
    try:
        with pytest.raises(ClientDisconnect):
            await app(_http_scope("2.4"), receive, send)
        await asyncio.sleep(0)
        assert captured["cancel_event"].is_set()
        new_tasks = asyncio.all_tasks() - before
        assert not [t for t in new_tasks if "disconnect_watcher" in t.get_coro().__qualname__]
    finally:
        new_tasks = asyncio.all_tasks() - before
        for task in new_tasks:
            task.cancel()
        await asyncio.gather(*new_tasks, return_exceptions=True)


@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
async def test_chat_receive_disconnect_while_waiting_for_next_event(monkeypatch, spec_version):
    body_read = False
    first_sent, disconnected, source_closed = (asyncio.Event() for _ in range(3))

    async def source(**kwargs):
        try:
            yield {"event": "text", "data": {"delta_chinese": "synthetic"}}
            await asyncio.Event().wait()
        finally:
            source_closed.set()

    app = _chat_app(monkeypatch, source)

    async def receive():
        nonlocal body_read
        if not body_read:
            body_read = True
            return {"type": "http.request", "body": b'{"prompt":"synthetic"}', "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            first_sent.set()

    task = asyncio.create_task(app(_http_scope(spec_version), receive, send))
    try:
        await asyncio.wait_for(first_sent.wait(), 3)
        disconnected.set()
        await asyncio.wait_for(task, 3)
        assert source_closed.is_set()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("phase", ["resolving-provider", "waiting-for-first-token"])
async def test_request_scope_cancel_before_reply_prunes_only_its_user_message(tmp_path, phase):
    entered = asyncio.Event()

    async def tokens(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()
        yield "never reached"

    async def adapter(*args, **kwargs):
        if phase == "resolving-provider":
            entered.set()
            await asyncio.Event().wait()
        return SimpleNamespace(stream_chat=tokens), "test", "custom"

    service, database = await _service(tmp_path, tokens, "empty-reply.db")
    service._get_active_llm_adapter = adapter
    stream = service.stream_chat("不应留下孤立消息", session_id="empty-reply", cancel_event=asyncio.Event())
    try:
        async with anyio.create_task_group() as group:
            group.start_soon(_consume, stream)
            await entered.wait()
            group.cancel_scope.cancel()
        assert await _rows(database, "empty-reply") == []
    finally:
        await stream.aclose()
        await service.aclose()


async def test_client_disconnect_before_any_tokens_prunes_orphaned_user_message(tmp_path):
    async def hanging_stream(*args, **kwargs):
        await asyncio.sleep(5.0)
        yield '{"chinese": "never reached"}'

    service, database = await _service(tmp_path, hanging_stream, "disconnect_zero.db")
    gen = service.stream_chat(prompt="谁在吗？", session_id="test_zero_sess")
    # Pull once so setup saves the user message, then close before any token.
    gen_task = asyncio.create_task(gen.__anext__())
    await asyncio.sleep(0.05)
    gen_task.cancel()
    await asyncio.gather(gen_task, return_exceptions=True)
    await gen.aclose()
    assert await _rows(database, "test_zero_sess") == []


async def test_console_close_saves_the_reply_still_streaming(tmp_path, monkeypatch):
    """Closing the Windows console asks streaming turns to stop and waits for their history."""
    first_text_sent = asyncio.Event()

    async def tokens(*args, **kwargs):
        yield '{"chinese": "关窗前的半句'
        await asyncio.Event().wait()

    service, database = await _service(tmp_path, tokens, "console-close.db")
    monkeypatch.setattr(chat_router, "get_chat_service", lambda: service)
    response = await chat_router.chat_stream_endpoint(chat_router.ChatRequest(prompt="问题", session_id="console-close"), None)

    async def receive():
        await asyncio.Event().wait()  # The browser never disconnects first.

    async def send(message):
        if message["type"] == "http.response.body" and b"event: text" in message.get("body", b""):
            first_text_sent.set()

    serving = asyncio.create_task(response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send))
    try:
        await asyncio.wait_for(first_text_sent.wait(), 3)
        # Windows calls the console handler on a thread of its own.
        assert await asyncio.to_thread(stop_active_turns, 3) is True
        await asyncio.wait_for(serving, 3)
        assert await _rows(database, "console-close") == [("user", "问题"), ("assistant", "关窗前的半句")]
        assert await asyncio.to_thread(stop_active_turns, 0) is True, "a finished turn stays registered"
    finally:
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)
        await service.aclose()


@pytest.mark.parametrize(("prompt", "resend", "reuses"), [
    ("刚才的问题", True, True),
    # A new send that happens to repeat the text (「继续」) is a new question, not a resend.
    ("刚才的问题", False, False),
    ("另一个问题", True, False),
])
async def test_resending_a_question_left_unanswered_by_an_exit_reuses_its_row(tmp_path, prompt, resend, reuses):
    """A question whose turn died with the process is answered, not duplicated."""
    async def tokens(*args, **kwargs):
        yield '{"chinese": "这次回答了"}'

    service, database = await _service(tmp_path, tokens)
    async with get_db(database) as conn:
        left = await crud.add_message(conn, MessageCreate(
            session_id="exit", role="user", content_chinese="刚才的问题", content_japanese="", audio_url="", latency_ms=0,
        ))
    stream = service.stream_chat(prompt, session_id="exit", cancel_event=asyncio.Event(), resend=resend)
    try:
        events = await asyncio.wait_for(_consume(stream), 5)
        await service.aclose()
        started = next(e for e in events if e["event"] == "turn_started")
        rows = await _rows(database, "exit", "id, role, content_chinese, reply_to_message_id")
        if reuses:
            assert started["data"]["user_message_id"] == left.id
            assert [(r[1], r[2]) for r in rows] == [("user", "刚才的问题"), ("assistant", "这次回答了")]
            assert rows[1][3] == left.id
        else:
            assert started["data"]["user_message_id"] != left.id
            assert [(r[1], r[2]) for r in rows] == [("user", "刚才的问题"), ("user", prompt), ("assistant", "这次回答了")]
            assert rows[2][3] == rows[1][0]
    finally:
        await stream.aclose()
        await service.aclose()


async def test_assistant_commit_followed_by_cancellation_keeps_exactly_one_turn(tmp_path, monkeypatch):
    """Cancellation after SQLite commit cannot duplicate a reply or prune its user."""
    async def tokens(*args, **kwargs):
        yield '{"chinese":"Synthetic answer","japanese":""}'

    service, database = await _service(
        tmp_path, tokens, "commit-cancellation.db", tts_service=SimpleNamespace(audio_dir=tmp_path / "audio"),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
    )
    service._resolve_adapter_and_messages = AsyncMock(return_value=(
        SimpleNamespace(stream_chat=tokens, api_key="synthetic"), "synthetic", "synthetic", [],
    ))
    service._spawn_background = lambda coro: coro.close()
    monkeypatch.setattr(StreamCoordinator, "_concat_audio_chunks", AsyncMock(return_value="/audio/synthetic.wav"))

    real_add, real_commit = crud.add_message, aiosqlite.Connection.commit
    assistant_pending = False
    cancelled_after_commit = asyncio.Event()
    operation = None

    async def add_and_arm(conn, message):
        nonlocal assistant_pending
        result = await real_add(conn, message)
        if message.role == "assistant":
            assistant_pending = True
        return result

    async def commit_and_cancel(conn):
        nonlocal assistant_pending
        await real_commit(conn)
        if assistant_pending:
            assistant_pending = False
            cancelled_after_commit.set()
            operation.cancel()

    monkeypatch.setattr(crud, "add_message", add_and_arm)
    monkeypatch.setattr(aiosqlite.Connection, "commit", commit_and_cancel)
    try:
        operation = asyncio.create_task(_consume(service.stream_chat("Synthetic question", session_id="synthetic")))
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(operation, timeout=10)
        assert cancelled_after_commit.is_set(), "test did not reach the assistant's durable commit"
        assert await _rows(database, "synthetic", "role, content_chinese, audio_url") == [
            ("user", "Synthetic question", ""), ("assistant", "Synthetic answer", "/audio/synthetic.wav"),
        ]
    finally:
        if operation is not None and not operation.done():
            operation.cancel()
            await asyncio.gather(operation, return_exceptions=True)
        await service.aclose()


@pytest.mark.parametrize("partial", [False, True])
async def test_failed_assistant_commit_does_not_mark_reply_as_saved(tmp_path, monkeypatch, partial):
    database, user = await _database_with_question(tmp_path, "commit-failure.db")
    coordinator = _bare_coordinator(database, user)

    async def fail_commit(conn):
        raise sqlite3.OperationalError("synthetic commit failure")

    monkeypatch.setattr(aiosqlite.Connection, "commit", fail_commit)
    if partial:
        await coordinator._persist_partial_message("Answer", "", 0)
    else:
        with pytest.raises(sqlite3.OperationalError, match="synthetic commit failure"):
            await coordinator._persist_turn_message("Answer", "", "/audio/test.wav", 1)
    assert not coordinator.persisted_assistant
    assert coordinator.persisted_message_id is None
    assert await _rows(database, "test", "role") == [("user",)]


async def test_partial_reply_commit_followed_by_cancellation_marks_its_real_id(tmp_path, monkeypatch):
    database, user = await _database_with_question(tmp_path, "partial-cancel.db")
    coordinator = _bare_coordinator(database, user)
    real_commit = aiosqlite.Connection.commit
    operation = None

    async def commit_then_cancel(conn):
        await real_commit(conn)
        operation.cancel()

    monkeypatch.setattr(aiosqlite.Connection, "commit", commit_then_cancel)
    operation = asyncio.create_task(coordinator._persist_partial_message("Partial answer", "", 0))
    with pytest.raises(asyncio.CancelledError):
        await operation
    async with get_db(database) as conn:
        row = await (await conn.execute("SELECT id FROM messages WHERE role='assistant'")).fetchone()
    assert coordinator.persisted_assistant
    assert row is not None and coordinator.persisted_message_id == row[0]


async def test_failed_owned_group_waits_for_sibling_cleanup():
    started, fail_now, cleaning, release, closed = (asyncio.Event() for _ in range(5))

    async def failing():
        await fail_now.wait()
        raise ValueError("synthetic diagnostic failure")

    async def sibling():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            closed.set()

    tasks = [asyncio.create_task(failing()), asyncio.create_task(sibling())]
    owner = asyncio.create_task(gather_owned(tasks))
    try:
        await started.wait()
        fail_now.set()
        await asyncio.wait_for(cleaning.wait(), 3)
        assert not owner.done()
        release.set()
        with pytest.raises(ValueError, match="synthetic diagnostic"):
            await owner
        assert closed.is_set() and tasks[1].cancelled()
    finally:
        fail_now.set()
        release.set()
        await asyncio.gather(owner, *tasks, return_exceptions=True)


@pytest.mark.parametrize("body", [{}, {"resend": True}])
async def test_chat_stream_passes_the_resend_flag_to_the_turn(monkeypatch, body):
    """Only 「重新发送」 tells the turn it may answer the unanswered question row again."""
    captured = {}

    async def source():
        yield {"event": "text", "data": {"delta_chinese": "synthetic"}}

    def stream_chat(**kwargs):
        captured.update(kwargs)
        return source()

    monkeypatch.setattr(chat_router, "get_chat_service", lambda: SimpleNamespace(stream_chat=stream_chat))
    await chat_router.chat_stream_endpoint(
        chat_router.ChatRequest(prompt="继续", session_id="resend-flag", **body), None,
    )
    assert captured["resend"] is body.get("resend", False)


async def test_drain_active_services_closes_chat_service_caches_and_session_manager(tmp_path):
    """App shutdown drains an active ChatService, its TTS cache manager, and its SessionManager."""
    from galgame2voice import main as main_module
    from galgame2voice.services.tts_cache_manager import TtsCacheManager

    db = tmp_path / "drain.db"
    await init_db(db)
    cache = TtsCacheManager(cache_dir=tmp_path / "cache", db_path=str(db))
    service = ChatService(
        db_path=db,
        tts_service=SimpleNamespace(cache_manager=cache, aclose=AsyncMock()),
    )
    service.session_manager._table_name = "messages"
    chat_router.set_chat_service(service)
    try:
        await main_module._drain_active_services()
    finally:
        chat_router.set_chat_service(None)
    assert service.session_manager._table_name is None
