"""Integration tests for StreamCoordinator cancellation, disconnect, generation filtering, and unsaved-turn cleanup."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncGenerator
from unittest.mock import AsyncMock, MagicMock

import pytest

from galgame2voice.database.session import init_db
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator
from galgame2voice.services.chat_pipelines.stream_lifecycle import _CANCEL_SENTINEL, _SENTINEL


def _seed_session(db_path: str, session_id: str, *, with_user_msg: bool = False) -> Any:
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO sessions (id, title) VALUES (?, ?)",
            (session_id, session_id),
        )
        user_msg = None
        if with_user_msg:
            cur = conn.execute(
                "INSERT INTO messages (session_id, role, content_chinese, content_japanese) VALUES (?, ?, ?, ?)",
                (session_id, "user", "hi", ""),
            )
            user_msg = SimpleNamespace(id=cur.lastrowid)
        conn.commit()
    return user_msg


def _make_mock_tts_service(tmp_path: Path) -> MagicMock:
    tts = MagicMock()
    tts.audio_dir = tmp_path / "audio"
    tts.audio_dir.mkdir(parents=True, exist_ok=True)
    tts.synthesize = AsyncMock(return_value=None)
    return tts


def _make_mock_affection_service() -> MagicMock:
    aff = MagicMock()
    aff.handle_turn_affection = AsyncMock(
        return_value={"emotion": "gentle", "affection": 10, "delta": 0}
    )
    return aff


def _make_mock_metrics_collector() -> MagicMock:
    mc = MagicMock()
    mc.record_turn = MagicMock()
    return mc


class _SlowBlockingAdapter:
    """Adapter that yields one chunk then blocks until cancelled."""

    def __init__(self, *, first_chunk: str = '{"zh": "你好', block_event: asyncio.Event | None = None) -> None:
        self.first_chunk = first_chunk
        self.block_event = block_event or asyncio.Event()

    async def stream_chat(self, *args: Any, **kwargs: Any) -> AsyncGenerator[str, None]:
        yield self.first_chunk
        await self.block_event.wait()


class _EmptyBlockingAdapter:
    """Adapter that blocks immediately without yielding any text."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.block_event = asyncio.Event()

    async def stream_chat(self, *args: Any, **kwargs: Any) -> AsyncGenerator[str, None]:
        self.started.set()
        await self.block_event.wait()
        if False:
            yield ""


def _build_coordinator(
    *,
    db_path: str,
    session_id: str,
    adapter: Any,
    tmp_path: Path,
    user_msg: Any = None,
    cancel_event: asyncio.Event | None = None,
) -> StreamCoordinator:
    return StreamCoordinator(
        adapter=adapter,
        messages=[{"role": "user", "content": "hi"}],
        model_name="test-model",
        actual_provider_id="test-provider",
        session_id=session_id,
        prompt="hi",
        user_msg=user_msg,
        tts_service=_make_mock_tts_service(tmp_path),
        db_path=db_path,
        metrics_collector=_make_mock_metrics_collector(),
        affection_service=_make_mock_affection_service(),
        cancel_event=cancel_event,
    )


@pytest.mark.asyncio
async def test_pre_cancelled_stream_returns_immediately_with_no_tasks(tmp_path: Path) -> None:
    db_path = str(tmp_path / "pre_cancel.db")
    await init_db(db_path)
    _seed_session(db_path, "pre-cancel")
    cancel_event = asyncio.Event()
    cancel_event.set()

    coord = _build_coordinator(
        db_path=db_path,
        session_id="pre-cancel",
        adapter=_EmptyBlockingAdapter(),
        tmp_path=tmp_path,
        cancel_event=cancel_event,
    )

    events = [ev async for ev in coord.stream()]
    assert events == []


@pytest.mark.asyncio
async def test_consumer_disconnect_mid_stream_leaves_zero_leaked_tasks(tmp_path: Path) -> None:
    db_path = str(tmp_path / "disconnect.db")
    await init_db(db_path)
    user_msg = _seed_session(db_path, "disconnect", with_user_msg=True)

    adapter = _EmptyBlockingAdapter()
    cancel_event = asyncio.Event()
    coord = _build_coordinator(
        db_path=db_path,
        session_id="disconnect",
        adapter=adapter,
        tmp_path=tmp_path,
        user_msg=user_msg,
        cancel_event=cancel_event,
    )

    baseline_tasks = set(asyncio.all_tasks())
    gen = coord.stream()

    first_ev = await gen.__anext__()
    assert first_ev["event"] == "turn_started"

    # Advance the generator into _pump_events so subtasks are started.
    next_ev_task = asyncio.create_task(gen.__anext__())
    await asyncio.wait_for(adapter.started.wait(), timeout=2.0)

    next_ev_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await next_ev_task

    # Simulate consumer disconnect by closing the async generator mid-stream.
    await gen.aclose()
    await asyncio.sleep(0.05)

    remaining_tasks = set(asyncio.all_tasks()) - baseline_tasks
    assert remaining_tasks == set(), f"Leaked tasks after consumer disconnect: {remaining_tasks}"


