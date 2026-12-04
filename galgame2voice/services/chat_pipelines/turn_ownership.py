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


def serialize_stream_turn(func):
    call_signature = signature(func)

    @wraps(func)
    async def wrapped(self, prompt, session_id="default", *args, **kwargs):
        bound = call_signature.bind(self, prompt, session_id, *args, **kwargs)
        cancel_event = bound.arguments.get("cancel_event")
        if cancel_event is not None and cancel_event.is_set():
            return
        lock = _turn_lock(self.db_path, session_id)
        queued = lock.requests > 0
        lock.requests += 1
        acquire = asyncio.create_task(lock.acquire())
        cancelled = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
        tasks = (acquire, cancelled) if cancelled is not None else (acquire,)
        inner = None
        try:
            while True:
                done, _ = await asyncio.wait(tasks, timeout=_KEEPALIVE_SECONDS, return_when=asyncio.FIRST_COMPLETED)
                if cancelled in done or (cancel_event is not None and cancel_event.is_set()):
                    return
                if acquire in done:
                    await acquire
                    break
                # Keep-alive comments do not refresh the client's reply budget.
                yield {"event": "progress", "data": {"stage": "queued"}}
            inner = func(self, prompt, session_id, *args, _require_existing_session=queued, **kwargs)
            async for event in inner:
                yield event
        finally:
            try:
                if inner is not None:
                    await await_protected(inner.aclose())
            finally:
                try:
                    await cancel_and_drain(tasks)
                finally:
                    if acquire.done() and not acquire.cancelled() and acquire.exception() is None and acquire.result():
                        lock.release()
                    lock.requests -= 1

    return wrapped
