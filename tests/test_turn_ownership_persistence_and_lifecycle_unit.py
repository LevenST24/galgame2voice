"""Unit tests for stream_lifecycle, stream_turn_store, turn_ownership, and turn_persistence."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db, immediate_transaction, init_db
from galgame2voice.services.chat_pipelines.stream_lifecycle import (
    _CANCEL_SENTINEL,
    cancel_scheduled_voice,
    reap_pipeline_tasks,
    request_pipeline_stop,
    watch_cancel,
)
from galgame2voice.services.chat_pipelines.stream_turn_store import TurnReplyStore
from galgame2voice.services.chat_pipelines.turn_ownership import (
    request_voice_tail_interrupt,
    serialize_stream_turn,
    turn_in_progress,
)
from galgame2voice.services.chat_pipelines.turn_persistence import (
    TurnUnavailableError,
    require_user_turn,
)


# ---------------------------------------------------------------------------
# stream_lifecycle.py
# ---------------------------------------------------------------------------


def test_cancel_scheduled_voice_swallows_errors() -> None:
    run = SimpleNamespace(stream_gen_id="gen-123")
    scheduler = MagicMock()
    with patch(
        "galgame2voice.services.chat_pipelines.stream_lifecycle.get_tts_scheduler",
        return_value=scheduler,
    ):
        cancel_scheduled_voice(run, "test")
    scheduler.cancel_generation.assert_called_once_with("gen-123")

    scheduler.cancel_generation.side_effect = RuntimeError("boom")
    with patch(
        "galgame2voice.services.chat_pipelines.stream_lifecycle.get_tts_scheduler",
        return_value=scheduler,
    ):
        cancel_scheduled_voice(run, "test")


@pytest.mark.asyncio
async def test_request_pipeline_stop_cancels_once() -> None:
    async def sleeper() -> None:
        await asyncio.sleep(10)

    t1 = asyncio.create_task(sleeper())
    t2 = asyncio.create_task(asyncio.sleep(0))
    await t2

    run = SimpleNamespace(
        shutdown_event=asyncio.Event(),
        producer_task=t1,
        worker_task=t2,
        cancel_requested=set(),
    )
    request_pipeline_stop(run)
    assert run.shutdown_event.is_set()
    assert t1 in run.cancel_requested
    assert t2 not in run.cancel_requested

    with pytest.raises(asyncio.CancelledError):
        await t1


@pytest.mark.asyncio
async def test_watch_cancel_and_reap_pipeline_tasks() -> None:
    run_no_event = SimpleNamespace(cancel_event=None)
    await watch_cancel(run_no_event)

    cancel_event = asyncio.Event()
    tts_queue: asyncio.Queue = asyncio.Queue(maxsize=1)
    event_queue: asyncio.Queue = asyncio.Queue(maxsize=1)

    async def sleeper() -> None:
        await asyncio.sleep(10)

    producer = asyncio.create_task(sleeper())
    worker = asyncio.create_task(sleeper())
    run = SimpleNamespace(
        stream_gen_id="gen-watch",
        cancel_event=cancel_event,
        shutdown_event=asyncio.Event(),
        producer_task=producer,
        worker_task=worker,
        cancel_requested=set(),
        tts_queue=tts_queue,
        event_queue=event_queue,
        cancel_monitor=None,
    )
    monitor = asyncio.create_task(watch_cancel(run))
    run.cancel_monitor = monitor

    with patch("galgame2voice.services.chat_pipelines.stream_lifecycle.get_tts_scheduler"):
        cancel_event.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert tts_queue.get_nowait() is None
        assert event_queue.get_nowait() is _CANCEL_SENTINEL

        await reap_pipeline_tasks(run)
        assert monitor.done()
        assert producer.done()
        assert worker.done()


# ---------------------------------------------------------------------------
# turn_persistence.py & stream_turn_store.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_require_user_turn_and_turn_reply_store(tmp_path: Path) -> None:
    db_path = tmp_path / "chat.db"
    await init_db(db_path)

    async with get_db(db_path) as conn:
        with pytest.raises(RuntimeError, match="immediate transaction"):
            await require_user_turn(conn, "s1", 1)

        async with immediate_transaction(conn):
            with pytest.raises(TurnUnavailableError):
                await require_user_turn(conn, "s1", None)

            user_msg = await crud.add_message(
                conn,
                MessageCreate(session_id="s1", role="user", content_chinese="hello"),
            )
            await require_user_turn(conn, "s1", user_msg.id)

    kept_calls = 0

    def on_kept() -> None:
        nonlocal kept_calls
        kept_calls += 1

    store = TurnReplyStore(
        db_path=db_path,
        session_id="s1",
        user_message_id=user_msg.id,
        on_turn_kept=on_kept,
    )
    await store.save_full(
        content_chinese="你好",
        content_japanese="こんにちは",
        lines=[{"index": 0, "zh": "你好", "ja": "こんにちは", "emotion": "gentle", "act": {}}],
        audio_url="/audio/full.wav",
        latency_ms=42,
    )
    assert store.saved is True
    assert store.message_id is not None
    assert kept_calls == 1

    committed_partial = False
    await store.save_partial(
        content_chinese="半句",
        content_japanese="",
        lines=None,
        latency_ms=10,
        on_committed=lambda: _set_flag(),
    )

    def _set_flag() -> None:
        nonlocal committed_partial
        committed_partial = True

    # Re-run save_partial with a clean flag to verify on_committed runs
    committed_partial = False
    await store.save_partial(
        content_chinese="半句2",
        content_japanese="",
        lines=None,
        latency_ms=12,
        on_committed=_set_flag,
    )
    assert committed_partial is True
    assert kept_calls == 1  # on_turn_kept only fires on first save

    # Withdrawing user message deletes it; subsequent save_partial discards TurnUnavailableError
    await store.withdraw_user_message()
    await store.save_partial(
        content_chinese="orphaned",
        content_japanese="",
        lines=None,
        latency_ms=5,
    )


# ---------------------------------------------------------------------------
# turn_ownership.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_serialize_stream_turn_and_voice_tail_interrupt(tmp_path: Path) -> None:
    db_path = tmp_path / "ownership.db"

    class DummyService:
        def __init__(self, path: Path) -> None:
            self.db_path = path

        @serialize_stream_turn
        async def stream(
            self,
            prompt: str,
            session_id: str = "default",
            cancel_event: asyncio.Event | None = None,
            interrupt_voice_tail: bool = False,
            _require_existing_session: bool = False,
            _on_voice_tail=None,
        ):
            assert turn_in_progress(self.db_path, session_id) is True
            if _on_voice_tail is not None:
                _on_voice_tail()
            yield {"prompt": prompt, "queued": _require_existing_session}
            if cancel_event is not None:
                await asyncio.wait_for(cancel_event.wait(), timeout=1.0)
            yield {"done": True}

    svc = DummyService(db_path)

    # Pre-cancelled caller_cancel_event exits immediately
    pre_cancelled = asyncio.Event()
    pre_cancelled.set()
    items = [item async for item in svc.stream("hi", "s-pre", cancel_event=pre_cancelled)]
    assert items == []
    assert turn_in_progress(db_path, "s-pre") is False

    # Active turn enters voice tail and is interrupted by request_voice_tail_interrupt
    gen1 = svc.stream("first", "s-1")
    first_ev = await anext(gen1)
    assert first_ev == {"prompt": "first", "queued": False}
    assert request_voice_tail_interrupt(db_path, "s-1") is True
    second_ev = await anext(gen1)
    assert second_ev == {"done": True}
    await gen1.aclose()
    assert turn_in_progress(db_path, "s-1") is False
