"""Own a streamed turn's background tasks: stop them once, and wait for every one before the turn settles."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from galgame2voice.services.tts_scheduler import get_tts_scheduler

logger = logging.getLogger("galgame2voice.services.chat_pipelines.stream_lifecycle")

# Internal sentinels marking pipeline completion or cancellation
_SENTINEL = object()
_CANCEL_SENTINEL = object()


def cancel_scheduled_voice(run: Any, where: str) -> None:
    """Drop this turn's queued synthesis; the scheduler failing to do so is not fatal."""
    try:
        get_tts_scheduler().cancel_generation(run.stream_gen_id)
    except Exception as cancel_err:
        logger.debug("Non-critical: error cancelling generation in %s: %s", where, cancel_err)


def request_pipeline_stop(run: Any) -> None:
    """Request cancellation once, so a later stop cannot interrupt finally cleanup."""
    run.shutdown_event.set()
    for task in (run.producer_task, run.worker_task):
        if task is not None and not task.done() and task not in run.cancel_requested:
            run.cancel_requested.add(task)
            task.cancel()


async def watch_cancel(run: Any) -> None:
    """Wait for the user's stop, then stop the pipeline and wake both of its queues."""
    if not run.cancel_event:
        return
    await run.cancel_event.wait()
    cancel_scheduled_voice(run, "_watch_cancel")
    request_pipeline_stop(run)
    try:
        run.tts_queue.put_nowait(None)
    except (asyncio.QueueFull, Exception):
        pass
    try:
        run.event_queue.put_nowait(_CANCEL_SENTINEL)
    except (asyncio.QueueFull, Exception):
        pass


async def reap_pipeline_tasks(run: Any) -> None:
    """Stop the cancel watcher, producer and worker however the stream ended, and wait for each to finish.

    Waiting keeps an orphaned task from holding the TTS inference lock, and lets the
    turn's state settle only after nothing can still write to it.
    """
    cancel_scheduled_voice(run, "_teardown")

    if run.cancel_monitor and not run.cancel_monitor.done():
        run.cancel_monitor.cancel()
        try:
            await run.cancel_monitor
        except (asyncio.CancelledError, Exception):
            pass

    request_pipeline_stop(run)
    voice_pipe = getattr(run, "tts_pipe", None)
    early_voice = voice_pipe.drop_early_voice() if voice_pipe is not None else None
    for task in (run.producer_task, run.worker_task, early_voice):
        if task is None:
            continue
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as task_exc:
            logger.debug("Pipeline task ended with exception: %s", task_exc)


__all__ = [
    "_CANCEL_SENTINEL",
    "_SENTINEL",
    "cancel_scheduled_voice",
    "reap_pipeline_tasks",
    "request_pipeline_stop",
    "watch_cancel",
]
