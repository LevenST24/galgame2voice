"""Line lifecycle contracts against the real parser/coordinator and shared fakes."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator
from galgame2voice.services.chat_pipelines.line_builder import build_lines


@pytest.fixture
async def coordinator_factory(tmp_path, mock_llm_server, mock_gpt_sovits):
    database = tmp_path / "stream.db"
    await init_db(database)
    async with get_db(database) as conn:
        user = await crud.add_message(conn, MessageCreate(session_id="lines", role="user", content_chinese="问题"))

    async def synthesize(sentence, **kwargs):
        mock_gpt_sovits.fail_on_step("tts" if "失敗" in sentence else None)
        response = await mock_gpt_sovits.handle_request("GET", "/tts", params={"text": sentence})
        if response.is_error:
            raise RuntimeError("synthetic TTS failure")
        path = tmp_path / f"{kwargs['filename_prefix']}.wav"
        path.write_bytes(response.content)
        return f"/audio/{path.name}", path, {}

    tts = SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=synthesize))

    def create(*, zh="第一句。第二句。第三句。", ja="一番です。二番です。三番です。", lines=None, tokens=None, **kwargs):
        async def default_tokens(*args, **options):
            built = lines if lines is not None else [
                {"zh": item["zh"], "ja": item["ja"], "emotion": item["emotion"], "act": item["act"]}
                for item in build_lines(zh, ja, "gentle")
            ]
            raw = json.dumps({"tts": {"emotion": "gentle"}, "lines": built}, ensure_ascii=False)
            for event in mock_llm_server.generate_streaming_chunks(raw):
                if event.startswith("data: [DONE]"):
                    break
                payload = json.loads(event.removeprefix("data: "))
                yield payload["choices"][0]["delta"].get("content", "")
                await asyncio.sleep(0)

        coordinator = StreamCoordinator(
            adapter=SimpleNamespace(stream_chat=tokens or default_tokens, api_key="synthetic"),
            messages=[], model_name="test", actual_provider_id="custom", session_id="lines", prompt="问题",
            user_msg=user, tts_service=tts, db_path=str(database),
            metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
            affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(
                side_effect=lambda **kw: {"emotion": kw.get("explicit_emotion") or "gentle"},
            )),
            **{"concat_wav_fn": lambda *args: True, **kwargs},
        )
        return coordinator, tts, database

    return create


def assert_lifecycle(events):
    assert events[-1]["event"] == "done"
    lines = [event["data"] for event in events if event["event"] == "line"]
    audio = [event["data"] for event in events if event["event"] == "line_audio"]
    assert [line["index"] for line in lines] == list(range(len(lines)))
    assert [item["line"] for item in audio] == list(range(len(lines)))
    for line in lines:
        assert set(line) == {"index", "zh", "ja", "emotion", "act"}
        line_position = next(i for i, e in enumerate(events) if e["event"] == "line" and e["data"]["index"] == line["index"])
        audio_position = next(i for i, e in enumerate(events) if e["event"] == "line_audio" and e["data"]["line"] == line["index"])
        assert line_position < audio_position < len(events) - 1
        chunks = [e["data"] for e in events[:audio_position] if e["event"] == "audio_chunk" and e["data"].get("line") == line["index"]]
        actual = next(item for item in audio if item["line"] == line["index"])
        expected_chunks = [
            {"index": c["index"], "line": c["line"], "audio_url": c["audio_url"], "sentence": c["sentence"]}
            for c in chunks
        ]
        assert actual["chunks"] == expected_chunks
    expected_done_lines = [
        dict(
            line,
            audio={
                "status": next(item["status"] for item in audio if item["line"] == line["index"]),
                "chunks": next(item["chunks"] for item in audio if item["line"] == line["index"]),
            },
        )
        for line in lines
    ]
    assert events[-1]["data"]["lines"] == expected_done_lines
    return lines, audio


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["normal", "failure"])
async def test_line_events_and_tts_status(coordinator_factory, mode):
    coordinator, tts, database = coordinator_factory(
        ja="一番です。失敗です。三番です。" if mode == "failure" else "一番です。二番です。三番です。",
    )
    events = [event async for event in coordinator]
    lines, audio = assert_lifecycle(events)
    assert len(lines) == 3
    assert [item["status"] for item in audio] == {
        "normal": ["ready"] * 3,
        "failure": ["ready", "failed", "ready"],
    }[mode]
    if mode == "failure":
        assert audio[1]["error"]
        assert len([e for e in events if e["event"] == "audio_chunk_error"]) == 1
    async with get_db(database) as conn:
        history = await crud.get_recent_messages(conn, "lines")
        assert history[-1].lines == events[-1]["data"]["lines"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("zh", "ja", "statuses"), [
    ("沉默……", "……", ["skipped"]),
    ("第一句。第二句。第三句。", "一番です。", ["ready"]),
    ("第一句。", "一番です。二番です。三番です。", ["ready"]),
    ("只有中文。再说一句。", "", ["skipped", "skipped"]),
    ("", "一番です。二番です。", ["ready", "ready"]),
    ("", "", []),
])
async def test_nonvocal_and_trailing_lines(coordinator_factory, zh, ja, statuses):
    coordinator, tts, database = coordinator_factory(zh=zh, ja=ja)
    events = [event async for event in coordinator]
    if not zh and not ja:
        assert len(events) == 2
        assert events[0]["event"] == "turn_started"
        assert events[0]["data"]["session_id"] == "lines"
        assert isinstance(events[0]["data"]["user_message_id"], int) and events[0]["data"]["user_message_id"] > 0
        assert events[1]["event"] == "error"
        data = events[1]["data"]
        assert {key: data[key] for key in ("error", "error_code", "kind", "status_code")} == {
            "error": "模型这次没有返回任何内容，可以重新发送或换个模型试试。",
            "error_code": "empty_reply", "kind": "empty_reply", "status_code": 200,
        }
        # The stable diagnostic fields ride along with the legacy ones (tests/contracts/provider_diagnostics_v1.json).
        assert data["diagnostic_code"] == "EMPTY_REPLY"
        assert data["retryable"] is True
        tts.synthesize_to_file.assert_not_awaited()
        async with get_db(database) as conn:
            assert await crud.get_recent_messages(conn, "lines") == []
        return
    lines, audio = assert_lifecycle(events)
    assert [item["status"] for item in audio] == statuses


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["cancel", "error"])
async def test_cancel_or_fatal_error_is_terminal(coordinator_factory, ending):
    cancel, release = asyncio.Event(), asyncio.Event()

    async def tokens(*args, **kwargs):
        yield (
            '{"tts":{"emotion":"gentle"},"lines":['
            '{"zh":"第一句。","ja":"一番です。","emotion":"gentle"},'
            '{"zh":"第二句。","ja":"二番です。","emotion":"gentle"},'
        )
        await release.wait()
        if ending == "error":
            raise RuntimeError("synthetic provider disconnect")
        yield '{"zh":"第三句。","ja":"三番です。","emotion":"gentle"}]}'

    coordinator, _, database = coordinator_factory(tokens=tokens, cancel_event=cancel)
    stream = coordinator.stream()
    events = []
    try:
        while not any(event["event"] == "line" for event in events):
            events.append(await asyncio.wait_for(stream.__anext__(), 2))
        if ending == "cancel":
            cancel.set()
        else:
            release.set()
        remainder = [event async for event in stream]
        if ending == "cancel":
            assert len(remainder) == 1
            assert remainder[0]["event"] == "done"
            assert remainder[0]["data"]["truncated"] is True
            assert len(remainder[0]["data"]["lines"]) >= 1
            assert remainder[0]["data"]["lines"][-1]["audio"]["status"] in {"ready", "failed"}
        else:
            assert remainder[-1]["event"] == "error"
            assert not any(event["event"] == "done" for event in remainder)
        async with get_db(database) as conn:
            saved = await crud.get_recent_messages(conn, "lines")
            assert saved[-1].role == "assistant" and saved[-1].lines is not None
    finally:
        release.set()
        await stream.aclose()


@pytest.mark.asyncio
async def test_first_line_is_published_before_provider_eof(coordinator_factory):
    release = asyncio.Event()

    async def tokens(*args, **kwargs):
        yield (
            '{"tts":{"emotion":"gentle"},"lines":['
            '{"zh":"第一句。","ja":"一番です。","emotion":"gentle"},'
        )
        await release.wait()
        yield (
            '{"zh":"第二句。","ja":"二番です。","emotion":"gentle"},'
            '{"zh":"第三句。","ja":"三番です。","emotion":"gentle"}]}'
        )

    coordinator, _, _ = coordinator_factory(tokens=tokens)
    stream = coordinator.stream()
    try:
        while True:
            event = await asyncio.wait_for(stream.__anext__(), 2)
            if event["event"] == "line":
                assert event["data"]["index"] == 0
                assert event["data"]["ja"] == "一番です。"
                assert not release.is_set()
                break
        release.set()
        assert [event async for event in stream][-1]["event"] == "done"
    finally:
        release.set()
        await stream.aclose()


async def collect_stream(stream):
    return [event async for event in stream]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["_concat_audio_chunks", "metrics", "save_full", "affection"])
async def test_cancel_during_success_finalization_keeps_done(coordinator_factory, monkeypatch, operation):
    cancel = asyncio.Event()
    coordinator, _, database = coordinator_factory(zh="A!", ja="one!", cancel_event=cancel)
    owner, name = {
        "metrics": (coordinator.metrics_collector, "record_chat_turn"),
        "save_full": (coordinator.turn_store, "save_full"),
        "affection": (coordinator.affection, "settle"),
    }.get(operation, (coordinator, operation))
    original = getattr(owner, name)

    async def cancel_during_await(*args, **kwargs):
        cancel.set()
        await asyncio.sleep(0)
        return await original(*args, **kwargs)

    monkeypatch.setattr(owner, name, cancel_during_await)
    events = await asyncio.wait_for(collect_stream(coordinator), 3)
    assert events[-1]["event"] == "done"
    assert events[-1]["data"]["truncated"] is True
    assert len([e for e in events if e["event"] == "done"]) == 1
    async with get_db(database) as conn:
        saved = await crud.get_recent_messages(conn, "lines")
        assert saved[-1].lines == events[-1]["data"]["lines"]


@pytest.mark.asyncio
async def test_disconnect_with_full_event_queue_reaps_tasks_and_persists(coordinator_factory, monkeypatch):
    coordinator, _, database = coordinator_factory(zh="A!" * 100, ja="one!" * 100)
    run = coordinator._init_stream_run()
    full = asyncio.Event()
    original = coordinator._put_with_cancel

    async def observe_full(queue, item, *args, **kwargs):
        if queue is run.event_queue and queue.full():
            full.set()
        return await original(queue, item, *args, **kwargs)

    monkeypatch.setattr(coordinator, "_init_stream_run", lambda: run)
    monkeypatch.setattr(coordinator, "_put_with_cancel", observe_full)
    stream = coordinator.stream()
    close_task = None
    try:
        while (await asyncio.wait_for(anext(stream), 3))["event"] != "line":
            pass
        await asyncio.wait_for(full.wait(), 3)
        assert run.event_queue.full()
        close_task = asyncio.create_task(stream.aclose())
        await asyncio.wait_for(asyncio.shield(close_task), 2)
        assert run.producer_task.done() and run.worker_task.done()
        async with get_db(database) as conn:
            saved = await crud.get_recent_messages(conn, "lines")
            assert saved[-1].role == "assistant"
            assert [line["index"] for line in saved[-1].lines] == [0]
    finally:
        # A failing implementation must still leave the test runner responsive.
        while not run.event_queue.empty():
            run.event_queue.get_nowait()
        while not run.tts_queue.empty():
            run.tts_queue.get_nowait()
        for task in (run.producer_task, run.worker_task):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.wait_for(asyncio.gather(run.producer_task, run.worker_task, return_exceptions=True), 2)
        if close_task is not None:
            await asyncio.wait_for(close_task, 2)
        await asyncio.wait_for(stream.aclose(), 2)


@pytest.mark.asyncio
async def test_overlapping_line_audio_emitters_do_not_skip_backpressured_line(coordinator_factory, monkeypatch):
    coordinator, _, _ = coordinator_factory()
    run = coordinator._init_stream_run()
    run.event_queue = asyncio.Queue(maxsize=1)
    run.event_queue.put_nowait("occupied")
    run.lines = build_lines("A!B!", "one!two!", "gentle")
    first = coordinator._line_audio_state(run, 0)
    second = coordinator._line_audio_state(run, 1)
    first["sealed"] = second["sealed"] = True
    second["pending"] = 1
    blocked, overlap = asyncio.Event(), asyncio.Event()
    original_put = coordinator._put_with_cancel
    original_state = coordinator._line_audio_state

    async def observe_put(queue, item, *args, **kwargs):
        if queue.full():
            blocked.set()
        return await original_put(queue, item, *args, **kwargs)

    def observe_state(current_run, index):
        if index == 1:
            overlap.set()
        return original_state(current_run, index)

    monkeypatch.setattr(coordinator, "_put_with_cancel", observe_put)
    monkeypatch.setattr(coordinator, "_line_audio_state", observe_state)
    emitter1 = asyncio.create_task(coordinator._try_emit_line_audio(run))
    await asyncio.wait_for(blocked.wait(), 1)
    entered = asyncio.Event()

    async def concurrent_emit():
        entered.set()
        await coordinator._try_emit_line_audio(run)

    emitter2 = asyncio.create_task(concurrent_emit())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        # The old emitter reaches line 1; the fixed emitter waits on the lock.
        assert overlap.is_set() or not emitter2.done()
        assert run.event_queue.get_nowait() == "occupied"
        await asyncio.wait_for(asyncio.gather(emitter1, emitter2), 1)
        assert (await asyncio.wait_for(run.event_queue.get(), 1))["data"]["line"] == 0
        second["pending"] = 0
        await asyncio.wait_for(coordinator._try_emit_line_audio(run), 1)
        assert (await asyncio.wait_for(run.event_queue.get(), 1))["data"]["line"] == 1
        assert run.next_line_audio_index == 2
    finally:
        for task in (emitter1, emitter2):
            if not task.done():
                task.cancel()
        await asyncio.wait_for(asyncio.gather(emitter1, emitter2, return_exceptions=True), 1)


@pytest.mark.asyncio
async def test_backpressure_keeps_chunk_before_terminal_line_audio(coordinator_factory, monkeypatch):
    blocked, release = asyncio.Event(), asyncio.Event()

    async def tokens(*args, **kwargs):
        yield '{"tts":{"emotion":"gentle"},"lines":[{"zh":"A!","ja":"one!","emotion":"gentle"},'
        await blocked.wait()
        yield '{"zh":"B!","ja":"two!","emotion":"gentle"}]}'

    coordinator, _, _ = coordinator_factory(tokens=tokens)
    run = coordinator._init_stream_run()
    monkeypatch.setattr(coordinator, "_init_stream_run", lambda: run)
    original = coordinator._put_with_cancel

    async def backpressure(queue, item, *args, **kwargs):
        if isinstance(item, dict) and item.get("event") == "audio_chunk" and item["data"]["index"] == 0:
            blocked.set()
            await release.wait()
        return await original(queue, item, *args, **kwargs)

    monkeypatch.setattr(coordinator, "_put_with_cancel", backpressure)
    stream = coordinator.stream()
    collecting = asyncio.create_task(collect_stream(stream))
    try:
        await asyncio.wait_for(blocked.wait(), 2)
        await asyncio.wait_for(run.producer_task, 2)
        assert not coordinator._line_audio_state(run, 0)["emitted"]
        release.set()
        events = await asyncio.wait_for(collecting, 3)
        assert_lifecycle(events)
    finally:
        release.set()
        if not collecting.done():
            collecting.cancel()
        await asyncio.wait_for(asyncio.gather(collecting, return_exceptions=True), 2)
        await asyncio.wait_for(stream.aclose(), 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["cancel", "error", "disconnect"])
@pytest.mark.parametrize("audio_settled", [False, True])
async def test_interrupted_snapshot_equals_delivered_line_prefix(coordinator_factory, monkeypatch, ending, audio_settled):
    cancel = asyncio.Event()
    coordinator, _, database = coordinator_factory(cancel_event=cancel)
    run = coordinator._init_stream_run()
    monkeypatch.setattr(coordinator, "_init_stream_run", lambda: run)
    synthesis_release = asyncio.Event()

    async def unfinished_synthesis(**kwargs):
        await synthesis_release.wait()

    if not audio_settled:
        monkeypatch.setattr(run.tts_pipe, "synthesize_chunk", unfinished_synthesis)

    async def complete_producer_before_pump():
        await asyncio.wait_for(run.producer_task, 2)
        if audio_settled:
            await asyncio.wait_for(run.worker_task, 2)
        if ending == "error":
            # Put a fatal error immediately after the first announced line.
            queued = []
            while not run.event_queue.empty():
                queued.append(run.event_queue.get_nowait())
            for event in queued:
                run.event_queue.put_nowait(event)
                if isinstance(event, dict) and event["event"] == "line":
                    run.event_queue.put_nowait({"event": "error", "data": {"error": "synthetic"}})
                    break

    original_pump = coordinator._pump_events

    async def pump(current_run):
        await complete_producer_before_pump()
        async for event in original_pump(current_run):
            yield event

    monkeypatch.setattr(coordinator, "_pump_events", pump)
    stream = coordinator.stream()
    received = []
    try:
        while not received:
            event = await asyncio.wait_for(anext(stream), 3)
            if event["event"] == "line":
                received.append(event["data"])
        assert len(run.lines) == 3
        if ending == "cancel":
            cancel.set()
        if ending == "disconnect":
            await asyncio.wait_for(stream.aclose(), 2)
        else:
            remainder = await asyncio.wait_for(collect_stream(stream), 3)
            assert not any(e["event"] in {"line", "line_audio", "audio_chunk"} for e in remainder)
            if ending == "cancel":
                assert [{k: v for k, v in line.items() if k != "audio"} for line in remainder[-1]["data"]["lines"]] == received
        async with get_db(database) as conn:
            saved = (await crud.get_recent_messages(conn, "lines"))[-1].lines
            assert [{k: v for k, v in line.items() if k != "audio"} for line in saved] == received
            assert saved[0]["audio"]["status"] == ("ready" if audio_settled else "failed")
    finally:
        synthesis_release.set()
        await asyncio.wait_for(stream.aclose(), 2)


_BACKPRESSURE_LINES = [
    {"index": 900, "zh": '你好，"小猫"。\\路径\n下一句😀', "ja": 'こんにちは、猫です。次です。😀',
     "emotion": "shy", "act": {"face": "smile", "motion": "nod", "blush": False}},
    {"zh": "再见。", "ja": "さようなら。", "emotion": "cool", "act": {"fx": None}},
]


@pytest.mark.asyncio
async def test_disconnect_under_lines_backpressure(coordinator_factory, monkeypatch):
    async def tokens(*args, **kwargs):
        yield json.dumps(
            {"tts": {"speed": 1.05, "temp": 0.95, "emotion": "gentle"}, "lines": _BACKPRESSURE_LINES * 150},
            ensure_ascii=False,
        )

    coordinator, _, database = coordinator_factory(tokens=tokens)
    run = coordinator._init_stream_run()
    full = asyncio.Event()
    put = coordinator._put_with_cancel

    async def observe(queue, item, *args):
        if queue is run.event_queue and queue.full():
            full.set()
        return await put(queue, item, *args)

    monkeypatch.setattr(coordinator, "_init_stream_run", lambda: run)
    monkeypatch.setattr(coordinator, "_put_with_cancel", observe)
    stream = coordinator.stream()
    try:
        while (await asyncio.wait_for(anext(stream), 3))["event"] != "line":
            pass
        await asyncio.wait_for(full.wait(), 3)
        await asyncio.wait_for(stream.aclose(), 2)
        assert run.producer_task.done() and run.worker_task.done()
        async with get_db(database) as conn:
            saved = (await crud.get_recent_messages(conn, "lines"))[-1]
        assert [line["index"] for line in saved.lines] == [0]
        assert saved.lines[0]["audio"]["status"] in {"ready", "failed"}
    finally:
        await stream.aclose()


@pytest.mark.asyncio
async def test_single_line_with_unescaped_quotes_streams_and_persists(coordinator_factory, mock_llm_server):
    raw = (
        '{"tts": {"emotion": "happy"}, "lines": ['
        '{"zh": "他说"早上好"就走了。", "ja": "「おはよう」と言って行った。", '
        '"emotion": "happy"}]}'
    )

    async def tokens(*args, **kwargs):
        for event in mock_llm_server.generate_streaming_chunks(raw):
            if event.startswith("data: [DONE]"):
                break
            payload = json.loads(event.removeprefix("data: "))
            yield payload["choices"][0]["delta"].get("content", "")
            await asyncio.sleep(0)

    coordinator, _, database = coordinator_factory(tokens=tokens)
    events = [event async for event in coordinator]
    lines, audio = assert_lifecycle(events)

    assert len(lines) == 1
    assert lines[0] == {
        "index": 0,
        "zh": '他说"早上好"就走了。',
        "ja": "「おはよう」と言って行った。",
        "emotion": "happy",
        "act": {},
    }
    assert audio[0]["status"] == "ready"
    streamed_zh = "".join(e["data"]["delta_chinese"] for e in events if e["event"] == "text")
    assert streamed_zh == '他说"早上好"就走了。'
    assert events[-1]["data"]["chinese"] == '他说"早上好"就走了。'
    assert events[-1]["data"]["japanese"] == "「おはよう」と言って行った。"

    async with get_db(database) as conn:
        history = await crud.get_recent_messages(conn, "lines")
        assert [m.role for m in history] == ["user", "assistant"]
        assert history[-1].content_chinese == '他说"早上好"就走了。'
        assert history[-1].content_japanese == "「おはよう」と言って行った。"
        assert history[-1].lines == events[-1]["data"]["lines"]



@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_reply", "expected_lines", "expected_zh", "expected_ja", "expected_voiced"),
    [
        (
            json.dumps(
                [
                    {
                        "zh": "早上好。",
                        "ja": "おはよう。",
                        "emotion": "happy",
                        "act": {"face": "smile", "pose": "a", "motion": "nod"},
                    },
                    {
                        "zh": "今天一起出门吧。",
                        "ja": "今日は一緒に出かけよう。",
                        "emotion": "gentle",
                        "act": {"face": "gentle", "pose": "b"},
                    },
                ],
                ensure_ascii=False,
            ),
            [
                {"index": 0, "zh": "早上好。", "ja": "おはよう。", "emotion": "happy", "act": {"motion": "nod"}},
                {"index": 1, "zh": "今天一起出门吧。", "ja": "今日は一緒に出かけよう。", "emotion": "gentle", "act": {}},
            ],
            "早上好。今天一起出门吧。",
            "おはよう。今日は一緒に出かけよう。",
            ["おはよう。", "今日は一緒に出かけよう。"],
        ),
        (
            json.dumps(
                {
                    "zh": "早上好。",
                    "ja": "おはよう。",
                    "emotion": "happy",
                    "act": {"face": "smile", "pose": "a"},
                },
                ensure_ascii=False,
            ),
            [
                {"index": 0, "zh": "早上好。", "ja": "おはよう。", "emotion": "happy", "act": {}},
            ],
            "早上好。",
            "おはよう。",
            ["おはよう。"],
        ),
    ],
    ids=["top_level_array", "flat_object"],
)
async def test_unwrapped_array_and_flat_object_stream_and_persist_as_lines(
    coordinator_factory,
    mock_llm_server,
    raw_reply,
    expected_lines,
    expected_zh,
    expected_ja,
    expected_voiced,
):
    async def tokens(*args, **options):
        for event in mock_llm_server.generate_streaming_chunks(raw_reply):
            if event.startswith("data: [DONE]"):
                break
            payload = json.loads(event.removeprefix("data: "))
            yield payload["choices"][0]["delta"].get("content", "")
            await asyncio.sleep(0)

    coordinator, tts, database = coordinator_factory(tokens=tokens)
    events = [event async for event in coordinator]

    assert not any(event["event"] == "error" for event in events)
    lines, audio = assert_lifecycle(events)
    assert lines == expected_lines
    assert [item["status"] for item in audio] == ["ready"] * len(expected_lines)

    streamed_zh = "".join(event["data"]["delta_chinese"] for event in events if event["event"] == "text")
    assert streamed_zh == expected_zh
    for marker in ("{", "}", "[", "]", '"zh"', '"ja"'):
        assert marker not in streamed_zh

    done = events[-1]["data"]
    assert done["reply_format"] == "lines"
    assert done["truncated"] is False
    assert done["chinese"] == expected_zh
    assert done["japanese"] == expected_ja

    voiced = [call.args[0] for call in tts.synthesize_to_file.await_args_list]
    assert voiced == expected_voiced

    async with get_db(database) as conn:
        history = await crud.get_recent_messages(conn, "lines")
    assert len(history) == 2
    saved = history[-1]
    assert saved.role == "assistant"
    assert saved.content_chinese == expected_zh
    assert saved.content_japanese == expected_ja
    assert saved.lines == done["lines"]



@pytest.mark.asyncio
async def test_each_line_is_voiced_with_its_own_emotion_prosody(coordinator_factory):
    from galgame2voice.utils.prosody import calculate_adaptive_prosody

    coordinator, tts, _ = coordinator_factory(lines=[
        {"zh": "我好开心！", "ja": "すごく嬉しい！", "emotion": "happy", "act": {}},
        {"zh": "好难过……", "ja": "悲しいよ……", "emotion": "sad", "act": {}},
    ])
    events = [event async for event in coordinator]
    assert events[-1]["event"] == "done"
    options = {call.args[0]: call.kwargs["options"] for call in tts.synthesize_to_file.await_args_list}
    for sentence, emotion in (("すごく嬉しい！", "happy"), ("悲しいよ……", "sad")):
        expected = calculate_adaptive_prosody(text=sentence, emotion=emotion, base_params={})
        assert options[sentence]["emotion"] == emotion
        for key in ("speed", "top_k", "fragment_interval"):
            assert options[sentence][key] == pytest.approx(expected[key]), (sentence, key)


_DRAFT = '{"lines":[{"zh":"草稿句","ja":"下書きです","emotion":"neutral"}]}'
_OFFICIAL = '{"lines":[{"zh":"你好呀","ja":"こんにちは","emotion":"happy"}]}'
_OFFICIAL_TWO = (
    '{"lines":[{"zh":"你好呀","ja":"こんにちは","emotion":"happy"},'
    '{"zh":"再见啦","ja":"またね","emotion":"happy"}]}'
)


@pytest.mark.asyncio
async def test_unmatched_close_with_nothing_after_keeps_shown_line(coordinator_factory):
    async def tokens(*_args, **_kwargs):
        for chunk in (_OFFICIAL, "</think>"):
            yield chunk

    coordinator, tts, database = coordinator_factory(tokens=tokens)
    events = [event async for event in coordinator]
    done = events[-1]["data"]
    assert [event["data"]["zh"] for event in events if event["event"] == "line"] == ["你好呀"]
    assert [call.args[0] for call in tts.synthesize_to_file.await_args_list] == ["こんにちは"]
    assert events[-1]["event"] == "done" and done["chinese"] == "你好呀" and done["reply_format"] == "lines"
    assert done["emotion"] == "happy" and [c.get("line") for c in done["chunks"]] == [0]
    async with get_db(database) as conn:
        history = await crud.get_recent_messages(conn, "lines")
    assert [(line["zh"], line["ja"]) for line in history[-1].lines] == [("你好呀", "こんにちは")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("chunks", "zh", "ja", "sentences", "persisted_lines"), [
    ((_DRAFT, '</think>{"lines":[', _OFFICIAL_TWO[len('{"lines":['):]), "你好呀再见啦", "こんにちはまたね", ["こんにちは", "またね"], True),
    ((_DRAFT, "</think>", "中文：你好呀。\n日文：こんにちは。"), "你好呀。", "こんにちは。", ["こんにちは。"], False),
])
async def test_token_stream_after_orphan_close_keeps_official_reply(
    coordinator_factory, chunks, zh, ja, sentences, persisted_lines,
):
    concat_inputs: list[list[str]] = []
    draft_started, release_draft = asyncio.Event(), asyncio.Event()

    async def tokens(*_args, **_kwargs):
        for i, chunk in enumerate(chunks):
            yield chunk
            await asyncio.sleep(0)
            if i == 0:
                await asyncio.wait_for(draft_started.wait(), 2)
        release_draft.set()

    coordinator, tts, database = coordinator_factory(
        tokens=tokens, concat_wav_fn=lambda paths, *_: concat_inputs.append([str(p) for p in paths]) or True,
    )
    real_synth = tts.synthesize_to_file.side_effect

    async def gated_synth(sentence, **kwargs):
        if "下書き" in sentence:
            draft_started.set()
            await asyncio.wait_for(release_draft.wait(), 2)
        return await real_synth(sentence, **kwargs)

    tts.synthesize_to_file.side_effect = gated_synth
    events = [event async for event in coordinator]
    done = events[-1]["data"]
    assert events[-1]["event"] == "done" and done["chinese"] == zh and done["japanese"] == ja
    assert [chunk["sentence"] for chunk in done["chunks"]] == sentences
    assert [len(p) for p in concat_inputs] == ([2] if len(sentences) == 2 else [])
    assert (done["reply_format"] == "lines") is persisted_lines
    async with get_db(database) as conn:
        history = await crud.get_recent_messages(conn, "lines")
    assert history[-1].content_chinese == zh and history[-1].content_japanese == ja
    assert ([line["ja"] for line in history[-1].lines] if persisted_lines else history[-1].lines) == (
        sentences if persisted_lines else None
    )


@pytest.mark.asyncio
async def test_cancel_after_orphan_close_retains_shown_line_text(coordinator_factory):
    cancel, line_sent, hold = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def tokens(*_args, **_kwargs):
        yield _OFFICIAL
        await asyncio.wait_for(line_sent.wait(), 2)
        yield "</think>"
        await asyncio.sleep(0)
        cancel.set()
        await hold.wait()

    coordinator, _, database = coordinator_factory(tokens=tokens, cancel_event=cancel)
    stream = coordinator.stream()
    events = []
    try:
        async for event in stream:
            events.append(event)
            if event["event"] == "line":
                line_sent.set()
    finally:
        hold.set()
        await stream.aclose()

    done = events[-1]["data"]
    assert events[-1]["event"] == "done" and done["truncated"] is True and done["reply_format"] == "lines"
    assert done["chinese"] == "你好呀" and done["japanese"] == "こんにちは"
    async with get_db(database) as conn:
        history = await crud.get_recent_messages(conn, "lines")
    assert history[-1].content_chinese == "你好呀" and history[-1].content_japanese == "こんにちは"


@pytest.mark.asyncio
async def test_lines_before_a_length_cut_keep_their_voice(coordinator_factory):
    from galgame2voice.adapters.base import validate_stream_completion

    lines = [{"zh": f"第{i}句。", "ja": f"{i}番目の台詞です。", "emotion": "gentle"} for i in range(6)]
    raw = json.dumps({"lines": lines}, ensure_ascii=False)
    raw = raw[: raw.rindex('{"zh"') + 12]  # max_tokens cuts inside the last line

    async def tokens(*args, **kwargs):
        for i in range(0, len(raw), 8):
            yield raw[i:i + 8]
            await asyncio.sleep(0)
        validate_stream_completion(yielded_any=True, saw_terminal=True, finish_reason="length")

    coordinator, tts, database = coordinator_factory(tokens=tokens)
    synthesize = tts.synthesize_to_file.side_effect

    async def slower_than_the_text(sentence, **kwargs):
        await asyncio.sleep(0.05)
        return await synthesize(sentence, **kwargs)

    tts.synthesize_to_file.side_effect = slower_than_the_text
    events = [event async for event in coordinator]
    kinds = [event["event"] for event in events]
    shown = [event["data"]["index"] for event in events if event["event"] == "line"]
    assert shown == [0, 1, 2, 3, 4]
    assert [event["data"]["line"] for event in events if event["event"] == "audio_chunk"] == shown
    assert [event["data"]["status"] for event in events if event["event"] == "line_audio"] == ["ready"] * 5
    # The error comes once the shown lines' voice is settled, then the kept reply.
    error_at = kinds.index("error")
    assert events[error_at]["data"]["error_code"] == "stream_truncated_on_length"
    assert error_at > max(i for i, kind in enumerate(kinds) if kind == "line_audio")
    assert kinds[error_at + 1:] == ["done"] and events[-1]["data"]["truncated"] is True
    async with get_db(database) as conn:
        saved = (await crud.get_recent_messages(conn, "lines"))[-1].lines
    assert [line["audio"]["status"] for line in saved] == ["ready"] * 5


@pytest.mark.asyncio
async def test_a_line_that_opens_with_the_characters_own_name_is_shown_and_voiced_without_it(coordinator_factory):
    coordinator, tts, database = coordinator_factory(
        lines=[
            {"zh": "芳乃：早上好呀。", "ja": "芳乃：おはよう。", "emotion": "happy", "act": {}},
            {"zh": "【芳乃】今天去哪？", "ja": "【よしの】今日はどこ行く？", "emotion": "gentle", "act": {}},
            {"zh": "将臣：你好。", "ja": "将臣：こんにちは。", "emotion": "gentle", "act": {}},
        ],
        character_name="芳乃",
    )
    events = [event async for event in coordinator]
    lines, _ = assert_lifecycle(events)
    assert [(line["zh"], line["ja"]) for line in lines] == [
        ("早上好呀。", "おはよう。"),
        ("今天去哪？", "今日はどこ行く？"),
        ("将臣：你好。", "将臣：こんにちは。"),
    ]
    voiced = [call.args[0] for call in tts.synthesize_to_file.await_args_list]
    assert not any("芳乃" in text or "よしの" in text for text in voiced)
    text_deltas = "".join(event["data"]["delta_chinese"] for event in events if event["event"] == "text")
    done = events[-1]["data"]
    assert text_deltas == "早上好呀。今天去哪？将臣：你好。"
    assert done["chinese"] == "早上好呀。今天去哪？将臣：你好。"
    assert done["japanese"] == "おはよう。今日はどこ行く？将臣：こんにちは。"
    async with get_db(database) as conn:
        history = await crud.get_recent_messages(conn, "lines")
        assert [line["zh"] for line in history[-1].lines] == ["早上好呀。", "今天去哪？", "将臣：你好。"]
        assert history[-1].content_chinese == "早上好呀。今天去哪？将臣：你好。"
        assert history[-1].content_japanese == "おはよう。今日はどこ行く？将臣：こんにちは。"


@pytest.mark.asyncio
@pytest.mark.parametrize(("raw", "expected_zh", "expected_ja", "expected_voiced"), [
    (
        json.dumps({"chinese": "芳乃：早上好呀。", "japanese": "よしの：おはよう。今日はいい天気だね。"}, ensure_ascii=False),
        "早上好呀。",
        "おはよう。今日はいい天気だね。",
        ["おはよう。", "今日はいい天気だね。"],
    ),
    (
        "芳乃：早上好呀。",
        "早上好呀。",
        "早上好呀。",
        ["早上好呀。"],
    ),
])
async def test_fallback_reply_also_strips_characters_own_name_from_voice_and_saved_text(
    coordinator_factory, raw, expected_zh, expected_ja, expected_voiced,
):
    async def tokens(*_args, **_kwargs):
        for i in range(0, len(raw), 8):
            yield raw[i:i + 8]
            await asyncio.sleep(0)

    coordinator, tts, database = coordinator_factory(tokens=tokens, character_name="芳乃")
    events = [event async for event in coordinator]
    assert events[-1]["event"] == "done"
    done = events[-1]["data"]
    lines = [event["data"] for event in events if event["event"] == "line"]
    assert [(line["zh"], line["ja"]) for line in lines] == [(expected_zh, expected_ja)]
    assert [call.args[0] for call in tts.synthesize_to_file.await_args_list] == expected_voiced
    assert done["chinese"] == expected_zh and done["japanese"] == expected_ja
    async with get_db(database) as conn:
        history = await crud.get_recent_messages(conn, "lines")
        assert history[-1].content_chinese == expected_zh
        assert history[-1].content_japanese == expected_ja
