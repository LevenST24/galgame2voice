from __future__ import annotations

import asyncio
import ctypes
from types import SimpleNamespace
import sys
import threading

import pytest

from galgame2voice.utils import active_turns, async_tasks, windows_runtime


# ---------------------------------------------------------------------------
# active_turns.py
# ---------------------------------------------------------------------------


def test_begin_and_end_turn_lifecycle_and_idempotency():
    async def scenario():
        ev = asyncio.Event()
        t1 = active_turns.begin_turn(ev)
        t2 = active_turns.begin_turn(ev)
        assert t1 != t2
        active_turns.end_turn(t1)
        active_turns.end_turn(t1)  # idempotent
        active_turns.end_turn(t2)
        active_turns.end_turn(999999)  # unknown token

    asyncio.run(scenario())
    assert active_turns.stop_active_turns(0.05) is True


def test_stop_active_turns_no_active_returns_true():
    assert active_turns.stop_active_turns(0.01) is True


def test_stop_active_turns_signals_event_and_waits_for_end():
    async def scenario():
        ev = asyncio.Event()
        token = active_turns.begin_turn(ev)
        result_holder: list[bool] = []

        def stopper():
            result_holder.append(active_turns.stop_active_turns(2.0))

        thread = threading.Thread(target=stopper)
        thread.start()
        try:
            await asyncio.wait_for(ev.wait(), timeout=2.0)
            active_turns.end_turn(token)
            thread.join(timeout=2.0)
            assert result_holder == [True]
        finally:
            active_turns.end_turn(token)
            thread.join(timeout=1.0)

    asyncio.run(scenario())


def test_stop_active_turns_times_out_when_turn_does_not_end():
    async def scenario():
        ev = asyncio.Event()
        token = active_turns.begin_turn(ev)
        result_holder: list[bool] = []

        def stopper():
            result_holder.append(active_turns.stop_active_turns(0.03))

        thread = threading.Thread(target=stopper)
        thread.start()
        try:
            await asyncio.to_thread(thread.join, 2.0)
            await asyncio.wait_for(ev.wait(), timeout=2.0)
            assert result_holder == [False]
        finally:
            active_turns.end_turn(token)

    asyncio.run(scenario())


def test_stop_active_turns_ignores_closed_loop_runtime_error():
    loop = asyncio.new_event_loop()
    ev = asyncio.Event()
    token = None
    try:
        async def register():
            return active_turns.begin_turn(ev)

        token = loop.run_until_complete(register())
    finally:
        loop.close()

    try:
        # Loop is closed -> call_soon_threadsafe raises RuntimeError, which is ignored.
        assert active_turns.stop_active_turns(0.02) is False
    finally:
        if token is not None:
            active_turns.end_turn(token)


# ---------------------------------------------------------------------------
# async_tasks.py
# ---------------------------------------------------------------------------


async def test_await_protected_normal_and_exception():
    async def ok():
        return 42

    async def boom():
        raise ValueError("fail")

    assert await async_tasks.await_protected(ok()) == 42
    with pytest.raises(ValueError, match="fail"):
        await async_tasks.await_protected(boom())


async def test_await_protected_finishes_cleanup_on_repeated_cancellation():
    cleanup_done = asyncio.Event()
    started = asyncio.Event()

    async def owned_cleanup():
        started.set()
        await asyncio.sleep(0.03)
        cleanup_done.set()
        return "cleaned"

    task = asyncio.create_task(async_tasks.await_protected(owned_cleanup()))
    await started.wait()
    task.cancel()
    await asyncio.sleep(0.005)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert cleanup_done.is_set()


async def test_await_protected_cancelled_and_inner_exception_chains_cause():
    started = asyncio.Event()

    async def failing_cleanup():
        started.set()
        await asyncio.sleep(0.02)
        raise RuntimeError("inner")

    task = asyncio.create_task(async_tasks.await_protected(failing_cleanup()))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError) as exc_info:
        await task
    # Python 3.11+ preserves __cause__ across Task cancellation; 3.10 replaces it with a fresh CancelledError.
    if exc_info.value.__cause__ is not None:
        assert isinstance(exc_info.value.__cause__, RuntimeError)


async def test_cancel_and_drain_empty_and_mixed_tasks():
    await async_tasks.cancel_and_drain([])

    done_task = asyncio.create_task(asyncio.sleep(0, result="done"))
    await done_task
    pending_task = asyncio.create_task(asyncio.sleep(10))

    await async_tasks.cancel_and_drain([done_task, pending_task])
    assert pending_task.cancelled()