@pytest.mark.asyncio
async def test_task_cancel_while_pumping_leaves_zero_leaked_tasks(tmp_path: Path) -> None:
    db_path = str(tmp_path / "task_cancel.db")
    await init_db(db_path)
    _seed_session(db_path, "task-cancel")

    adapter = _EmptyBlockingAdapter()
    cancel_event = asyncio.Event()
    coord = _build_coordinator(
        db_path=db_path,
        session_id="task-cancel",
        adapter=adapter,
        tmp_path=tmp_path,
        cancel_event=cancel_event,
    )

    baseline_tasks = set(asyncio.all_tasks())

    async def _consume() -> None:
        async for _ in coord.stream():
            pass

    consumer_task = asyncio.create_task(_consume())
    await asyncio.wait_for(adapter.started.wait(), timeout=2.0)

    consumer_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer_task

    await asyncio.sleep(0.05)
    remaining_tasks = set(asyncio.all_tasks()) - baseline_tasks
    assert remaining_tasks == set(), f"Leaked tasks after consumer task cancel: {remaining_tasks}"


@pytest.mark.asyncio
async def test_mid_stream_cancel_event_prunes_unsaved_empty_user_turn(tmp_path: Path) -> None:
    db_path = str(tmp_path / "prune_empty.db")
    await init_db(db_path)
    user_msg = _seed_session(db_path, "prune-empty", with_user_msg=True)

    adapter = _EmptyBlockingAdapter()
    cancel_event = asyncio.Event()
    coord = _build_coordinator(
        db_path=db_path,
        session_id="prune-empty",
        adapter=adapter,
        tmp_path=tmp_path,
        user_msg=user_msg,
        cancel_event=cancel_event,
    )

    async def _trigger_cancel() -> None:
        await asyncio.wait_for(adapter.started.wait(), timeout=2.0)
        cancel_event.set()

    trigger = asyncio.create_task(_trigger_cancel())
    events = [ev async for ev in coord.stream()]
    await trigger

    assert any(ev.get("event") == "turn_started" for ev in events)
    assert coord.persisted_assistant is False

    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT id, role FROM messages WHERE session_id = ?", ("prune-empty",)
        ).fetchall()
    assert rows == [], "Unsaved empty turn should prune the orphaned user message"


@pytest.mark.asyncio
async def test_pump_events_filters_obsolete_generations_and_tracks_history(tmp_path: Path) -> None:
    db_path = str(tmp_path / "gen_filter.db")
    await init_db(db_path)
    _seed_session(db_path, "gen-filter")

    coord = _build_coordinator(
        db_path=db_path,
        session_id="gen-filter",
        adapter=_EmptyBlockingAdapter(),
        tmp_path=tmp_path,
    )
    run = coord._init_stream_run()
    run.obsolete_before = 2

    await run.event_queue.put({"event": "text", "data": {"delta": "old"}, "_generation": 1})
    await run.event_queue.put(
        {
            "event": "line",
            "data": {"index": 0, "zh": "新台词", "ja": "新しいセリフ"},
            "_generation": 2,
            "_history": True,
        }
    )
    await run.event_queue.put({"event": "text", "data": {"delta": "new"}, "_generation": 2})
    await run.event_queue.put(_SENTINEL)
    await run.event_queue.put(_CANCEL_SENTINEL)

    yielded = [ev async for ev in coord._pump_events(run)]

    assert len(yielded) == 2
    assert yielded[0]["event"] == "line"
    assert yielded[1]["event"] == "text"
    assert yielded[1]["data"]["delta"] == "new"
    assert "_generation" not in yielded[0]
    assert "_history" not in yielded[0]
    assert len(run.announced_lines) == 1
    assert run.announced_lines[0]["zh"] == "新台词"
