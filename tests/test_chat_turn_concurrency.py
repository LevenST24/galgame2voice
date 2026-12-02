"""Concurrent chat turns must not interleave one session's persisted history."""

import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from galgame2voice.database import crud
from galgame2voice.database.session import get_db, init_db
from galgame2voice.routers.chat import ChatRequest, chat_stream_endpoint, set_chat_service
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.voice_manager import VoiceManager
from tests.test_chat_streaming_m4 import MockStreamingLLMAdapter

BOTH_TURNS = [("user", "A"), ("assistant", "answer to A"), ("user", "B"), ("assistant", "answer to B")]


@pytest.fixture
async def concurrent_chat(tmp_path):
    database = tmp_path / "concurrent-chat.db"
    await init_db(database)
    entered = {name: asyncio.Event() for name in ("A", "B")}
    release_a = asyncio.Event()
    contexts = {}

    async def stream_tokens(messages, **kwargs):
        history = [(message.role, message.content) for message in messages if message.role != "system"]
        prompt = [content for role, content in history if role == "user"][-1]
        contexts[prompt] = history
        entered[prompt].set()
        if prompt == "A":
            await release_a.wait()
        yield json.dumps({"chinese": f"answer to {prompt}", "japanese": ""})

    service = ChatService(db_path=database)
    service._get_active_llm_adapter = AsyncMock(return_value=(
        SimpleNamespace(stream_chat=stream_tokens, api_key="synthetic"), "test", "custom",
    ))
    service._extract_memory_safe = AsyncMock()

    async def run(prompt, session):
        return [event async for event in service.stream_chat(prompt, session_id=session)]

    async def rows(session):
        async with get_db(database) as conn:
            result = await (await conn.execute(
                "SELECT role, content_chinese FROM messages WHERE session_id=? ORDER BY id", (session,),
            )).fetchall()
        return [(row[0], row[1]) for row in result]

    yield SimpleNamespace(service=service, entered=entered, release_a=release_a, contexts=contexts, run=run, rows=rows)
    release_a.set()
    await service.aclose()


_DEFAULT_SECOND = object()


@asynccontextmanager
async def _blocked_shared_turn(stack, second_factory=_DEFAULT_SECOND, *, expect_blocked=True):
    """Hold turn A on session 'shared', optionally start turn B, and cancel/gather both on exit."""
    first = asyncio.create_task(stack.run("A", "shared"))
    second = None
    try:
        await asyncio.wait_for(stack.entered["A"].wait(), 5)
        if second_factory is not None:
            coro = stack.run("B", "shared") if second_factory is _DEFAULT_SECOND else second_factory()
            second = asyncio.create_task(coro)
            if expect_blocked:
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(stack.entered["B"].wait(), 0.3)
        yield first, second
    finally:
        stack.release_a.set()
        for task in (first, second):
            if task and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (first, second) if task), return_exceptions=True)


async def _finish_a_then_run_b(stack, first):
    stack.release_a.set()
    await asyncio.wait_for(first, 10)
    await asyncio.wait_for(stack.run("B", "shared"), 10)
    assert await stack.rows("shared") == BOTH_TURNS


async def test_queued_turn_does_not_recreate_deleted_session(concurrent_chat):
    stack = concurrent_chat
    async with _blocked_shared_turn(stack) as (first, second):
        async with get_db(stack.service.db_path) as conn:
            assert await crud.delete_session(conn, "shared")
        stack.release_a.set()
        _, result = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), 10)
        assert any(event["event"] == "error" and "对话已被删除" in event["data"]["error"] for event in result)
        async with get_db(stack.service.db_path) as conn:
            assert await crud.get_session(conn, "shared") is None
        assert await stack.rows("shared") == []
        assert not stack.entered["B"].is_set()


async def test_same_session_turns_do_not_overlap_or_misorder(concurrent_chat):
    stack = concurrent_chat
    async with _blocked_shared_turn(stack) as (first, second):
        assert await stack.rows("shared") == [("user", "A")]
        stack.release_a.set()
        await asyncio.wait_for(asyncio.gather(first, second), 10)
        assert await stack.rows("shared") == BOTH_TURNS
        assert [role for role, _ in stack.contexts["B"]] == ["user", "assistant", "user"]


async def test_cancelled_turn_releases_same_session_after_cleanup(concurrent_chat):
    stack = concurrent_chat
    async with _blocked_shared_turn(stack) as (first, second):
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        await asyncio.wait_for(second, 10)
        assert await stack.rows("shared") == [("user", "B"), ("assistant", "answer to B")]
        assert stack.contexts["B"] == [("user", "B")]