async def test_gather_owned_success_failure_and_cancellation():
    t1 = asyncio.create_task(asyncio.sleep(0, result=1))
    t2 = asyncio.create_task(asyncio.sleep(0, result=2))
    assert await async_tasks.gather_owned([t1, t2]) == [1, 2]

    # Failure in one sibling cancels the other
    sibling_cancelled = False

    async def slow():
        nonlocal sibling_cancelled
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            sibling_cancelled = True
            raise

    async def fail():
        await asyncio.sleep(0.01)
        raise KeyError("missing")

    s = asyncio.create_task(slow())
    f = asyncio.create_task(fail())
    with pytest.raises(KeyError, match="missing"):
        await async_tasks.gather_owned([s, f])
    assert sibling_cancelled

    # Caller cancellation cancels all owned tasks
    started = asyncio.Event()

    async def wait_forever():
        started.set()
        await asyncio.sleep(10)

    w = asyncio.create_task(wait_forever())
    outer = asyncio.create_task(async_tasks.gather_owned([w]))
    await started.wait()
    outer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await outer
    assert w.cancelled()


async def test_drain_background_tasks_timeout_stragglers_and_non_clearable():
    fast = asyncio.create_task(asyncio.sleep(0))
    slow = asyncio.create_task(asyncio.sleep(10))
    tasks = [fast, slow]
    await async_tasks.drain_background_tasks(tasks, timeout=0.01)
    assert tasks == []
    assert fast.done()
    assert slow.cancelled()

    # Non-clearable collection (tuple)
    t = asyncio.create_task(asyncio.sleep(0))
    await async_tasks.drain_background_tasks((t,), timeout=0.1)
    assert t.done()


# ---------------------------------------------------------------------------
# windows_runtime.py
# ---------------------------------------------------------------------------


def test_disable_console_quick_edit_noop_off_win32(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    called = False

    def fake_kernel32():
        nonlocal called
        called = True
        return SimpleNamespace()

    monkeypatch.setattr(windows_runtime, "kernel32", fake_kernel32)
    windows_runtime.disable_console_quick_edit()
    assert called is False


def test_disable_console_quick_edit_get_console_mode_fails(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    set_calls = []
    fake_api = SimpleNamespace(
        GetStdHandle=lambda _h: 123,
        GetConsoleMode=lambda _h, _ptr: 0,
        SetConsoleMode=lambda h, m: set_calls.append((h, m)),
    )
    monkeypatch.setattr(windows_runtime, "kernel32", lambda: fake_api)
    windows_runtime.disable_console_quick_edit()
    assert set_calls == []


def test_disable_console_quick_edit_clears_quick_edit_and_sets_extended_flags(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    set_calls = []

    def fake_get_mode(_h, ptr):
        ptr[0] = 0x0040 | 0x0001
        return 1

    fake_api = SimpleNamespace(
        GetStdHandle=lambda _h: 99,
        GetConsoleMode=fake_get_mode,
        SetConsoleMode=lambda h, m: set_calls.append((h, m)),
    )
    monkeypatch.setattr(windows_runtime, "kernel32", lambda: fake_api)
    windows_runtime.disable_console_quick_edit()
    assert set_calls == [(99, 0x0001 | 0x0080)]


def test_kernel32_configures_signatures_and_caches(monkeypatch):
    windows_runtime.kernel32.cache_clear()
    try:
        fn_names = [
            "CreateJobObjectW",
            "SetInformationJobObject",
            "AssignProcessToJobObject",
            "CreateMutexW",
            "ReleaseMutex",
            "CloseHandle",
            "GetStdHandle",
            "GetConsoleMode",
            "SetConsoleMode",
        ]
        fake_dll = SimpleNamespace(**{name: SimpleNamespace() for name in fn_names})
        calls = []

        def fake_windll(name, use_last_error=False):
            calls.append((name, use_last_error))
            return fake_dll

        monkeypatch.setattr(ctypes, "WinDLL", fake_windll, raising=False)
        first = windows_runtime.kernel32()
        second = windows_runtime.kernel32()
        assert first is fake_dll
        assert second is fake_dll
        assert calls == [("kernel32", True)]
        for name in fn_names:
            fn = getattr(fake_dll, name)
            assert hasattr(fn, "argtypes")
            assert hasattr(fn, "restype")
    finally:
        windows_runtime.kernel32.cache_clear()
