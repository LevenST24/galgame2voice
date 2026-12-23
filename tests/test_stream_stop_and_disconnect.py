"""Stop, a closed page, a closed app: what the player already saw is kept exactly once, and nothing keeps running."""

import asyncio
from unittest.mock import Mock

import aiosqlite
import pytest
from fastapi import FastAPI
from starlette.requests import ClientDisconnect

from galgame2voice.database import crud
from galgame2voice.routers import chat as chat_router
from galgame2voice.services.chat_pipelines import stream_lifecycle
from galgame2voice.utils.active_turns import stop_active_turns
from tests.stream_kit import affection, collect, coordinator_factory as coordinator_factory
from tests.stream_kit import data_of, forever, make_service, read_until, reply, rows, saved_reply, tokens_of

PROMPT = "你今天真可爱"  # one point for the turn and two for the compliment
TWO_LINES = reply(("谢谢你～", "ありがとう～", "happy"), ("我好开心。", "嬉しいです。", "happy"))
WHOLE_REPLY = [("user", PROMPT), ("assistant", "谢谢你～我好开心。")]


async def voice_never_ready(sentence, **kwargs):
    await forever()


def without_audio(lines):
    return [{key: value for key, value in line.items() if key != "audio"} for line in lines]


def cancel_after_reply_commit(monkeypatch, target):
    """Cancels `target()` right after the assistant message reaches the disk."""
    real_add, real_commit, armed, fired = crud.add_message, aiosqlite.Connection.commit, [], asyncio.Event()

    async def add(conn, message):
        saved = await real_add(conn, message)
        armed.extend([True] * (message.role == "assistant"))
        return saved

    async def commit(conn):
        await real_commit(conn)
        if armed and not fired.is_set():
            fired.set()
            target().cancel()

    monkeypatch.setattr(crud, "add_message", add)
    monkeypatch.setattr(aiosqlite.Connection, "commit", commit)
    return fired


@pytest.mark.parametrize("how", ["stop", "page_closed", "page_closed_while_saving"])
async def test_leaving_while_only_the_voice_is_missing_keeps_the_whole_reply_once(tmp_path, monkeypatch, how):
    service = await make_service(tmp_path, tokens_of(TWO_LINES), voice_never_ready)
    cancel, consumer = asyncio.Event(), None
    stream = service.stream_chat(PROMPT, session_id="s", cancel_event=cancel)
    events = []
    while {"stage": "voice"} not in data_of(events, "progress"):
        events += await read_until(stream, "progress")
    if how == "stop":
        cancel.set()
        [done] = data_of(await collect(stream), "done")
        assert done["truncated"] is False and done["chinese"] == "谢谢你～我好开心。"
        assert without_audio(done["lines"]) == data_of(events, "line")
        assert [line["audio"]["status"] for line in done["lines"]] == ["failed", "failed"]
    elif how == "page_closed":
        await stream.aclose()
    else:
        cancelled = cancel_after_reply_commit(monkeypatch, lambda: consumer)
        cancel.set()
        consumer = asyncio.create_task(collect(stream))
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(consumer, 10)
        assert cancelled.is_set()
    await service.aclose()
    assert await rows(service.db_path, "s") == WHOLE_REPLY
    assert await affection(service.db_path) == 3, "the turn counts once"


async def test_cancelling_right_after_a_finished_reply_is_saved_keeps_one_copy(tmp_path, monkeypatch):
    service = await make_service(tmp_path, tokens_of('{"chinese":"回答","japanese":""}'))
    cancelled = cancel_after_reply_commit(monkeypatch, lambda: turn)
    turn = asyncio.create_task(collect(service.stream_chat("问题", session_id="s")))
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(turn, 10)
    await service.aclose()
    assert cancelled.is_set() and await rows(service.db_path, "s") == [("user", "问题"), ("assistant", "回答")]


