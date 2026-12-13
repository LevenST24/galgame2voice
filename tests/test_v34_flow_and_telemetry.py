"""v3.4 regression tests: interruptible tail voice and T07 granular first-audio telemetry."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.database import crud
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.routers.chat import ChatRequest, chat_stream_endpoint, set_chat_service
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.metrics_collector import MetricsCollector
from galgame2voice.services.tts_cache_manager import TtsCacheManager
from galgame2voice.services.tts_scheduler import TtsPriority, get_tts_scheduler
from galgame2voice.services.tts_service import TtsService
from galgame2voice.utils.profiler import ChatTurnProfiler


class _LineReplayAdapter:
    """Streams deterministic structured-lines replies and records the history seen per turn."""

    def __init__(self, replies: dict[str, list[dict]], *, hold_on: str | None = None) -> None:
        self.api_key = "synthetic-test-key-secret"
        self.replies = replies
        self.hold_on = hold_on
        self.entered: dict[str, asyncio.Event] = {k: asyncio.Event() for k in replies}
        self.release_hold = asyncio.Event()
        self.seen_histories: dict[str, list[tuple[str, str]]] = {}

    async def stream_chat(self, messages, model=None, **kwargs):
        history = [(m.role, m.content) for m in messages if m.role != "system"]
        prompt = [content for role, content in history if role == "user"][-1]
        self.seen_histories[prompt] = history
        if prompt in self.entered:
            self.entered[prompt].set()
        if prompt == self.hold_on:
            await self.release_hold.wait()
        payload = json.dumps({"lines": self.replies[prompt]}, ensure_ascii=False)
        yield payload


class _HangSecondLineTts:
    """Completes line 0 quickly and blocks line 1 until cancelled or released."""

    def __init__(self, directory: Path) -> None:
        self.audio_dir = directory
        self.calls: list[str] = []
        self.second_started = asyncio.Event()
        self.second_cancelled = asyncio.Event()
        self.release_second = asyncio.Event()

    async def synthesize_to_file(self, text: str, options=None, filename_prefix="chunk"):
        self.calls.append(text)
        if text == "二つ目。":
            self.second_started.set()
            try:
                await self.release_second.wait()
            except asyncio.CancelledError:
                self.second_cancelled.set()
                raise
        path = self.audio_dir / f"{filename_prefix}_{len(self.calls)}.wav"
        path.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
        return f"/audio/{path.name}", path, 32


def _make_service(db_path: Path, adapter, tts) -> tuple[ChatService, AsyncMock]:
    service = ChatService(tts_service=tts, db_path=db_path)
    service._get_active_llm_adapter = AsyncMock(return_value=(adapter, "synthetic-model", "deepseek"))
    service._extract_memory_safe = AsyncMock(return_value=None)
    affection_mock = AsyncMock(return_value={"score": 10, "level": 1, "points_earned": 2, "emotion": "gentle"})
    service.affection_service = SimpleNamespace(
        handle_turn_affection=affection_mock,
        get_affection=AsyncMock(return_value=10),
    )
    return service, affection_mock


async def test_interrupt_voice_tail_cancels_slow_tts_persists_once_settles_affection_once_and_hands_over_lock(
    tmp_path: Path,
):
    db_path = tmp_path / "tail_interrupt.db"
    await init_db(db_path)
    adapter = _LineReplayAdapter({
        "第一轮": [
            {"zh": "第一句。", "ja": "一つ目。", "emotion": "happy", "act": {}},
            {"zh": "第二句。", "ja": "二つ目。", "emotion": "gentle", "act": {}},
        ],
        "第二轮": [
            {"zh": "收到第二轮。", "ja": "二回目です。", "emotion": "gentle", "act": {}},
        ],
    })
    tts = _HangSecondLineTts(tmp_path)
    service, affection_mock = _make_service(db_path, adapter, tts)

    voice_tail_seen = asyncio.Event()
    turn1_events: list[dict] = []

    async def run_turn1() -> None:
        async for evt in service.stream_chat("第一轮", session_id="tail-sess"):
            turn1_events.append(evt)
            if evt.get("event") == "progress" and evt.get("data", {}).get("stage") == "voice":
                voice_tail_seen.set()

    task1 = asyncio.create_task(run_turn1())
    try:
        await asyncio.wait_for(voice_tail_seen.wait(), timeout=5.0)
        await asyncio.wait_for(tts.second_started.wait(), timeout=5.0)

        turn2_events = await asyncio.wait_for(
            _collect(service.stream_chat("第二轮", session_id="tail-sess", interrupt_voice_tail=True)),
            timeout=5.0,
        )
        await asyncio.wait_for(task1, timeout=5.0)
    finally:
        tts.release_second.set()
        if not task1.done():
            task1.cancel()
        await asyncio.gather(task1, return_exceptions=True)
        await service.aclose()

    assert tts.second_cancelled.is_set(), "tail TTS job must be cancelled immediately"
    # Turn 1 early done must report truncated=False because its text was complete.
    turn1_done = [e["data"] for e in turn1_events if e.get("event") == "done"]
    assert len(turn1_done) == 1
    assert turn1_done[0]["truncated"] is False

    # Turn 2 completed cleanly and saw Turn 1's full reply in its LLM context!
    turn2_done = [e["data"] for e in turn2_events if e.get("event") == "done"]
    assert len(turn2_done) == 1
    assert turn2_done[0]["chinese"] == "收到第二轮。"
    history2 = adapter.seen_histories["第二轮"]
    assert [role for role, _ in history2] == ["user", "assistant", "user"]
    assert history2[0][1] == "第一轮"
    assert "第一句。" in history2[1][1] and "第二句。" in history2[1][1]
    assert history2[2][1] == "第二轮"

    # SQLite holds both turns in order; Turn 1 preserves line 0's ready audio and marks unfinished line 1 failed.
    async with get_db(db_path) as conn:
        msgs = await crud.get_recent_messages(conn, "tail-sess", limit=10)
    assert [(m.role, m.content_chinese) for m in msgs] == [
        ("user", "第一轮"),
        ("assistant", "第一句。第二句。"),
        ("user", "第二轮"),
        ("assistant", "收到第二轮。"),
    ]
    assert msgs[1].lines is not None
    assert [line["audio"]["status"] for line in msgs[1].lines] == ["ready", "failed"]
    assert len(msgs[1].lines[0]["audio"]["chunks"]) == 1

    # Affection settled strictly ONCE for Turn 1 and strictly ONCE for Turn 2.
    assert affection_mock.await_count == 2
    settled_pairs = [
        (call.kwargs["user_text"], call.kwargs["assistant_text"])
        for call in affection_mock.await_args_list
    ]
    assert settled_pairs == [
        ("第一轮", "第一句。第二句。"),
        ("第二轮", "收到第二轮。"),
    ]


async def test_interrupt_voice_tail_never_cancels_active_llm_text_generation(tmp_path: Path):
    db_path = tmp_path / "active_llm_guard.db"
    await init_db(db_path)
    adapter = _LineReplayAdapter(
        {
            "正在生成": [{"zh": "完整正文。", "ja": "", "emotion": "gentle", "act": {}}],
            "插队消息": [{"zh": "下一轮回复。", "ja": "", "emotion": "gentle", "act": {}}],
        },
        hold_on="正在生成",
    )
    tts = _HangSecondLineTts(tmp_path)
    service, affection_mock = _make_service(db_path, adapter, tts)

    task1 = asyncio.create_task(_collect(service.stream_chat("正在生成", session_id="llm-guard")))
    task2 = None
    try:
        await asyncio.wait_for(adapter.entered["正在生成"].wait(), timeout=5.0)
        task2 = asyncio.create_task(
            _collect(service.stream_chat("插队消息", session_id="llm-guard", interrupt_voice_tail=True))
        )
        # While Turn 1 is still generating LLM text, Turn 2 MUST wait and NEVER cancel Turn 1.
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(adapter.entered["插队消息"].wait(), timeout=0.25)
        assert not task1.done()

        adapter.release_hold.set()
        events1, events2 = await asyncio.wait_for(asyncio.gather(task1, task2), timeout=5.0)
    finally:
        adapter.release_hold.set()
        for task in (task1, task2):
            if task and not task.done():
                task.cancel()
        await asyncio.gather(*(t for t in (task1, task2) if t), return_exceptions=True)
        await service.aclose()

    assert next(e["data"] for e in events1 if e["event"] == "done")["chinese"] == "完整正文。"
    assert next(e["data"] for e in events2 if e["event"] == "done")["chinese"] == "下一轮回复。"
    assert affection_mock.await_count == 2


async def test_http_chat_stream_interrupt_voice_tail_avoids_409_and_preserves_history(tmp_path: Path):
    db_path = tmp_path / "http_tail.db"
    await init_db(db_path)
    adapter = _LineReplayAdapter({
        "第一句问候": [
            {"zh": "早安。", "ja": "おはよう。", "emotion": "happy", "act": {}},
            {"zh": "今天天气真好。", "ja": "二つ目。", "emotion": "gentle", "act": {}},
        ],
        "跳过尾句继续": [
            {"zh": "好的，我们继续。", "ja": "続けましょう。", "emotion": "gentle", "act": {}},
        ],
    })
    tts = _HangSecondLineTts(tmp_path)
    service, affection_mock = _make_service(db_path, adapter, tts)
    set_chat_service(service)
    app = create_app()
    transport = ASGITransport(app=app)
    voice_frame_seen = asyncio.Event()
    resp1 = None

    async def read_turn1() -> None:
        nonlocal resp1
        resp1 = await chat_stream_endpoint(
            ChatRequest(prompt="第一句问候", session_id="http-tail-sess", reply_format="lines"),
            None,
        )
        async for frame in resp1.body_iterator:
            if '"stage": "voice"' in frame or '"stage":"voice"' in frame:
                voice_frame_seen.set()

    task1 = asyncio.create_task(read_turn1())
    try:
        await asyncio.wait_for(voice_frame_seen.wait(), timeout=5.0)
        await asyncio.wait_for(tts.second_started.wait(), timeout=5.0)

        async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080", timeout=15) as client:
            resp2 = await asyncio.wait_for(
                client.post("/api/chat/stream", json={
                    "prompt": "跳过尾句继续",
                    "session_id": "http-tail-sess",
                    "reply_format": "lines",
                    "interrupt_voice_tail": True,
                }),
                timeout=5.0,
            )
        await asyncio.wait_for(task1, timeout=5.0)
        assert resp2.status_code == 200, resp2.text
        assert "好的，我们继续。" in resp2.text
    finally:
        tts.release_second.set()
        if not task1.done():
            task1.cancel()
        await asyncio.gather(task1, return_exceptions=True)
        if resp1 is not None:
            await resp1.body_iterator.aclose()
        set_chat_service(None)
        await service.aclose()

    assert tts.second_cancelled.is_set()
    assert affection_mock.await_count == 2
    async with get_db(db_path) as conn:
        msgs = await crud.get_recent_messages(conn, "http-tail-sess", limit=10)
    assert [(m.role, m.content_chinese) for m in msgs] == [
        ("user", "第一句问候"),
        ("assistant", "早安。今天天气真好。"),
        ("user", "跳过尾句继续"),
        ("assistant", "好的，我们继续。"),
    ]


async def test_t07_granular_telemetry_strictly_null_for_unvoiced_and_failed_turns(tmp_path: Path):
    db_path = tmp_path / "telemetry_null.db"
    await init_db(db_path)

    # 1. Pure profiler without audio
    profiler = ChatTurnProfiler(turn_id="no-audio", enabled=False)
    profiler.record_llm_first_token()
    profiler.record_first_sentence()
    data = profiler.to_dict()
    assert data["first_tts_queue_wait_ms"] is None
    assert data["first_tts_synth_ms"] is None
    assert data["first_tts_cached"] is None

    # 2. Silent-only turn through ChatService
    adapter = _LineReplayAdapter({
        "沉默": [{"zh": "（点头）", "ja": "", "emotion": "gentle", "act": {}}],
        "全失败": [{"zh": "你好。", "ja": "こんにちは。", "emotion": "gentle", "act": {}}],
    })
    failing_tts = SimpleNamespace(
        audio_dir=tmp_path,
        synthesize_to_file=AsyncMock(side_effect=RuntimeError("engine offline")),
    )
    collector = MetricsCollector(db_path=db_path)
    service = ChatService(tts_service=failing_tts, db_path=db_path, metrics_collector=collector)
    service._get_active_llm_adapter = AsyncMock(return_value=(adapter, "test-model", "deepseek"))
    service._extract_memory_safe = AsyncMock(return_value=None)
    service.affection_service = SimpleNamespace(
        handle_turn_affection=AsyncMock(return_value={"score": 1, "level": 1, "points_earned": 0, "emotion": "gentle"}),
        get_affection=AsyncMock(return_value=1),
    )
    try:
        for prompt in ("沉默", "全失败"):
            events = await _collect(service.stream_chat(prompt, session_id=f"sess_{prompt}"))
            done = next(e["data"] for e in events if e["event"] == "done")
            for container in (done["telemetry"], done["metrics"]):
                assert container["first_tts_queue_wait_ms"] is None
                assert container["first_tts_synth_ms"] is None
                assert container["first_tts_cached"] is None
    finally:
        await service.aclose()


async def test_t07_granular_telemetry_distinguishes_cache_miss_vs_hit_and_scheduler_queue_wait(
    tmp_path: Path, mock_gpt_sovits,
):
    db_path = tmp_path / "telemetry_cache.db"
    await init_db(db_path)
    cache_mgr = TtsCacheManager(cache_dir=tmp_path / "audio" / "cache", db_path=str(db_path))
    tts_client = GptSovitsClient(server=mock_gpt_sovits)
    tts_service = TtsService(
        client=tts_client,
        audio_dir=tmp_path / "audio",
        cache_manager=cache_mgr,
        db_path=str(db_path),
    )
    ref_wav = tmp_path / "ref.wav"
    ref_wav.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
    base_tts_opts = {
        "ref_audio_path": str(ref_wav),
        "prompt_text": "こんにちは。",
        "prompt_lang": "ja",
        "text_lang": "ja",
        "ai_adaptive_voice": False,
    }

    adapter = _LineReplayAdapter({
        "冷启动": [
            {"zh": "（轻轻点头）", "ja": "", "emotion": "gentle", "act": {}},
            {"zh": "早安。", "ja": "おはようございます。", "emotion": "happy", "act": {}},
        ],
        "热缓存": [
            {"zh": "早安。", "ja": "おはようございます。", "emotion": "happy", "act": {}},
        ],
    })
    collector = MetricsCollector(db_path=db_path)
    service = ChatService(tts_service=tts_service, db_path=db_path, metrics_collector=collector)
    service._get_active_llm_adapter = AsyncMock(return_value=(adapter, "test-model", "deepseek"))
    service._extract_memory_safe = AsyncMock(return_value=None)
    service.affection_service = SimpleNamespace(
        handle_turn_affection=AsyncMock(return_value={"score": 5, "level": 1, "points_earned": 1, "emotion": "happy"}),
        get_affection=AsyncMock(return_value=5),
    )

    scheduler = get_tts_scheduler()
    blocker_started = asyncio.Event()
    release_blocker = asyncio.Event()
    turn_tts_enqueued = asyncio.Event()
    orig_enqueue = scheduler._enqueue_task

    async def _spy_enqueue(task):
        await orig_enqueue(task)
        if task.generation_id != "other_turn":
            turn_tts_enqueued.set()

    async def _occupy_scheduler() -> str:
        blocker_started.set()
        await release_blocker.wait()
        return "held"

    blocker = asyncio.create_task(
        scheduler.schedule(_occupy_scheduler, priority=TtsPriority.HIGH, generation_id="other_turn")
    )
    try:
        await asyncio.wait_for(blocker_started.wait(), timeout=2.0)
        scheduler._enqueue_task = _spy_enqueue  # type: ignore[method-assign]

        async def _release_after_queued() -> None:
            # Wait for Turn 1's TTS job to actually enqueue behind our blocker in TtsScheduler.
            await asyncio.wait_for(turn_tts_enqueued.wait(), timeout=5.0)
            await asyncio.sleep(0.06)
            release_blocker.set()

        releaser = asyncio.create_task(_release_after_queued())
        # Turn 1: cache MISS (even though cached file URL is under /audio/cache/) + scheduler queue wait
        events_cold = await _collect(
            service.stream_chat("冷启动", session_id="t07-sess", tts_options=base_tts_opts, ai_adaptive_voice=False)
        )
        await releaser
        await blocker

        done_cold = next(e["data"] for e in events_cold if e["event"] == "done")
        tel_cold = done_cold["telemetry"]
        assert done_cold["chunks"][0]["audio_url"].startswith("/audio/cache/"), "new synth is stored in cache dir"
        assert tel_cold["first_tts_cached"] is False, "must use _cache_outcome flag, never URL substring"
        assert tel_cold["first_tts_queue_wait_ms"] is not None and tel_cold["first_tts_queue_wait_ms"] >= 25.0
        assert tel_cold["first_tts_synth_ms"] is not None and tel_cold["first_tts_synth_ms"] >= 0.0
        assert done_cold["metrics"]["first_tts_cached"] is False
        assert done_cold["metrics"]["first_tts_queue_wait_ms"] == tel_cold["first_tts_queue_wait_ms"]
        assert done_cold["metrics"]["first_tts_synth_ms"] == tel_cold["first_tts_synth_ms"]

        # Turn 2: identical Japanese sentence -> cache HIT
        events_warm = await _collect(
            service.stream_chat("热缓存", session_id="t07-sess", tts_options=base_tts_opts, ai_adaptive_voice=False)
        )
        done_warm = next(e["data"] for e in events_warm if e["event"] == "done")
        tel_warm = done_warm["telemetry"]
        assert tel_warm["first_tts_cached"] is True
        assert tel_warm["first_tts_queue_wait_ms"] is not None and tel_warm["first_tts_queue_wait_ms"] >= 0.0
        assert tel_warm["first_tts_synth_ms"] is not None and tel_warm["first_tts_synth_ms"] >= 0.0
        assert done_warm["metrics"]["first_tts_cached"] is True

        # MetricsCollector ring buffer never logs prompts, replies, or API keys
        recent = collector.get_recent_latency_metrics()
        assert len(recent) == 2
        serialized = json.dumps(recent, ensure_ascii=False)
        for forbidden in ("冷启动", "热缓存", "早安", "おはよう", "synthetic-test-key-secret"):
            assert forbidden not in serialized
    finally:
        scheduler._enqueue_task = orig_enqueue  # type: ignore[method-assign]
        release_blocker.set()
        if not blocker.done():
            blocker.cancel()
        await asyncio.gather(blocker, return_exceptions=True)
        await service.aclose()


async def test_t07_first_chunk_fails_second_succeeds_and_metrics_buffer_bounds(tmp_path: Path):
    db_path = tmp_path / "telemetry_second_chunk.db"
    await init_db(db_path)
    adapter = _LineReplayAdapter({
        "两句": [
            {"zh": "第一句失败。", "ja": "一つ目失敗。", "emotion": "gentle", "act": {}},
            {"zh": "第二句成功。", "ja": "二つ目成功。", "emotion": "happy", "act": {}},
        ],
    })

    class _FailFirstHitSecondTts:
        def __init__(self, directory: Path) -> None:
            self.audio_dir = directory

        async def synthesize_to_file(self, text: str, options=None, filename_prefix="chunk"):
            if text == "一つ目失敗。":
                raise RuntimeError("transient glitch")
            if isinstance(options, dict) and isinstance(options.get("_cache_outcome"), dict):
                options["_cache_outcome"]["cached"] = True
            await asyncio.sleep(0.06)
            path = self.audio_dir / f"{filename_prefix}.wav"
            path.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
            return f"/audio/{path.name}", path, 32

    collector = MetricsCollector(db_path=db_path)
    service = ChatService(tts_service=_FailFirstHitSecondTts(tmp_path), db_path=db_path, metrics_collector=collector)
    service._get_active_llm_adapter = AsyncMock(return_value=(adapter, "test-model", "deepseek"))
    service._extract_memory_safe = AsyncMock(return_value=None)
    service.affection_service = SimpleNamespace(
        handle_turn_affection=AsyncMock(return_value={"score": 3, "level": 1, "points_earned": 1, "emotion": "happy"}),
        get_affection=AsyncMock(return_value=3),
    )
    try:
        events = await _collect(service.stream_chat("两句", session_id="second-voiced"))
        done = next(e["data"] for e in events if e["event"] == "done")
        tel = done["telemetry"]
        assert tel["first_tts_cached"] is True
        assert tel["first_tts_queue_wait_ms"] is not None and tel["first_tts_queue_wait_ms"] >= 0.0
        assert tel["first_tts_synth_ms"] is not None and tel["first_tts_synth_ms"] >= 20.0
        assert done["metrics"]["first_tts_cached"] is True
    finally:
        await service.aclose()

    # Ring buffer stays bounded at 50 and sanitizes invalid values safely.
    for i in range(60):
        rec = await collector.record_metric(
            session_id="cap",
            first_tts_queue_wait_ms=-5.0 if i == 0 else float(i),
            first_tts_synth_ms=float("nan") if i == 0 else float(i + 1),
            first_tts_cached="not-a-bool" if i == 0 else (i % 2 == 0),  # type: ignore[arg-type]
        )
        if i == 0:
            assert rec["first_tts_queue_wait_ms"] == 0.0
            assert rec["first_tts_synth_ms"] is None
            assert rec["first_tts_cached"] is None
    assert len(collector.get_recent_latency_metrics()) == 50


async def _collect(agen) -> list[dict]:
    return [evt async for evt in agen]
