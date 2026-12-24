"""Shared set-up of the chat streaming tests: a real service or coordinator with a scripted model and voice."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator
from galgame2voice.services.chat_service import ChatService


def reply(*lines):
    """A model reply of (zh, ja[, emotion[, act]]) lines."""
    keys = ("zh", "ja", "emotion", "act")
    items = [dict(zip(keys, (*line, *("gentle", {})[len(line) - 2:]), strict=True)) for line in lines]
    return json.dumps({"lines": items}, ensure_ascii=False)


def tokens_of(*chunks, size=0, then=None):
    """The model writes these chunks (cut into pieces of `size`), then runs `then`."""
    if size:
        chunks = [text[i:i + size] for text in chunks for i in range(0, len(text), size)]

    async def tokens(*args, **kwargs):
        for chunk in chunks:
            yield chunk
            await asyncio.sleep(0)
        if then is not None:
            await then()

    return tokens


async def forever():
    await asyncio.Event().wait()


async def make_service(tmp_path, tokens, synthesize=None, **kwargs):
    database = tmp_path / "chat.db"
    await init_db(database)
    if synthesize is not None:
        kwargs["tts_service"] = SimpleNamespace(
            audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=synthesize), aclose=AsyncMock())
    service = ChatService(db_path=database, **kwargs)
    adapter = SimpleNamespace(stream_chat=tokens, api_key="synthetic")
    service._get_active_llm_adapter = AsyncMock(return_value=(adapter, "test", "custom"))
    service._extract_memory_safe = AsyncMock()
    return service


async def collect(stream):
    return [event async for event in stream]


async def read_until(stream, name, seconds=5):
    """Read events up to and including the first one called `name`."""
    events = []
    while not events or events[-1]["event"] != name:
        events.append(await asyncio.wait_for(anext(stream), seconds))
    return events


def data_of(events, name):
    return [event["data"] for event in events if event["event"] == name]


async def rows(database, session_id, columns="role, content_chinese"):
    async with get_db(database) as conn:
        found = await conn.execute(f"SELECT {columns} FROM messages WHERE session_id=? ORDER BY id", (session_id,))
        return [tuple(row) for row in await found.fetchall()]


async def affection(database):
    async with get_db(database) as conn:
        found = await conn.execute("SELECT COALESCE(SUM(affection_score), 0) FROM character_affection")
        return (await found.fetchone())[0]


async def saved_reply(database, session_id="lines"):
    async with get_db(database) as conn:
        replies = [m for m in await crud.get_recent_messages(conn, session_id) if m.role == "assistant"]
    assert len(replies) == 1, "the reply is saved exactly once"
    return replies[0]


def parse_sse(body):
    """The named events of an SSE body, as the page reads them."""
    events = []
    for frame in body.replace("\r\n", "\n").split("\n\n"):
        fields = dict(line.split(": ", 1) for line in frame.splitlines() if not line.startswith(":"))
        if "data" in fields:
            events.append({"event": fields.get("event", "message"), "data": json.loads(fields["data"])})
    return events


@pytest.fixture
async def coordinator_factory(tmp_path, mock_gpt_sovits):
    """Builds a coordinator for a saved question; a Japanese line with 失敗 in it cannot be voiced."""
    database = tmp_path / "stream.db"
    await init_db(database)
    async with get_db(database) as conn:
        user = await crud.add_message(conn, MessageCreate(session_id="lines", role="user", content_chinese="问题"))

    async def synthesize(sentence, **kwargs):
        mock_gpt_sovits.fail_on_step("tts" if "失敗" in sentence else None)
        response = await mock_gpt_sovits.handle_request("GET", "/tts", params={"text": sentence})
        if response.is_error:
            raise RuntimeError("TTS synthesis failed with status 400: CUDA out of memory")
        path = tmp_path / f"{kwargs['filename_prefix']}.wav"
        path.write_bytes(response.content)
        return f"/audio/{path.name}", path, {}

    tts = SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=synthesize))

    def create(*, tokens=None, **kwargs):
        script = reply(("第一句。", "一番です。"), ("第二句。", "二番です。"), ("第三句。", "三番です。"))
        settings = {
            "adapter": SimpleNamespace(stream_chat=tokens or tokens_of(script, size=8), api_key="synthetic"),
            "messages": [], "model_name": "test", "actual_provider_id": "custom", "session_id": "lines",
            "prompt": "问题", "user_msg": user, "tts_service": tts, "db_path": str(database),
            "metrics_collector": SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
            "affection_service": SimpleNamespace(handle_turn_affection=AsyncMock(
                side_effect=lambda **kw: {"emotion": kw.get("explicit_emotion") or "gentle"})),
        }
        return StreamCoordinator(**{**settings, **kwargs}), tts, database

    return create