@pytest.mark.parametrize("ending", ["stop", "model_error", "page_closed"])
async def test_a_half_written_reply_is_saved_once_and_the_model_connection_closed(tmp_path, ending):
    fail, closing, may_close, closed = (asyncio.Event() for _ in range(4))

    async def tokens(*args, **kwargs):
        try:
            yield '{"chinese": "已经收到的内容'
            await fail.wait()
            raise RuntimeError("synthetic provider disconnect")
        finally:
            closing.set()
            await may_close.wait()  # raises if the stop interrupts this a second time
            closed.set()

    service = await make_service(tmp_path, tokens)
    cancel = asyncio.Event()
    stream = service.stream_chat(PROMPT, session_id="s", cancel_event=cancel)
    await read_until(stream, "text")
    {"stop": cancel, "model_error": fail, "page_closed": asyncio.Event()}[ending].set()
    leaving = asyncio.create_task(stream.aclose() if ending == "page_closed" else collect(stream))
    await asyncio.wait_for(closing.wait(), 2)
    for _ in range(5):
        await asyncio.sleep(0)
    assert not leaving.done() and not closed.is_set(), "the turn waits until the model connection is closed"
    may_close.set()
    events = await asyncio.wait_for(leaving, 2) or []
    await service.aclose()
    assert closed.is_set()
    assert [event["event"] for event in events] == {
        "stop": ["done"], "model_error": ["error"], "page_closed": []}[ending]
    if ending == "stop":
        assert events[0]["data"]["truncated"] is True and events[0]["data"]["chinese"] == "已经收到的内容"
    assert await rows(service.db_path, "s") == [("user", PROMPT), ("assistant", "已经收到的内容")]
    [(question, _), (_, answered)] = await rows(service.db_path, "s", "id, reply_to_message_id")
    assert answered == question, "the page finds the reply of its question after a reload"
    assert await affection(service.db_path) == 0


@pytest.mark.parametrize("phase", ["choosing_model", "waiting_for_first_word"])
async def test_leaving_before_the_reply_starts_takes_the_question_back(tmp_path, phase):
    entered = asyncio.Event()

    async def hang(*args, **kwargs):
        entered.set()
        await forever()

    async def tokens(*args, **kwargs):
        await hang()
        yield "never"

    service = await make_service(tmp_path, tokens)
    if phase == "choosing_model":
        service._get_active_llm_adapter = hang
    turn = asyncio.create_task(collect(service.stream_chat("问题", session_id="s", cancel_event=asyncio.Event())))
    await asyncio.wait_for(entered.wait(), 5)
    turn.cancel()
    await asyncio.gather(turn, return_exceptions=True)
    await service.aclose()
    assert await rows(service.db_path, "s") == []


async def test_a_turn_stopped_before_it_starts_does_nothing(tmp_path):
    service = await make_service(tmp_path, tokens_of("never"))
    cancel = asyncio.Event()
    cancel.set()
    assert await collect(service.stream_chat("问题", session_id="s", cancel_event=cancel)) == []
    assert await rows(service.db_path, "s") == []


@pytest.mark.parametrize("ending", ["stop", "error", "page_closed"])
@pytest.mark.parametrize("voice_done", [False, True])
async def test_only_the_lines_the_page_received_are_kept(coordinator_factory, monkeypatch, ending, voice_done):
    """Three lines are written, but the page reads only the first before the turn ends."""
    cancel, never = asyncio.Event(), asyncio.Event()
    coordinator, tts, database = coordinator_factory(cancel_event=cancel)
    if not voice_done:
        tts.synthesize_to_file.side_effect = voice_never_ready
    pump = coordinator._pump_events

    async def everything_is_queued_first(run):
        await asyncio.wait_for(run.producer_task, 2)
        if voice_done:
            await asyncio.wait_for(run.worker_task, 2)
        queued = [run.event_queue.get_nowait() for _ in range(run.event_queue.qsize())]
        for event in queued:
            run.event_queue.put_nowait(event)
            if ending == "error" and isinstance(event, dict) and event["event"] == "line" and not never.is_set():
                never.set()
                run.event_queue.put_nowait({"event": "error", "data": {"error": "synthetic"}})
        async for event in pump(run):
            yield event

    monkeypatch.setattr(coordinator, "_pump_events", everything_is_queued_first)
    stream = coordinator.stream()
    received = data_of(await read_until(stream, "line"), "line")
    assert len(coordinator.run.lines) == 3
    rest = []
    if ending == "page_closed":
        await asyncio.wait_for(stream.aclose(), 2)
    else:
        if ending == "stop":
            cancel.set()
        rest = await asyncio.wait_for(collect(stream), 3)
    assert not {event["event"] for event in rest} & {"line", "line_audio", "audio_chunk"}
    saved = await saved_reply(database)
    assert without_audio(saved.lines) == received and saved.content_chinese.startswith("第一句。")
    [audio] = [line["audio"] for line in saved.lines]
    assert audio["status"] == ("ready" if voice_done else "failed") and bool(audio["chunks"]) is voice_done
    if ending == "stop":
        assert rest[-1]["data"]["lines"] == saved.lines and rest[-1]["data"]["message_id"] == saved.id


