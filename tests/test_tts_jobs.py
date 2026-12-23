"""Speech jobs: order, sharing, cancelling, failing and shutting down without leftovers."""
# ruff: noqa: F401, F811 - the imported `tts` fixture is used by name
import asyncio
import io
from pathlib import Path
import threading

import pytest

from galgame2voice.services import audio_artifacts
from galgame2voice.services.tts_scheduler import SingleFlightCoordinator, TtsPriority, TtsScheduler
from tests.helpers.tts_stack import ENGINE_DEFAULT, LINE, speak, tts


@pytest.fixture
async def scheduler():
    owner = TtsScheduler()
    yield owner
    await asyncio.wait_for(owner.aclose(), 5)


class Job:
    """A job that reports when it runs and is cleaned up, and waits for `release`."""

    def __init__(self, *, stubborn=False):
        self.started, self.release, self.cleaning = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self.stubborn = stubborn

    async def run(self):
        self.started.set()
        try:
            await self.release.wait()
            return "done"
        finally:
            self.cleaning.set()
            if self.stubborn:
                await self.release.wait()

    async def stream(self):
        self.started.set()
        try:
            yield b"first"
            await self.release.wait()
            yield b"second"
        finally:
            self.cleaning.set()


async def _queued(scheduler, count):
    async def wait():
        while scheduler.get_queue_depth() < count:  # noqa: ASYNC110
            await asyncio.sleep(0)
    await asyncio.wait_for(wait(), 5)


async def _answer(value="next"):
    return value


async def test_jobs_run_by_priority_and_stale_ones_are_dropped(scheduler):
    order, blocker = [], Job()

    async def record(name):
        order.append(name)
        return name

    running = asyncio.create_task(scheduler.schedule(blocker.run))
    await blocker.started.wait()
    jobs = [asyncio.create_task(scheduler.schedule(
        lambda name=name: record(name), priority=priority, generation_id=generation,
    )) for name, priority, generation in (
        ("low", TtsPriority.LOW, "now"), ("stale", TtsPriority.HIGH, "old"), ("normal", TtsPriority.NORMAL, "now"),
        ("second normal", TtsPriority.NORMAL, "now"), ("high", TtsPriority.HIGH, "now"))]
    await _queued(scheduler, 5)
    assert scheduler.cancel_generation("old") == 1
    assert scheduler.cancel_generation("old") == scheduler.cancel_generation("") == 0
    blocker.release.set()
    assert await running == "done"
    results = await asyncio.gather(*jobs, return_exceptions=True)
    assert order == ["high", "normal", "second normal", "low"]
    assert isinstance(results[1], asyncio.CancelledError)
    assert [TtsPriority.from_options(options) for options in ({"_priority": "0"}, {"_priority": "bad"}, None)] == [
        TtsPriority.HIGH, TtsPriority.NORMAL, TtsPriority.NORMAL]


@pytest.mark.parametrize("kind", ["job", "stream"])
@pytest.mark.parametrize("how", ["caller", "generation"])
async def test_cancelling_the_running_job_frees_the_engine_for_the_next(scheduler, kind, how):
    job, received = Job(), []

    async def read():
        async for chunk in scheduler.schedule_stream(job.stream, generation_id="turn"):
            received.append(chunk)

    call = read() if kind == "stream" else scheduler.schedule(job.run, generation_id="turn")
    caller = asyncio.create_task(call)
    await asyncio.wait_for(job.started.wait(), 5)
    while kind == "stream" and not received:  # noqa: ASYNC110
        await asyncio.sleep(0)
    if how == "caller":
        caller.cancel()
    else:
        assert scheduler.cancel_generation("turn") == 1
    outcome = (await asyncio.gather(caller, return_exceptions=True))[0]
    assert (outcome is None) if (kind, how) == ("stream", "generation") else isinstance(outcome, asyncio.CancelledError)
    assert await asyncio.wait_for(scheduler.schedule(_answer), 5) == "next"
    assert job.cleaning.is_set() and scheduler.active_streams == 0
    assert scheduler.get_metrics()["cancelled_streams"] == (kind == "stream")
    assert received == ([b"first"] if kind == "stream" else [])


