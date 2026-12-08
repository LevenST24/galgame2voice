"""stream_lifecycle: a turn's background tasks are stopped once and all waited for before the turn settles."""

import asyncio
from types import SimpleNamespace

import pytest

from galgame2voice.services.chat_pipelines import stream_lifecycle
from galgame2voice.services.chat_pipelines.stream_lifecycle import (
    _CANCEL_SENTINEL,
    reap_pipeline_tasks,
    request_pipeline_stop,
    watch_cancel,
)


def _run(producer_task=None, worker_task=None):
    return SimpleNamespace(
        stream_gen_id="gen", producer_task=producer_task, worker_task=worker_task, cancel_monitor=None,
        cancel_event=asyncio.Event(), cancel_requested=set(), shutdown_event=asyncio.Event(),
        tts_queue=asyncio.Queue(), event_queue=asyncio.Queue(),
    )


@pytest.fixture
def scheduler(monkeypatch):
    cancelled = []
    monkeypatch.setattr(
        stream_lifecycle, "get_tts_scheduler", lambda: SimpleNamespace(cancel_generation=cancelled.append),
    )
    return cancelled


async def test_second_stop_request_does_not_interrupt_a_task_already_cleaning_up():
    cleaning, release = asyncio.Event(), asyncio.Event()
    finished = []

    async def producer():
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            finished.append(True)

    run = _run()
    run.producer_task = asyncio.create_task(producer())
    await asyncio.sleep(0)

    request_pipeline_stop(run)
    await cleaning.wait()
    request_pipeline_stop(run)
    release.set()
    await asyncio.gather(run.producer_task, return_exceptions=True)

    assert run.shutdown_event.is_set()
    assert finished == [True]


async def test_watch_cancel_stops_the_pipeline_and_wakes_both_queues(scheduler):
    run = _run(producer_task=asyncio.create_task(asyncio.Event().wait()))
    run.cancel_event.set()

    await watch_cancel(run)
    await asyncio.gather(run.producer_task, return_exceptions=True)

    assert scheduler == ["gen"]
    assert run.producer_task.cancelled()
    assert run.tts_queue.get_nowait() is None
    assert run.event_queue.get_nowait() is _CANCEL_SENTINEL


async def test_reap_waits_for_every_task_however_it_ended(scheduler):
    async def fails():
        raise RuntimeError("synthetic worker failure")

    run = _run(
        producer_task=asyncio.create_task(asyncio.Event().wait()),
        worker_task=asyncio.create_task(fails()),
    )
    run.cancel_monitor = asyncio.create_task(watch_cancel(run))
    await asyncio.sleep(0)

    await reap_pipeline_tasks(run)

    assert scheduler == ["gen"]
    assert run.cancel_monitor.cancelled()
    assert run.producer_task.done() and run.worker_task.done()
    assert run.tts_queue.empty() and run.event_queue.empty()


async def test_reap_goes_on_when_the_scheduler_cannot_cancel(monkeypatch):
    def broken():
        raise RuntimeError("synthetic scheduler failure")

    monkeypatch.setattr(stream_lifecycle, "get_tts_scheduler", broken)
    run = _run(producer_task=asyncio.create_task(asyncio.Event().wait()))

    await reap_pipeline_tasks(run)

    assert run.producer_task.cancelled()