@pytest.mark.parametrize(("line", "stop_at", "status"), [
    (("……", "……"), "line_audio", "skipped"),
    (("第一句。", "一番です。"), "line_audio", "ready"), (("失败句。", "失敗です。"), "line_audio", "failed"),
    # The voice is finished, but the page has not been told yet.
    (("第一句。", "一番です。"), "voice_settled", "ready"), (("失败句。", "失敗です。"), "voice_settled", "failed"),
    (("第一句。", "一番です。"), "line", "failed"),
])
async def test_a_stopped_line_remembers_whether_it_can_be_played(coordinator_factory, line, stop_at, status):
    cancel = asyncio.Event()
    coordinator, tts, database = coordinator_factory(tokens=tokens_of(reply(line), then=forever), cancel_event=cancel)
    settle = coordinator._settle_chunk
    if stop_at == "voice_settled":
        coordinator._settle_chunk = lambda *args, **kwargs: (settle(*args, **kwargs), cancel.set())[0]
    elif stop_at == "line":
        tts.synthesize_to_file.side_effect = voice_never_ready
    stream = coordinator.stream()
    if stop_at != "voice_settled":
        await read_until(stream, stop_at)
        cancel.set()
    assert (await asyncio.wait_for(collect(stream), 5))[-1]["data"]["truncated"] is True
    [saved] = (await saved_reply(database)).lines
    assert (saved["zh"], saved["audio"]["status"]) == (line[0], status)
    assert [chunk["sentence"] for chunk in saved["audio"]["chunks"]] == [line[1]] * (status == "ready")


async def test_stopping_after_a_stray_think_close_keeps_the_line_already_shown(coordinator_factory):
    cancel, line_shown = asyncio.Event(), asyncio.Event()

    async def tokens(*args, **kwargs):
        yield reply(("你好呀", "こんにちは"))
        await asyncio.wait_for(line_shown.wait(), 2)
        yield "</think>"
        await asyncio.sleep(0)
        cancel.set()
        await forever()

    coordinator, _, database = coordinator_factory(tokens=tokens, cancel_event=cancel)
    stream = coordinator.stream()
    await read_until(stream, "line")
    line_shown.set()
    done, saved = (await collect(stream))[-1]["data"], await saved_reply(database)
    assert (done["truncated"], done["reply_format"]) == (True, "lines")
    assert (done["chinese"], done["japanese"]) == (saved.content_chinese, saved.content_japanese)
    assert (saved.content_chinese, saved.content_japanese) == ("你好呀", "こんにちは")


@pytest.mark.parametrize("step", ["_concat_audio_chunks", "record_chat_turn", "save_full", "settle"])
async def test_a_stop_during_the_last_steps_still_ends_with_the_saved_reply(coordinator_factory, monkeypatch, step):
    cancel = asyncio.Event()
    coordinator, _, database = coordinator_factory(cancel_event=cancel)
    owner = {"record_chat_turn": coordinator.metrics_collector, "save_full": coordinator.turn_store,
             "settle": coordinator.affection}.get(step, coordinator)
    original = getattr(owner, step)

    async def stopped_meanwhile(*args, **kwargs):
        cancel.set()
        await asyncio.sleep(0)
        return await original(*args, **kwargs)

    monkeypatch.setattr(owner, step, stopped_meanwhile)
    events = await asyncio.wait_for(collect(coordinator), 3)
    [done] = data_of(events, "done")
    assert events[-1]["data"] is done and done["truncated"] is True
    assert (await saved_reply(database)).lines == done["lines"] and len(done["lines"]) == 3


