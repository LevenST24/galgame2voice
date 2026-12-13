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
from galgame2voice.services.chat_pipelines.tts_pipeline import TtsStreamPipeline


@pytest.mark.parametrize("text,vocal", [
    ("（ため息）……", False), ("*sighs* ...", False), ("[小声] ——", False), ("【沈黙】……", False),
    ("（微笑み）……（悲しそうに）……", False), ("（小声で）「……」", False), ("（笑）……", False), ("（汗）...", False),
    ("（怒）!?", False), ("（（ため息））……", False), ("（ため息）", False), ("……", False), ("", False),
    ("   ", False), (None, False),
    ("（微笑む）おはよう……", True), ("一花（いちか）", True), ("（微笑んで）こんにちは！", True), ("こんにちは", True),
    ("*whispers* hello", True), ("（小声で）「おはよう」", True),
    # kaomoji, URLs and laughing w are not speech
    ("(´・ω・｀)", False), ("(T_T)", False), ("(≧ω≦)", False), ("´・ω・｀", False), ("___", False),
    ("https://example.com/guide", False), ("www", False), ("ｗｗｗ", False), ("www～", False),
    ("ごめんね (´・ω・｀)", True),
    ("ＯＫ！", True), ("１２３！", True), ("〇", True), ("【心の声：顔が熱い……！】", True),
])
def test_is_vocal_sentence(text, vocal):
    assert TtsStreamPipeline.is_vocal_sentence(text) is vocal


async def _run_streaming_turn(
    tmp_path, *, db_name, session_id, prompt, token_chunks, mock_synthesize, emotion, metrics_collector=None,
    token_delay=0.0,
):
    database = tmp_path / db_name
    await init_db(database)
    async with get_db(database) as conn:
        user_msg = await crud.add_message(conn, MessageCreate(session_id=session_id, role="user", content_chinese=prompt))

    async def tokens(*args, **kwargs):
        for chunk in token_chunks:
            if token_delay:
                await asyncio.sleep(token_delay)
            yield chunk

    tts = SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=mock_synthesize)
    coord = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=tokens, api_key="synthetic_key"),
        messages=[],
        model_name="test_model",
        actual_provider_id="synthetic_provider",
        session_id=session_id,
        prompt=prompt,
        user_msg=user_msg,
        tts_service=tts,
        db_path=str(database),
        metrics_collector=metrics_collector or SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": emotion})),
        concat_wav_fn=lambda *args: True,
        cancel_event=None,
        reply_format="lines",
    )

    stream = coord.stream()
    events = []
    try:
        while True:
            try:
                ev = await asyncio.wait_for(stream.__anext__(), timeout=3.0)
                events.append(ev)
            except StopAsyncIteration:
                break
    finally:
        await asyncio.wait_for(stream.aclose(), timeout=3.0)

    return database, events


async def _assert_line_statuses(database, session_id, events, statuses):
    line_audio = [e["data"] for e in events if e.get("event") == "line_audio"]
    assert [(d["line"], d["status"]) for d in line_audio] == list(enumerate(statuses))
    done_events = [e for e in events if e.get("event") == "done"]
    assert len(done_events) == 1
    assert [line["audio"]["status"] for line in done_events[0]["data"]["lines"]] == statuses
    async with get_db(database) as conn:
        assistant_msgs = [m for m in await crud.get_recent_messages(conn, session_id) if m.role == "assistant"]
    assert len(assistant_msgs) == 1
    assert [line["audio"]["status"] for line in assistant_msgs[0].lines] == statuses
    return line_audio


@pytest.mark.asyncio
async def test_streaming_pipeline_skips_stage_direction_with_punctuation(tmp_path: Path):
    mock_synthesize = AsyncMock(side_effect=ValueError("Text is empty after cleaning stage directions"))
    database, events = await _run_streaming_turn(
        tmp_path, db_name="test_vocal.db", session_id="vocal_session", prompt="……",
        token_chunks=('{"lines": [{"zh": "（叹气）……", "ja": "（ため息）……", "emotion": "sad", "act": {}}]}',),
        mock_synthesize=mock_synthesize, emotion="sad",
    )
    assert mock_synthesize.call_count == 0
    line_audio = await _assert_line_statuses(database, "vocal_session", events, ["skipped"])
    assert line_audio[0]["chunks"] == []


@pytest.mark.asyncio
async def test_streaming_pipeline_mixed_vocal_and_non_vocal_lines(tmp_path: Path):
    mock_synthesize = AsyncMock(return_value=("/audio/cache/line1.wav", tmp_path / "line1.wav", 512))
    database, events = await _run_streaming_turn(
        tmp_path, db_name="test_mixed.db", session_id="mixed_session", prompt="你好",
        token_chunks=(
            '{"lines": [',
            '{"zh": "（叹气）……", "ja": "（ため息）……", "emotion": "sad", "act": {}},',
            '{"zh": "早上好。", "ja": "（微笑む）おはよう。", "emotion": "happy", "act": {}}',
            "]}",
        ),
        mock_synthesize=mock_synthesize, emotion="happy",
    )
    assert mock_synthesize.call_count == 1
    assert mock_synthesize.call_args[0][0] == "（微笑む）おはよう。"
    await _assert_line_statuses(database, "mixed_session", events, ["skipped", "ready"])


@pytest.mark.asyncio
async def test_turn_without_voice_records_no_first_audio_time(tmp_path: Path):
    # A reply with nothing to voice has no first audio; filling the whole-turn
    # latency in made the first-audio statistic look as slow as the reply.
    metrics = SimpleNamespace(record_chat_turn=AsyncMock(return_value={}))
    await _run_streaming_turn(
        tmp_path, db_name="test_no_voice.db", session_id="no_voice_session", prompt="……",
        token_chunks=('{"lines": [{"zh": "（叹气）……", "ja": "（ため息）……", "emotion": "sad", "act": {}}]}',),
        mock_synthesize=AsyncMock(), emotion="sad", metrics_collector=metrics,
        # Whole milliseconds: a stub turn can finish in under 1 ms, where the old fill-in was 0 too.
        token_delay=0.01,
    )
    kwargs = metrics.record_chat_turn.await_args.kwargs
    assert kwargs["total_latency_ms"] > 0
    assert kwargs["tts_first_chunk_ms"] == 0.0
    assert kwargs["tts_cached_chunks"] == kwargs["tts_generated_chunks"] == 0
