"""E2E concurrency and fencing tests for active_turns and turn_ownership."""

import asyncio
import gc
from pathlib import Path
import threading

import pytest

from galgame2voice.services.chat_pipelines.turn_ownership import (
    _locks,
    request_voice_tail_interrupt,
    serialize_stream_turn,
    turn_in_progress,
)
from galgame2voice.utils.active_turns import begin_turn, end_turn, stop_active_turns


class _DummyPipeline:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.events_by_session: dict[str, list[str]] = {}
        self.require_existing_flags: dict[str, list[bool]] = {}
        self.started: dict[str, asyncio.Event] = {}
        self.release: dict[str, asyncio.Event] = {}

    @serialize_stream_turn
    async def stream_turn(
        self,
        prompt: str,
        session_id: str = "default",
        *,
        cancel_event: asyncio.Event | None = None,
        interrupt_voice_tail: bool = False,
        _require_existing_session: bool = False,
        _on_voice_tail=None,
    ):
        self.require_existing_flags.setdefault(session_id, []).append(_require_existing_session)
        started = self.started.setdefault(session_id, asyncio.Event())
        started.set()
        release = self.release.setdefault(session_id, asyncio.Event())
        yield {"event": "start", "data": {"session": session_id, "prompt": prompt}}
        await release.wait()
        if cancel_event is not None and cancel_event.is_set():
            yield {"event": "cancelled", "data": {"session": session_id, "prompt": prompt}}
            return
        if _on_voice_tail is not None:
            _on_voice_tail()
        yield {"event": "done", "data": {"session": session_id, "prompt": prompt}}


async def _collect(agen) -> list[dict]:
    items: list[dict] = []
    async for item in agen:
        items.append(item)
    return items


@pytest.mark.asyncio
async def test_concurrent_sessions_isolated_without_bleed(tmp_path: Path) -> None:
    """Turns on distinct sessions run concurrently and never bleed state."""
    db_path = tmp_path / "chat.db"
    pipeline = _DummyPipeline(db_path)
    sessions = ["sess-a", "sess-b", "sess-c"]
    for s in sessions:
        pipeline.started[s] = asyncio.Event()
        pipeline.release[s] = asyncio.Event()

    tasks = {
        s: asyncio.create_task(_collect(pipeline.stream_turn(f"hi-{s}", session_id=s)))
        for s in sessions
    }

    await asyncio.gather(*(pipeline.started[s].wait() for s in sessions))
    for s in sessions:
        assert turn_in_progress(db_path, s) is True
    assert turn_in_progress(db_path, "sess-idle") is False

    for s in sessions:
        pipeline.release[s].set()

    results = {s: await tasks[s] for s in sessions}
    for s in sessions:
        assert [ev["data"]["session"] for ev in results[s]] == [s, s]
        assert [ev["data"]["prompt"] for ev in results[s]] == [f"hi-{s}", f"hi-{s}"]
        assert turn_in_progress(db_path, s) is False


@pytest.mark.asyncio
async def test_same_session_serializes_and_fences_voice_tail(tmp_path: Path) -> None:
    """Same-session turns serialize; voice-tail interrupt only affects target session."""
    db_path = tmp_path / "chat.db"
    pipeline = _DummyPipeline(db_path)
    pipeline.started["s1"] = asyncio.Event()
    pipeline.release["s1"] = asyncio.Event()
    pipeline.started["s2"] = asyncio.Event()
    pipeline.release["s2"] = asyncio.Event()

    caller_cancel_s1 = asyncio.Event()
    t1 = asyncio.create_task(
        _collect(pipeline.stream_turn("first", session_id="s1", cancel_event=caller_cancel_s1))
    )
    t2 = asyncio.create_task(_collect(pipeline.stream_turn("other", session_id="s2")))

    await pipeline.started["s1"].wait()
    await pipeline.started["s2"].wait()

    # Queue a second turn on s1 while s1 is still active.
    t1_queued = asyncio.create_task(
        _collect(pipeline.stream_turn("second", session_id="s1", interrupt_voice_tail=True))
    )
    await asyncio.sleep(0.02)
    assert turn_in_progress(db_path, "s1") is True
    assert request_voice_tail_interrupt(db_path, "s2") is False

    pipeline.release["s1"].set()
    pipeline.release["s2"].set()

    r1 = await t1
    r1_queued = await t1_queued
    r2 = await t2

    assert r1[-1]["event"] == "done"
    assert r1_queued[-1]["event"] == "done"
    assert r2[-1]["event"] == "done"
    assert caller_cancel_s1.is_set() is False
    assert pipeline.require_existing_flags["s1"] == [False, True]
    assert pipeline.require_existing_flags["s2"] == [False]


@pytest.mark.asyncio
async def test_active_turns_stop_and_bounded_cleanup(tmp_path: Path) -> None:
    """stop_active_turns cancels active turns and boundedly cleans up state."""
    cancel_a = asyncio.Event()
    cancel_b = asyncio.Event()
    tok_a = begin_turn(cancel_a)
    tok_b = begin_turn(cancel_b)

    result_holder: dict[str, bool] = {}

    def _stopper() -> None:
        result_holder["stopped"] = stop_active_turns(timeout=1.0)

    thread = threading.Thread(target=_stopper, daemon=True)
    thread.start()

    await asyncio.wait_for(cancel_a.wait(), timeout=1.0)
    await asyncio.wait_for(cancel_b.wait(), timeout=1.0)
    end_turn(tok_a)
    end_turn(tok_b)
    thread.join(timeout=1.0)

    assert result_holder.get("stopped") is True

    # Verify timeout returns False when a turn does not settle, then clean up.
    cancel_c = asyncio.Event()
    tok_c = begin_turn(cancel_c)
    timeout_holder: dict[str, bool] = {}

    def _timeout_stopper() -> None:
        timeout_holder["stopped"] = stop_active_turns(timeout=0.05)

    t_out = threading.Thread(target=_timeout_stopper, daemon=True)
    t_out.start()
    t_out.join(timeout=1.0)
    assert timeout_holder.get("stopped") is False
    end_turn(tok_c)

    # Verify WeakValueDictionary lock cleanup after session turns finish.
    db_path = tmp_path / "cleanup.db"
    pipeline = _DummyPipeline(db_path)
    pipeline.release["ephemeral"] = asyncio.Event()
    pipeline.release["ephemeral"].set()
    await _collect(pipeline.stream_turn("bye", session_id="ephemeral"))
    gc.collect()
    assert turn_in_progress(db_path, "ephemeral") is False
    assert all(key[2] != "ephemeral" for key in list(_locks.keys()))
