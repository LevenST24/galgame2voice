"""
Single-flight coordination, priority, and task primitives for TTS scheduling.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Callable, Coroutine, Optional, TypeVar

logger = logging.getLogger("galgame2voice.services.tts_scheduler")

T = TypeVar("T")


class _StreamSentinel:
    """Sentinel indicating end of stream."""


class _StreamCancelled:
    """Sentinel indicating stream was cancelled."""


@dataclass
class _StreamError:
    exc: BaseException


_STREAM_EOF = _StreamSentinel()
_STREAM_CANCELLED = _StreamCancelled()


async def _safe_put_chunk(
    queue: asyncio.Queue,
    item: Any,
    stop_event: asyncio.Event,
) -> bool:
    """
    Puts item into bounded queue with backpressure.
    Returns False immediately if stop_event is set or if cancelled.
    """
    if stop_event.is_set():
        return False

    try:
        # Fast path: non-blocking enqueue without task creation overhead
        queue.put_nowait(item)
        return True
    except asyncio.QueueFull:
        # Queue full; fall back to racing async put against stop_event
        pass

    put_task = asyncio.create_task(queue.put(item))
    stop_task = asyncio.create_task(stop_event.wait())
    try:
        done, _ = await asyncio.wait(
            [put_task, stop_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
        return put_task in done and not stop_event.is_set()
    finally:
        # Cancellation of the producer must also reap both helper tasks.
        # Otherwise a put() can retain an audio chunk indefinitely after abort.
        for helper in (put_task, stop_task):
            if not helper.done():
                helper.cancel()
        await asyncio.gather(put_task, stop_task, return_exceptions=True)


class TtsPriority(IntEnum):
    """Execution priority levels for queued TTS synthesis tasks (0=HIGH, 1=NORMAL, 2=LOW)."""

    HIGH = 0      # Active playing sentence (critical user-facing path)
    NORMAL = 1    # Next sentence prefetch
    LOW = 2       # Background character/emotion preheat

    @classmethod
    def from_options(
        cls,
        options: dict[str, Any] | None = None,
        default: Optional["TtsPriority"] = None,
    ) -> "TtsPriority":
        """
        Parses TTS scheduling priority from options dict (under '_priority' key).
        Safely falls back to default (NORMAL) on missing, invalid, or malformed values.
        """
        fallback = default if default is not None else cls.NORMAL
        if not options:
            return fallback
        raw_prio = options.get("_priority", fallback)
        try:
            return cls(int(raw_prio))
        except (ValueError, TypeError):
            return fallback


class SingleFlightCoordinator:
    """
    Coalesces concurrent operations on identical keys into a single in-flight execution.
    Subsequent callers await the single leader's result instead of duplicating GPU inference.
    """

    def __init__(self) -> None:
        self._flights: dict[str, asyncio.Future] = {}
        self._lock: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def _ensure_lock(self) -> asyncio.Lock:
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        if self._lock is None or self._loop is None or self._loop is not current_loop or self._loop.is_closed():
            self._loop = current_loop
            self._lock = asyncio.Lock()
            self._flights.clear()
        return self._lock

    async def execute(self, key: str, coro_fn: Callable[[], Coroutine[Any, Any, T]]) -> T:
        """Executes coro_fn if key is not in flight; otherwise waits for existing flight."""
        if not key:
            return await coro_fn()

        lock = self._ensure_lock()
        async with lock:
            if key in self._flights:
                fut = self._flights[key]
                is_leader = False
            else:
                loop = asyncio.get_running_loop()
                fut = loop.create_future()
                self._flights[key] = fut
                is_leader = True

        if not is_leader:
            logger.debug("SingleFlight: joined existing in-flight task for key %s", key[:16])
            return await asyncio.shield(fut)

        try:
            result = await coro_fn()
            if not fut.done():
                fut.set_result(result)
            return result
        except BaseException as exc:
            if not fut.done():
                fut.set_exception(exc)
                # The leader re-raises directly; followers still receive this
                # exception when awaiting the future, even after retrieval.
                fut.exception()
            raise
        finally:
            async with lock:
                self._flights.pop(key, None)


@dataclass(order=True)
class ScheduledTtsTask:
    """Internal task tracking wrapper for prioritized scheduling of TTS jobs."""

    priority: int
    seq: int
    task_id: str = field(compare=False)
    generation_id: str | None = field(compare=False)
    coro_fn: Callable[[], Coroutine[Any, Any, Any]] | None = field(compare=False, default=None)
    future: asyncio.Future = field(compare=False, default=None)
    created_at: float = field(compare=False, default_factory=time.monotonic)
    cancelled: bool = field(compare=False, default=False)
    is_stream: bool = field(compare=False, default=False)
    stream_fn: Callable[[], Any] | None = field(compare=False, default=None)
    stream_queue: asyncio.Queue | None = field(compare=False, default=None)
    stop_event: asyncio.Event | None = field(compare=False, default=None)
    stream_cancelled_counted: bool = field(compare=False, default=False)
    execution_task: asyncio.Task | None = field(compare=False, default=None)