async def test_slow_listener_holds_the_producer_back_and_leaving_stops_it(scheduler):
    produced, tasks = [], asyncio.all_tasks()

    async def burst():
        for index in range(60):
            produced.append(index)
            yield b"%d" % index

    stream = scheduler.schedule_stream(burst)
    assert await anext(stream) == b"0" and scheduler.active_streams == 1
    for _ in range(50):
        await asyncio.sleep(0)
    assert len(produced) < 40
    await stream.aclose()
    assert await asyncio.wait_for(scheduler.schedule(_answer), 5) == "next"
    assert scheduler.active_streams == 0 and len(produced) < 40
    assert len(asyncio.all_tasks() - tasks) == 1  # the worker; no blocked put() is left holding a chunk
    assert [chunk async for chunk in scheduler.schedule_stream(burst)] == [b"%d" % index for index in range(60)]
    assert scheduler.get_metrics()["cancelled_streams"] == 1 and scheduler.avg_queue_wait_time >= 0


async def test_shutdown_wakes_everyone_waiting_and_allows_a_restart(scheduler):
    running, waiting = Job(), Job()
    active = asyncio.create_task(scheduler.schedule(running.run))
    await asyncio.wait_for(running.started.wait(), 5)
    queued = asyncio.create_task(scheduler.schedule(waiting.run, generation_id="queued"))
    stream = scheduler.schedule_stream(waiting.stream, generation_id="queued")
    reader = asyncio.create_task(anext(stream))
    await _queued(scheduler, 2)
    await asyncio.wait_for(scheduler.aclose(), 5)
    results = await asyncio.wait_for(asyncio.gather(active, queued, reader, return_exceptions=True), 5)
    assert [type(result) for result in results] == [asyncio.CancelledError] * 2 + [StopAsyncIteration]
    assert not waiting.started.is_set() and (scheduler.get_queue_depth(), scheduler.cancelled_streams) == (0, 1)
    assert await scheduler.schedule(_answer) == "next"


@pytest.mark.parametrize("generation", ["new", "old"])
async def test_job_ids_belong_to_their_current_owner(scheduler, generation):
    first, replacement = Job(stubborn=True), Job()
    caller = asyncio.create_task(scheduler.schedule(first.run, task_id="shared", generation_id="old"))
    await asyncio.wait_for(first.started.wait(), 5)
    for duplicate in (scheduler.schedule(_answer, task_id="shared", generation_id="new"),
                      anext(scheduler.schedule_stream(first.stream, task_id="shared", generation_id="new"))):
        with pytest.raises(ValueError, match="标识已占用"):
            await duplicate
    assert scheduler.cancel_generation("new") == 0 and scheduler.cancel_generation("old") == 1
    # The id is free again while the cancelled job is still cleaning up.
    await asyncio.wait_for(first.cleaning.wait(), 5)
    new_caller = asyncio.create_task(scheduler.schedule(
        replacement.run, task_id="shared", generation_id=generation))
    await _queued(scheduler, 1)
    assert generation == "old" or scheduler.cancel_generation("old") == 0
    first.release.set()
    await asyncio.wait_for(replacement.started.wait(), 5)
    assert scheduler.cancel_generation(generation) == 1
    results = await asyncio.gather(caller, new_caller, return_exceptions=True)
    assert all(isinstance(result, asyncio.CancelledError) for result in results)


async def _start_together(tts, *requests):
    """Starts the requests while the engine is busy with the first; returns them once all wait."""
    tts.engine.release.clear()
    tasks = []
    for request in requests:
        tasks.append(asyncio.create_task(request))
        await asyncio.wait_for(tts.engine.started.wait(), 5)
    await _queued(tts.scheduler, len(requests) - 1)
    return tasks


