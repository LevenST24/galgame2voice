"""Streaming chat cancellation test (re-exports MockStreamingLLMAdapter for backwards compatibility)."""

import asyncio
from unittest.mock import AsyncMock

from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.tts_service import TtsService
from tests.helpers.llm_mocks import MockStreamingLLMAdapter

__all__ = ["MockStreamingLLMAdapter"]


async def test_chat_service_cancellation(temp_db_path, mock_gpt_sovits, tmp_path):
    """A stream cancelled before it takes the turn lock yields nothing."""
    chat_service = ChatService(tts_service=TtsService(client=GptSovitsClient(server=mock_gpt_sovits), audio_dir=tmp_path),
                               db_path=temp_db_path)
    adapter = MockStreamingLLMAdapter(stream_chunks=["chunk1", "chunk2", "chunk3", "chunk4"])
    chat_service._get_active_llm_adapter = AsyncMock(return_value=(adapter, "mock-chat"))
    cancel_ev = asyncio.Event()
    cancel_ev.set()
    assert [ev async for ev in chat_service.stream_chat(prompt="Hello", session_id="test-cancel", cancel_event=cancel_ev)] == []