async def test_different_sessions_are_allowed_to_run_concurrently(concurrent_chat):
    stack = concurrent_chat
    first = asyncio.create_task(stack.run("A", "one"))
    second = None
    try:
        await asyncio.wait_for(stack.entered["A"].wait(), 5)
        second = asyncio.create_task(stack.run("B", "two"))
        await asyncio.wait_for(stack.entered["B"].wait(), 5)
        await asyncio.wait_for(second, 10)
        assert not first.done()
    finally:
        stack.release_a.set()
        await asyncio.gather(*(task for task in (first, second) if task), return_exceptions=True)


async def test_cancelling_waiter_does_not_cancel_the_active_turn(concurrent_chat):
    stack = concurrent_chat
    async with _blocked_shared_turn(stack) as (first, second):
        second.cancel()
        assert isinstance((await asyncio.gather(second, return_exceptions=True))[0], asyncio.CancelledError)
        assert not first.done()
        await _finish_a_then_run_b(stack, first)


async def test_unconsumed_stream_does_not_reserve_its_session(concurrent_chat):
    stack = concurrent_chat
    unconsumed = stack.service.stream_chat("A", session_id="shared")
    try:
        await asyncio.wait_for(stack.run("B", "shared"), 10)
        assert stack.entered["B"].is_set()
    finally:
        await unconsumed.aclose()


async def test_waiting_stream_stops_when_cancel_event_is_set(concurrent_chat):
    stack = concurrent_chat
    cancelled = asyncio.Event()
    stream = stack.service.stream_chat("B", session_id="shared", cancel_event=cancelled)

    async def consume():
        return [event async for event in stream]

    try:
        async with _blocked_shared_turn(stack, consume, expect_blocked=False) as (first, second):
            await asyncio.sleep(0.1)
            cancelled.set()
            await asyncio.wait_for(second, 2)
            assert not stack.entered["B"].is_set()
            assert await stack.rows("shared") == [("user", "A")]
            await _finish_a_then_run_b(stack, first)
    finally:
        await stream.aclose()


def _sse_frame(frame):
    if frame.lstrip().startswith(":"):
        return ":keep-alive", None
    name, data = "message", None
    for line in frame.splitlines():
        if line.startswith("event:"):
            name = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            data = json.loads(line.split(":", 1)[1].strip())
    return name, data


async def test_queued_stream_reports_progress_before_taking_the_lock(concurrent_chat, monkeypatch):
    """The second /api/chat/stream on a busy session must report queued progress before it runs."""
    monkeypatch.setattr("galgame2voice.services.chat_pipelines.turn_ownership._KEEPALIVE_SECONDS", 0.05)
    stack = concurrent_chat
    set_chat_service(stack.service)
    response = None
    try:
        async with _blocked_shared_turn(stack, None):
            response = await chat_stream_endpoint(ChatRequest(prompt="B", session_id="shared"), None)
            iterator = response.body_iterator
            frame = await asyncio.wait_for(iterator.__anext__(), 2)
            assert _sse_frame(frame) == ("progress", {"stage": "queued"}), frame
            assert "answer to" not in frame
            assert not stack.entered["B"].is_set()
            stack.release_a.set()
            events = [_sse_frame(chunk) async for chunk in iterator]
            text = "".join(item.get("delta_chinese", "") for name, item in events if name == "text" and isinstance(item, dict))
            done = [item for name, item in events if name == "done" and isinstance(item, dict)]
            assert "answer to B" in text
            assert done and done[-1]["chinese"] == "answer to B"
            assert all(name != "error" for name, _item in events)
    finally:
        set_chat_service(None)
        if response is not None:
            await response.body_iterator.aclose()


async def test_waiting_stream_sends_queued_progress_and_closes_owned_waiter(concurrent_chat):
    stack = concurrent_chat
    stream = stack.service.stream_chat("B", session_id="shared")
    try:
        async with _blocked_shared_turn(stack, None) as (first, _):
            event = await asyncio.wait_for(stream.__anext__(), 7)
            assert (event.get("event"), event.get("data")) == ("progress", {"stage": "queued"})
            assert not stack.entered["B"].is_set()
            # Let the waiter potentially acquire ownership while the generator is
            # suspended at its heartbeat, then close without resuming the stream.
            stack.release_a.set()
            await asyncio.wait_for(first, 10)
            await asyncio.sleep(0.05)
            await stream.aclose()
            await _finish_a_then_run_b(stack, first)
    finally:
        await stream.aclose()