async def test_equal_requests_made_together_are_synthesized_once(tts):
    tasks = await _start_together(tts, *(speak(
        tts.service, mode, {**ENGINE_DEFAULT, "_generation_id": f"turn{index}"},
    ) for index, mode in enumerate(["bytes", "file", "stream"] * 4)))
    tts.engine.release.set()
    assert await asyncio.wait_for(asyncio.gather(*tasks), 10) == [tts.engine.audio] * 12
    assert len(tts.engine.calls) == 1
    assert (await tts.cache.get_stats())["total_misses"] == 12


@pytest.mark.parametrize("mode", ["bytes", "file", "stream"])
async def test_different_or_uncached_requests_are_not_shared(tts, mode):
    tasks = await _start_together(
        tts, speak(tts.service, mode), speak(tts.service, mode, text="別の台詞"),
        speak(tts.service, mode, use_cache=False), speak(tts.service, mode, use_cache=False))
    tts.engine.release.set()
    await asyncio.wait_for(asyncio.gather(*tasks), 10)
    assert [text for text, _ in tts.engine.calls] == [LINE, "別の台詞", LINE, LINE]


@pytest.mark.parametrize("mode", ["bytes", "file", "stream"])
@pytest.mark.parametrize("first", ["fails", "is cancelled"])
async def test_a_lost_request_does_not_take_an_equal_one_with_it(tts, mode, first):
    lost, kept = await _start_together(
        tts, *(speak(tts.service, mode, {**ENGINE_DEFAULT, "_generation_id": turn}) for turn in ("old", "new")))
    if first == "is cancelled":
        assert tts.scheduler.cancel_generation("old") == 1
    else:
        tts.engine.failures.append(RuntimeError("engine crashed"))
    tts.engine.release.set()
    outcome = (await asyncio.gather(lost, return_exceptions=True))[0]
    if first == "fails":
        assert "engine crashed" in str(outcome)
    else:
        assert outcome == b"" if mode == "stream" else isinstance(outcome, asyncio.CancelledError)
    assert await asyncio.wait_for(kept, 5) == tts.engine.audio
    assert len(tts.engine.calls) == 2


async def test_failure_reaches_everyone_sharing_the_job(scheduler):
    flights, calls, job = SingleFlightCoordinator(), [], Job()

    async def fail():
        calls.append(1)
        await job.run()
        raise RuntimeError("GPU OOM")

    async def fail_stream():
        yield b"first"
        raise RuntimeError("GPU OOM")

    waiting = [asyncio.create_task(flights.execute("key", fail)) for _ in range(4)]
    await asyncio.wait_for(job.started.wait(), 5)
    job.release.set()
    results = await asyncio.gather(*waiting, return_exceptions=True)
    assert [str(result) for result in results] == ["GPU OOM"] * 4 and len(calls) == 1
    assert await flights.execute("key", _answer) == "next"
    with pytest.raises(RuntimeError, match="GPU OOM"):
        assert [chunk async for chunk in scheduler.schedule_stream(fail_stream)]
    assert await scheduler.schedule(_answer) == "next"


@pytest.mark.parametrize("mode", ["bytes", "file", "stream"])
@pytest.mark.parametrize("changed", ["one.ckpt", "voice.pth", "joy.wav", "engine"])
async def test_voice_replaced_while_waiting_is_not_answered_with_old_audio(tts, mode, changed):
    options = {"_pre_resolved": True, "gpt_weights_path": str(tts.pack / "one.ckpt"),
               "sovits_weights_path": str(tts.pack / "voice.pth"), "ref_audio_path": str(tts.pack / "joy.wav")}
    first, second = await _start_together(
        tts, speak(tts.service, "bytes", options), speak(tts.service, mode, options))
    if changed == "engine":
        tts.engine.base_url = "http://engine-two.test"
    else:
        (tts.pack / changed).write_bytes(b"replacement contents")
    tts.engine.release.set()
    assert await first == tts.engine.audio
    with pytest.raises(ValueError, match="地址已改变" if changed == "engine" else "文件在等待合成期间发生变化"):
        await asyncio.wait_for(second, 5)
    assert len(tts.engine.calls) == 1


