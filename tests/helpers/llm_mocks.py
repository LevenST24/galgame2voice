"""Shared mock LLM adapters for streaming and chat service tests."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from collections.abc import AsyncIterator

from galgame2voice.adapters.base import BaseLLMAdapter, ChatMessage, LLMResponse, TestResult


class MockStreamingLLMAdapter(BaseLLMAdapter):
    def __init__(self, stream_chunks: list[str] | None = None, sync_response: str | None = None):
        super().__init__(api_key="sk-test-key", base_url="http://mock-llm")
        self.stream_chunks = stream_chunks or [
            '{"chinese": "你好，指挥官！',
            '今天的天气很适合出海呢。',
            '", "japanese": "こんにちは、指揮官！',
            '今日はいい天気ですね。',
            '"}',
        ]
        self.sync_response = sync_response or json.dumps({
            "chinese": "早上好，今天也要元气满满哦！",
            "japanese": "おはようございます！今日も一日頑張りましょう。",
        }, ensure_ascii=False)

    async def chat(self, messages: list[ChatMessage], model: str, temperature: float = 1.0, **kwargs: Any) -> LLMResponse:
        return LLMResponse(content=self.sync_response)

    async def stream_chat(self, messages: list[ChatMessage], model: str, temperature: float = 1.0, **kwargs: Any) -> AsyncIterator[str]:
        for chunk in self.stream_chunks:
            await asyncio.sleep(0.005)
            yield chunk

    async def test_connection(self, model: str | None = None) -> TestResult:
        return TestResult(success=True, message="Connected", latency_ms=10.0)

    async def list_models(self) -> list[str]:
        return ["mock-chat"]


__all__ = ["MockStreamingLLMAdapter"]
