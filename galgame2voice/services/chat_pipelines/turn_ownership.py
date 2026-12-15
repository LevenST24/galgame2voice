"""Coordinate turns sharing a database and session within this process."""

import asyncio
from functools import wraps
from inspect import signature
import os
from weakref import WeakValueDictionary

from galgame2voice.utils.async_tasks import await_protected, cancel_and_drain


_locks: WeakValueDictionary = WeakValueDictionary()
_KEEPALIVE_SECONDS = 5.0


class _TurnLock(asyncio.Lock):
    def __init__(self):
        super().__init__()
        # Count reservations before scheduling stream lock acquisition as a task.
        self.requests = 0
        self.owner_token: object | None = None
        self.active_cancel_event: asyncio.Event | None = None
        self.voice_tail_only = False
        self.tail_interrupt_waiters = 0

    def begin_owner(self, token: object, cancel_event: asyncio.Event) -> None:
        self.owner_token = token
        self.active_cancel_event = cancel_event
        self.voice_tail_only = False

    def mark_voice_tail(self, token: object) -> None:
        if self.owner_token is not token:
            return
        self.voice_tail_only = True
        if self.tail_interrupt_waiters > 0 and self.active_cancel_event is not None:
            self.active_cancel_event.set()

    def interrupt_if_voice_tail(self) -> bool:
        if self.locked() and self.voice_tail_only and self.active_cancel_event is not None:
            self.active_cancel_event.set()
            return True
        return False

    def end_owner(self, token: object) -> None:
        if self.owner_token is token:
            self.owner_token = None
            self.active_cancel_event = None
            self.voice_tail_only = False


def _turn_key(db_path, session_id):
    return (asyncio.get_running_loop(), os.path.normcase(os.path.realpath(os.path.abspath(os.fspath(db_path)))), session_id)


def _turn_lock(db_path, session_id):
    key = _turn_key(db_path, session_id)
    lock = _locks.get(key)
    if lock is None:
        lock = _TurnLock()
        _locks[key] = lock
    return lock


def turn_in_progress(db_path, session_id) -> bool:
    """Whether a turn for this session runs or waits to run in this process."""
    lock = _locks.get(_turn_key(db_path, session_id))
    return lock is not None and (lock.locked() or lock.requests > 0)


def request_voice_tail_interrupt(db_path, session_id) -> bool:
    """Stops the session's active turn only if its reply text is already complete and only voice remains."""
    lock = _locks.get(_turn_key(db_path, session_id))
    return lock.interrupt_if_voice_tail() if lock is not None else False


def serialize_stream_turn(func):
    call_signature = signature(func)

    @wraps(func)
    async def wrapped(self, prompt, session_id="default", *args, **kwargs):
        bound = call_signature.bind(self, prompt, session_id, *args, **kwargs)
        caller_cancel_event = bound.arguments.get("cancel_event")
        if caller_cancel_event is not None and caller_cancel_event.is_set():
            return
        interrupt_voice_tail = bool(bound.arguments.get("interrupt_voice_tail", False))
        lock = _turn_lock(self.db_path, session_id)
        queued = lock.requests > 0
        lock.requests += 1
        waiter_registered = False
        if interrupt_voice_tail:
            lock.tail_interrupt_waiters += 1
            waiter_registered = True
            lock.interrupt_if_voice_tail()
        acquire = asyncio.create_task(lock.acquire())
        cancelled = asyncio.create_task(caller_cancel_event.wait()) if caller_cancel_event is not None else None
        tasks = (acquire, cancelled) if cancelled is not None else (acquire,)
        inner = None
        owner_token: object | None = None
        try:
            while True:
                done, _ = await asyncio.wait(tasks, timeout=_KEEPALIVE_SECONDS, return_when=asyncio.FIRST_COMPLETED)
                if cancelled in done or (caller_cancel_event is not None and caller_cancel_event.is_set()):
                    return
                if acquire in done:
                    await acquire
                    break
                # Keep-alive comments do not refresh the client's reply budget.
                yield {"event": "progress", "data": {"stage": "queued"}}
            if waiter_registered:
                lock.tail_interrupt_waiters = max(0, lock.tail_interrupt_waiters - 1)
                waiter_registered = False
            owner_token = object()
            # Keep turn_cancel_event separate from caller_cancel_event so an internal
            # voice-tail interrupt stops TTS without telling sse_event_formatter to
            # drop the terminal done frame.
            turn_cancel_event = asyncio.Event()
            forward_task: asyncio.Task[None] | None = None
            if caller_cancel_event is not None:
                async def _forward_caller_cancel() -> None:
                    await caller_cancel_event.wait()
                    turn_cancel_event.set()
                forward_task = asyncio.create_task(_forward_caller_cancel())
            lock.begin_owner(owner_token, turn_cancel_event)
            bound.arguments["cancel_event"] = turn_cancel_event
            bound.arguments["_require_existing_session"] = queued
            bound.arguments["_on_voice_tail"] = lambda: lock.mark_voice_tail(owner_token)
            inner = func(*bound.args, **bound.kwargs)
            try:
                async for event in inner:
                    yield event
            finally:
                if forward_task is not None:
                    await cancel_and_drain((forward_task,))
        finally:
            if waiter_registered:
                lock.tail_interrupt_waiters = max(0, lock.tail_interrupt_waiters - 1)
            try:
                if inner is not None:
                    await await_protected(inner.aclose())
            finally:
                try:
                    await cancel_and_drain(tasks)
                finally:
                    if owner_token is not None:
                        lock.end_owner(owner_token)
                    if acquire.done() and not acquire.cancelled() and acquire.exception() is None and acquire.result():
                        lock.release()
                    lock.requests -= 1

    return wrapped