@pytest.mark.parametrize("finish", ["complete", "cancel", "close"])
async def test_only_a_complete_stream_is_saved(tts, finish):
    closed = asyncio.Event()

    async def upstream(*args, **kwargs):
        try:
            yield b"first"
            if finish != "complete":
                await asyncio.Event().wait()
            yield b"second"
        finally:
            closed.set()

    tts.engine.stream_tts = upstream
    stream = tts.service.stream_tts(LINE, {**ENGINE_DEFAULT, "_generation_id": "turn"})
    assert await anext(stream) == b"first"
    if finish == "close":
        await stream.aclose()
    else:
        if finish == "cancel":
            tts.scheduler.cancel_generation("turn")
        assert [chunk async for chunk in stream] == ([b"second"] if finish == "complete" else [])
    await asyncio.wait_for(closed.wait(), 5)
    saved = [path.read_bytes() for path in tts.cache.cache_dir.glob("*.wav")]
    assert saved == ([b"firstsecond"] if finish == "complete" else [])


@pytest.mark.parametrize("moment", ["disk full", "cancelled mid-write", "engine answers late", "result handed over"])
async def test_failed_or_cancelled_line_leaves_no_file(tts, monkeypatch, moment):
    old = tts.audio_dir / "old.wav"
    old.write_bytes(b"existing history audio")
    writing, release, real_open = threading.Event(), threading.Event(), Path.open

    class SlowDisk(io.FileIO):
        def write(self, data):
            super().write(data[:3])
            writing.set()
            if moment == "disk full":
                raise OSError("synthetic disk write failure")
            assert release.wait(5)
            return 3 + super().write(data[3:])

    if moment in ("disk full", "cancelled mid-write"):
        monkeypatch.setattr(Path, "open", lambda path, *args, **kwargs: (
            SlowDisk(path, *args) if args == ("xb",) else real_open(path, *args, **kwargs)))
    elif moment == "engine answers late":
        tts.engine.release.clear()

        async def stubborn(text, options=None):
            tts.engine.started.set()
            try:
                await tts.engine.release.wait()
            except asyncio.CancelledError:
                await tts.engine.release.wait()
            return tts.engine.audio

        tts.engine.synthesize = stubborn
    else:
        cleanup = tts.scheduler._cleanup_task_tracking
        monkeypatch.setattr(tts.scheduler, "_cleanup_task_tracking", lambda task: (cleanup(task), operation.cancel()))
    operation = asyncio.create_task(tts.service.synthesize_to_file(LINE, ENGINE_DEFAULT, use_cache=False))
    if moment == "disk full":
        with pytest.raises(OSError, match="synthetic disk"):
            await operation
    else:
        if moment == "cancelled mid-write":
            assert await asyncio.to_thread(writing.wait, 5)
        else:
            await asyncio.wait_for(tts.engine.started.wait(), 5)
        if moment != "result handed over":
            operation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(operation, 5)
    release.set()
    tts.engine.release.set()
    await asyncio.wait_for(tts.scheduler._queue.join(), 5)
    for _ in range(200):  # the abandoned writer thread removes its file after closing it
        if list(tts.audio_dir.glob("*.wav")) == [old]:
            break
        await asyncio.sleep(0.01)
    assert list(tts.audio_dir.glob("*.wav")) == [old]


@pytest.mark.parametrize("location,removed", [
    ("repair_0123456789ab.wav", True), ("voice_0123456789ab.wav", False),
    ("cache/repair_0123456789ab.wav", False), ("../repair_0123456789ab.wav", False),
])
async def test_dropping_a_repair_removes_only_its_own_file(tmp_path, monkeypatch, location, removed):
    audio_dir = tmp_path / "audio"
    (audio_dir / "cache").mkdir(parents=True)
    path = audio_dir / location
    path.write_bytes(b"voice")
    with monkeypatch.context() as fault:
        def locked(*args, **kwargs):
            raise PermissionError("synthetic Windows sharing violation")
        fault.setattr(Path, "unlink", locked)
        await audio_artifacts.discard_repair_audio(audio_dir, path)
    assert path.exists()
    await audio_artifacts.discard_repair_audio(audio_dir, path)
    assert path.exists() is not removed
