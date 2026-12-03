"""A plain-prose reply cut short is kept, so the page has to receive its text."""

import asyncio

import pytest

from galgame2voice.adapters.base import validate_stream_completion
from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from tests.test_stream_reply_lines import coordinator_factory as coordinator_factory

pytestmark = pytest.mark.asyncio

PROSE = "你好呀。今天天气很好。我们去公园散步吧！" * 10 + "然后我们"


@pytest.mark.parametrize(("saw_terminal", "finish_reason", "error_code"), [
    (True, "length", "stream_truncated_on_length"),
    (False, None, "stream_incomplete"),
    (True, "content_filter", "stream_truncated_content_filtered"),
])
async def test_cut_prose_reply_reaches_the_page_before_the_error(
    coordinator_factory, saw_terminal, finish_reason, error_code,
):
    # Prose is held back while streaming, and the page stops reading at the error event.
    async def tokens(*args, **kwargs):
        for i in range(0, len(PROSE), 6):
            yield PROSE[i:i + 6]
            await asyncio.sleep(0)
        validate_stream_completion(yielded_any=True, saw_terminal=saw_terminal, finish_reason=finish_reason)

    coordinator, _, database = coordinator_factory(tokens=tokens)
    events = [event async for event in coordinator]
    kinds = [event["event"] for event in events]
    error_at = kinds.index("error")
    assert events[error_at]["data"]["error_code"] == error_code
    async with get_db(database) as conn:
        saved = await crud.get_recent_messages(conn, "lines")
    kept = [message.content_chinese for message in saved if message.role == "assistant"]
    assert kept and kept[0].startswith("你好呀")
    shown = "".join(event["data"]["delta_chinese"] for event in events[:error_at] if event["event"] == "text")
    assert shown == kept[0]


@pytest.mark.parametrize(("error_message", "error_code"), [
    (
        "Streaming request failed to https://api.example/v1/chat/completions: peer closed connection",
        "CONNECTION_RESET",
    ),
    (
        "Streaming error from provider: server_error: upstream stream aborted",
        "PROVIDER_ERROR",
    ),
])
async def test_prose_reply_dropped_by_stream_error_reaches_page_before_error(
    coordinator_factory, error_message, error_code,
):
    # Mid-stream socket drops and provider stream errors are not marked is_truncation,
    # yet teardown still persists the finalized prose reply; send the text before error.
    async def tokens(*args, **kwargs):
        for i in range(0, len(PROSE), 6):
            yield PROSE[i:i + 6]
            await asyncio.sleep(0)
        raise RuntimeError(error_message)

    coordinator, _, database = coordinator_factory(tokens=tokens)
    events = [event async for event in coordinator]
    kinds = [event["event"] for event in events]
    error_at = kinds.index("error")
    assert events[error_at]["data"]["error_code"] == error_code
    async with get_db(database) as conn:
        saved = await crud.get_recent_messages(conn, "lines")
    kept = [message.content_chinese for message in saved if message.role == "assistant"]
    assert kept and kept[0].startswith("你好呀")
    shown = "".join(event["data"]["delta_chinese"] for event in events[:error_at] if event["event"] == "text")
    assert shown == kept[0]
