"""The first-token time of a per-line reply is when the model starts writing, not when line 1 is complete."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator

WRITING_SECONDS = 0.4


@pytest.mark.asyncio
async def test_first_token_is_recorded_when_the_first_line_starts(tmp_path: Path) -> None:
    db_path = tmp_path / "first_token.db"
    await init_db(db_path)
    async with get_db(db_path) as conn:
        user_msg = await crud.add_message(
            conn, MessageCreate(session_id="first_token", role="user", content_chinese="你好"),
        )

    async def tokens(*_args, **_kwargs):
        yield '{"lines": [{"zh": "早'
        await asyncio.sleep(WRITING_SECONDS)
        yield '上好。", "ja": "……", "emotion": "gentle", "act": {}}]}'

    metrics = SimpleNamespace(record_chat_turn=AsyncMock(return_value={}))
    coordinator = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=tokens, api_key="synthetic"),
        messages=[],
        model_name="test-model",
        actual_provider_id="custom",
        session_id="first_token",
        prompt="hi",
        user_msg=user_msg,
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock()),
        db_path=str(db_path),
        metrics_collector=metrics,
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "gentle"})),
        concat_wav_fn=lambda *args: True,
        reply_format="lines",
    )

    events = [event async for event in coordinator]

    telemetry = events[-1]["data"]["telemetry"]
    writing_ms = WRITING_SECONDS * 1000 * 0.8
    assert telemetry["t2_first_sentence_ms"] - telemetry["t1_ttft_ms"] >= writing_ms
    recorded = metrics.record_chat_turn.await_args.kwargs
    assert telemetry["t2_first_sentence_ms"] - recorded["ttft_ms"] >= writing_ms
