"""A whole-reply (non-lines) reply shows the same emotion on the portrait as the voice uses."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator

SAD_REPLIES = [
    json.dumps({
        "tts": {"speed": 1.0, "temp": 0.9, "emotion": "sad"},
        "chinese": "谢谢你……可是我好寂寞。",
        "japanese": "ありがとう……でも、寂しいよ。",
    }, ensure_ascii=False),
    "中文：（难过）谢谢你……可是我好寂寞。\n日文：ありがとう……でも、寂しいよ。",
]


async def _run_reply(tmp_path, mock_gpt_sovits, raw):
    database = tmp_path / "fallback.db"
    await init_db(database)
    async with get_db(database) as conn:
        user = await crud.add_message(conn, MessageCreate(session_id="fb", role="user", content_chinese="问题"))
    voiced = []

    async def synthesize(sentence, **kwargs):
        voiced.append(dict(kwargs.get("options") or {}))
        response = await mock_gpt_sovits.handle_request("GET", "/tts", params={"text": sentence})
        path = tmp_path / f"{kwargs['filename_prefix']}.wav"
        path.write_bytes(response.content)
        return f"/audio/{path.name}", path, {}

    async def tokens(*args, **options):
        for start in range(0, len(raw), 7):
            yield raw[start:start + 7]
            await asyncio.sleep(0)

    coordinator = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=tokens, api_key="synthetic"),
        messages=[], model_name="test", actual_provider_id="custom", session_id="fb", prompt="问题",
        user_msg=user,
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=synthesize)),
        db_path=str(database),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(
            side_effect=lambda **kw: {"emotion": kw.get("explicit_emotion") or "gentle"},
        )),
        concat_wav_fn=lambda *args: True,
    )
    events = [event async for event in coordinator]
    return events, voiced


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", SAD_REPLIES, ids=["legacy_json", "labelled_prose"])
async def test_fallback_line_shows_the_emotion_its_voice_uses(tmp_path, mock_gpt_sovits, raw):
    events, voiced = await _run_reply(tmp_path, mock_gpt_sovits, raw)
    assert events[-1]["event"] == "done"
    lines = [event["data"] for event in events if event["event"] == "line"]
    assert len(lines) == 1
    # The voice reads the whole sad reply with the sad reference clip.
    assert [options.get("emotion") for options in voiced] == ["sad"]
    assert events[-1]["data"]["emotion"] == "sad"
    # The portrait follows the line's emotion, so it must be the same one.
    assert lines[0]["emotion"] == "sad", (
        f"portrait emotion {lines[0]['emotion']!r} differs from the voice's 'sad' reference clip"
    )