@pytest.mark.parametrize("same_database", [True, False])
async def test_turn_ownership_is_shared_by_database_and_session(concurrent_chat, tmp_path, same_database):
    stack = concurrent_chat
    database = stack.service.db_path if same_database else tmp_path / "other.db"
    if not same_database:
        await init_db(database)
    other = ChatService(db_path=database)
    other._get_active_llm_adapter = stack.service._get_active_llm_adapter
    other._extract_memory_safe = AsyncMock()

    async def consume_other():
        return [event async for event in other.stream_chat("B", session_id="shared")]

    try:
        async with _blocked_shared_turn(stack, consume_other, expect_blocked=same_database) as (first, second):
            if same_database:
                stack.release_a.set()
                await asyncio.wait_for(asyncio.gather(first, second), 10)
                assert await stack.rows("shared") == BOTH_TURNS
            else:
                await asyncio.wait_for(stack.entered["B"].wait(), 5)
                await asyncio.wait_for(second, 10)
                assert not first.done()
    finally:
        await other.aclose()


class _ConcurrentSseMockAdapter(MockStreamingLLMAdapter):
    """Streams a bilingual reply echoing the prompt, or fixed tokens."""

    def __init__(self, custom_tokens=None):
        super().__init__()
        self.custom_tokens = custom_tokens

    async def stream_chat(self, messages, model, temperature=1.0, **kwargs):
        user_msg = messages[-1].content if messages else ""
        tokens = self.custom_tokens or ['{"chinese": "', f"回复: {user_msg}", '", "japanese": "', f"応答: {user_msg}。", '"}']
        for token in tokens:
            await asyncio.sleep(0.001)
            yield token


def _voiced_chat_service(mock_gpt_sovits, database):
    voice_manager = VoiceManager(gpt_sovits_client_or_server=mock_gpt_sovits, db_path=database)
    return ChatService(tts_service=voice_manager.tts_service, db_path=database)


async def test_high_concurrency_multi_client_sse_streaming(isolate_test_database, configured_voice, mock_gpt_sovits):
    """10 concurrent client sessions streaming multi-sentence bilingual responses with monotonic chunks."""
    chat_service = _voiced_chat_service(mock_gpt_sovits, isolate_test_database)

    async def run_client(client_id):
        return [event async for event in chat_service.stream_chat(
            prompt=f"Client {client_id} prompt", session_id=f"concurrent_session_{client_id}")]

    with patch("galgame2voice.services.chat_service.get_llm_adapter", return_value=_ConcurrentSseMockAdapter()):
        results = await asyncio.gather(*(run_client(i) for i in range(10)))
    assert len(results) == 10
    for i, events in enumerate(results):
        done_events = [e for e in events if e["event"] == "done"]
        assert len(done_events) == 1, f"Client {i} missing done event"
        assert f"Client {i} prompt" in done_events[0]["data"]["chinese"]
        assert f"Client {i} prompt" in done_events[0]["data"]["japanese"]
        audio_chunks = [e for e in events if e["event"] == "audio_chunk"]
        assert len(audio_chunks) >= 1
        assert [ch["data"]["index"] for ch in audio_chunks] == list(range(len(audio_chunks)))


async def test_early_client_disconnect_cancellation_stress(isolate_test_database, configured_voice, mock_gpt_sovits):
    """10 concurrent clients cancelling mid-stream leave backend clean for subsequent requests."""
    chat_service = _voiced_chat_service(mock_gpt_sovits, isolate_test_database)

    def cancellation_adapter(*args, **kwargs):
        return _ConcurrentSseMockAdapter(custom_tokens=[
            '{"chinese": "正在开始...", ', '"japanese": "始まりました。長い文です。' + "続く。" * 20 + '"}'])

    async def run_cancelled_client(client_id):
        cancel_event = asyncio.Event()
        async for _event in chat_service.stream_chat(
            prompt=f"Abort prompt {client_id}", session_id=f"abort_session_{client_id}", cancel_event=cancel_event,
        ):
            cancel_event.set()

    with patch("galgame2voice.services.chat_service.get_llm_adapter", side_effect=cancellation_adapter):
        await asyncio.gather(*(run_cancelled_client(i) for i in range(10)))
    normal_adapter = _ConcurrentSseMockAdapter(custom_tokens=['{"chinese": "正常测试", "japanese": "正常テスト"}'])
    with patch("galgame2voice.services.chat_service.get_llm_adapter", return_value=normal_adapter):
        events = [e async for e in chat_service.stream_chat("Normal after cancel", session_id="post_cancel_session")]
    assert next(e for e in events if e["event"] == "done")["data"]["chinese"] == "正常测试"
