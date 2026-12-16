"""E2E tests for active_turns concurrent registration and graceful shutdown draining."""

from __future__ import annotations

import asyncio
import threading

import pytest

from galgame2voice.utils import active_turns


@pytest.fixture(autouse=True)
def _clean_active_turns():
    with active_turns._changed:
        active_turns._turns.clear()
    yield
    with active_turns._changed:
        active_turns._turns.clear()


@pytest.mark.asyncio
async def test_active_turns_concurrent_registration_and_graceful_drain() -> None:
    turn_count = 5
    cancel_events = [asyncio.Event() for _ in range(turn_count)]
    started = asyncio.Event()
    registered = 0

    async def _run_turn(ev: asyncio.Event) -> None:
        nonlocal registered
        token = active_turns.begin_turn(ev)
        try:
            registered += 1
            if registered == turn_count:
                started.set()
            await asyncio.wait_for(ev.wait(), timeout=2.0)
        finally:
            active_turns.end_turn(token)

    tasks = [asyncio.create_task(_run_turn(ev)) for ev in cancel_events]
    await asyncio.wait_for(started.wait(), timeout=2.0)

    drained = await asyncio.to_thread(active_turns.stop_active_turns, 2.0)
    assert drained is True
    assert all(ev.is_set() for ev in cancel_events)

    await asyncio.gather(*tasks)
    assert active_turns.stop_active_turns(0.1) is True


@pytest.mark.asyncio
async def test_active_turns_timeout_signaling_when_turn_does_not_settle() -> None:
    cancel_event = asyncio.Event()
    token = active_turns.begin_turn(cancel_event)
    try:
        drained = await asyncio.to_thread(active_turns.stop_active_turns, 0.05)
        assert drained is False
        assert cancel_event.is_set() is True
    finally:
        active_turns.end_turn(token)

    assert await asyncio.to_thread(active_turns.stop_active_turns, 0.1) is True


def test_active_turns_handles_closed_event_loop_gracefully() -> None:
    closed_loop = asyncio.new_event_loop()
    cancel_event = asyncio.Event()
    with active_turns._changed:
        token = next(active_turns._tokens)
        active_turns._turns[token] = (closed_loop, cancel_event)
    closed_loop.close()

    result_holder: list[bool] = []

    def _caller() -> None:
        result_holder.append(active_turns.stop_active_turns(0.05))

    t = threading.Thread(target=_caller)
    t.start()
    t.join(timeout=2.0)

    assert result_holder == [False]
    active_turns.end_turn(token)
    assert active_turns.stop_active_turns(0.05) is True
