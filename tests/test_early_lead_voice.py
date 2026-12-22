"""The lead line's voice starts once its text and emotion are written, before the model finishes its act."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.chat_pipelines.line_scanner import LineScanner
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator
from galgame2voice.services.chat_pipelines.tts_pipeline import TtsStreamPipeline

HEAD = '{"lines": [{"zh": "早上好。", "ja": "おはよう。", "emotion": "happy"'
ACT = ', "act": {"face": "微笑", "pose": "a"}}'


class _Engine:
    """Stands in for the voice service; ``release`` holds every synthesis until the test lets it go."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.calls: list[tuple[str, str | None]] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.cancelled = 0

    async def synthesize_to_file(self, sentence: str, options: dict | None = None, filename_prefix: str = "chunk"):
        self.calls.append((sentence, (options or {}).get("emotion")))
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        path = self.folder / f"{filename_prefix}.wav"
        path.write_bytes(b"RIFF")
        return f"/audio/{path.name}", path, 4


async def _coordinator(tmp_path: Path, engine: _Engine, tokens, **kwargs) -> StreamCoordinator:
    db_path = tmp_path / "early.db"
    await init_db(db_path)
    async with get_db(db_path) as conn:
        user_msg = await crud.add_message(conn, MessageCreate(session_id="early", role="user", content_chinese="你好"))
    return StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=tokens, api_key="synthetic"),
        messages=[],
        model_name="test-model",
        actual_provider_id="custom",
        session_id="early",
        prompt="hi",
        user_msg=user_msg,
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=engine.synthesize_to_file),
        db_path=str(db_path),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "happy"})),
        concat_wav_fn=lambda *args: True,
        reply_format="lines",
        **kwargs,
    )


def _ready(events: list[dict]) -> list[int]:
    return [e["data"]["line"] for e in events if e.get("event") == "line_audio" and e["data"]["status"] == "ready"]


@pytest.mark.asyncio
async def test_lead_voice_starts_while_the_model_still_writes_the_act(tmp_path: Path) -> None:
    engine = _Engine(tmp_path)
    started_before_act: list[bool] = []

    async def tokens(*_args, **_kwargs):
        yield HEAD
        yield ","
        try:
            await asyncio.wait_for(engine.started.wait(), timeout=2)
        except asyncio.TimeoutError:
            pass
        started_before_act.append(engine.started.is_set())
        yield ACT[1:]
        yield ', {"zh": "走吧。", "ja": "行こう。", "emotion": "gentle", "act": {}}]}'

    events = [event async for event in await _coordinator(tmp_path, engine, tokens)]

    assert started_before_act == [True]
    assert engine.calls == [("おはよう。", "happy"), ("行こう。", "gentle")], "each line is voiced exactly once"
    assert _ready(events) == [0, 1]
    telemetry = events[-1]["data"]["telemetry"]
    assert telemetry["first_tts_cached"] is False
    assert telemetry["first_tts_queue_wait_ms"] == 0.0


@pytest.mark.asyncio
async def test_line_that_ends_up_different_is_voiced_as_finally_written(tmp_path: Path) -> None:
    engine = _Engine(tmp_path)
    engine.release.clear()

    async def tokens(*_args, **_kwargs):
        yield HEAD + ","
        await asyncio.wait_for(engine.started.wait(), timeout=2)
        yield ' "ja": "こんばんは。"}]}'
        engine.started.clear()
        await asyncio.wait_for(engine.started.wait(), timeout=2)
        engine.release.set()

    events = [event async for event in await _coordinator(tmp_path, engine, tokens)]

    assert [sentence for sentence, _ in engine.calls] == ["おはよう。", "こんばんは。"]
    assert engine.cancelled == 1
    assert _ready(events) == [0]


@pytest.mark.asyncio
async def test_stopping_the_reply_cancels_the_early_voice(tmp_path: Path) -> None:
    engine = _Engine(tmp_path)
    engine.release.clear()
    cancel_event = asyncio.Event()

    async def tokens(*_args, **_kwargs):
        yield HEAD + ","
        await asyncio.wait_for(engine.started.wait(), timeout=2)
        cancel_event.set()
        await asyncio.sleep(30)
        yield ACT[1:]

    coordinator = await _coordinator(tmp_path, engine, tokens, cancel_event=cancel_event)

    async def drain() -> None:
        async for _ in coordinator:
            pass

    await asyncio.wait_for(drain(), timeout=10)
    assert engine.cancelled == 1


@pytest.mark.asyncio
async def test_no_early_voice_when_voice_is_off(tmp_path: Path) -> None:
    engine = _Engine(tmp_path)

    async def tokens(*_args, **_kwargs):
        yield HEAD + ","
        await asyncio.sleep(0.01)
        yield ACT[1:] + "]}"

    coordinator = await _coordinator(tmp_path, engine, tokens)
    coordinator.tts_disabled = True
    async for _ in coordinator:
        pass
    assert engine.calls == []


@pytest.mark.asyncio
async def test_privacy_mode_starts_no_file_that_nobody_would_delete(monkeypatch, tmp_path: Path) -> None:
    engine = _Engine(tmp_path)
    monkeypatch.setattr(get_settings(), "privacy_mode", True)
    pipe = TtsStreamPipeline(engine, "gen")
    pipe.start_early_voice("おはよう。", 0, {})
    await asyncio.sleep(0)
    assert engine.calls == []


def _feed(text: str, name: str | None = None) -> LineScanner:
    scanner = LineScanner(speaker_name=name)
    scanner.feed(text)
    return scanner


def test_open_line_is_reported_once_and_matches_the_finished_line() -> None:
    scanner = _feed(HEAD.replace("早上好。", "芳乃：早上好。").replace("おはよう。", "芳乃：おはよう。") + ",", "芳乃")
    line = scanner.take_open_line()
    assert line is not None
    assert scanner.take_open_line() is None
    assert scanner.lines == []
    scanner.feed(ACT[1:] + "]}")
    finished = scanner.lines[0]
    assert (line.zh, line.ja, line.emotion) == (finished.zh, finished.ja, finished.emotion) == ("早上好。", "おはよう。", "happy")


@pytest.mark.parametrize(
    "text",
    [
        '{"lines": [{"zh": "早上好。", "ja": "おはよう。",',
        '{"lines": [{"zh": "早上好。", "ja": "おはよう。", "emotion": "unknown",',
        '{"lines": [{"zh": "早上好。", "ja": "彼は"そう", "emotion": "happy",',
        HEAD,
        HEAD + ACT + ",",
        '{"lines": [{"zh": "好，走", "ja": "ね, うん',
    ],
)
def test_unfinished_or_unreadable_line_is_not_reported(text: str) -> None:
    assert _feed(text).take_open_line() is None