async def test_closing_the_page_with_a_full_queue_stops_all_work(coordinator_factory):
    many, before = reply(*[(f"第{i}句。", f"{i}番です。") for i in range(300)]), asyncio.all_tasks()
    coordinator, _, database = coordinator_factory(tokens=tokens_of(many))
    stream = coordinator.stream()
    await read_until(stream, "line")
    run = coordinator.run
    for _ in range(500):
        if run.event_queue.full():
            break
        await asyncio.sleep(0.01)
    assert run.event_queue.full()
    await asyncio.wait_for(stream.aclose(), 2)
    assert run.producer_task.done() and run.worker_task.done() and not asyncio.all_tasks() - before
    assert [line["zh"] for line in (await saved_reply(database)).lines] == ["第0句。"]


async def test_the_turn_still_ends_when_the_voice_queue_cannot_be_cancelled(tmp_path, monkeypatch):
    monkeypatch.setattr(stream_lifecycle, "get_tts_scheduler", Mock(side_effect=RuntimeError("synthetic")))
    service = await make_service(tmp_path, tokens_of(TWO_LINES), voice_never_ready)
    stream = service.stream_chat(PROMPT, session_id="s")
    await read_until(stream, "line")
    await asyncio.wait_for(stream.aclose(), 2)
    assert len(await rows(service.db_path, "s")) == 2


def http_scope(spec_version):
    return {
        "type": "http", "asgi": {"version": "3.0", "spec_version": spec_version}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": "/api/chat/stream", "raw_path": b"/api/chat/stream",
        "query_string": b"", "headers": [(b"content-type", b"application/json")], "root_path": "",
        "client": ("127.0.0.1", 12345), "server": ("127.0.0.1", 8000),
    }


@pytest.mark.parametrize(("spec_version", "how"), [
    ("2.3", "disconnect_message"), ("2.4", "disconnect_message"), ("2.4", "send_fails"),
    ("2.4", "send_fails_at_once"), ("2.4", "app_window_closed"),
])
async def test_a_dropped_http_stream_stops_the_turn_and_keeps_its_text(tmp_path, monkeypatch, spec_version, how):
    text_sent, gone, body_read = asyncio.Event(), asyncio.Event(), asyncio.Event()
    service = await make_service(tmp_path, tokens_of('{"chinese": "断连前的回复', then=forever))
    monkeypatch.setattr(chat_router, "get_chat_service", lambda: service)
    app = FastAPI()
    app.include_router(chat_router.router)

    async def receive():
        if not body_read.is_set():
            body_read.set()
            return {"type": "http.request", "body": '{"prompt":"问题","session_id":"s"}'.encode(), "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if how == "send_fails_at_once":
            raise OSError("synthetic disconnected socket")
        if b"event: text" in message.get("body", b""):
            text_sent.set()
            if how == "send_fails":
                raise OSError("synthetic disconnected socket")

    before = asyncio.all_tasks()
    serving = asyncio.create_task(app(http_scope(spec_version), receive, send))
    if how != "send_fails_at_once":
        await asyncio.wait_for(text_sent.wait(), 5)
    if how == "disconnect_message":
        gone.set()
    elif how == "app_window_closed":  # Windows calls the console handler on a thread of its own.
        assert await asyncio.to_thread(stop_active_turns, 3) is True
    if how.startswith("send_fails"):
        with pytest.raises(ClientDisconnect):
            await asyncio.wait_for(serving, 5)
    else:
        await asyncio.wait_for(serving, 5)
    kept = [] if how == "send_fails_at_once" else [("user", "问题"), ("assistant", "断连前的回复")]
    assert await rows(service.db_path, "s") == kept
    await service.aclose()
    await asyncio.sleep(0)
    assert not asyncio.all_tasks() - before, "nothing of the turn keeps running"
