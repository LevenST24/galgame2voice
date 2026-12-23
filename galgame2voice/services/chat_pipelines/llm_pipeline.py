"""
LLM Stream Pipeline for Galgame2Voice.
Encapsulates token streaming from LLM adapters with cancellation monitoring
and defensive socket/generator cleanup.
"""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import aclosing
from typing import Any, AsyncGenerator

from galgame2voice.services.pictures import with_picture_note
from galgame2voice.utils.error_types import ConfigurationSelectionError

logger = logging.getLogger("galgame2voice.services.chat_pipelines.llm_pipeline")


_REFUSED = re.compile(r"\b(?:400|404|415|422|500|501)\b")
_ABOUT_PICTURES = re.compile(r"image|vision|multi-?modal|unknown variant|must be a string|图片|图像|视觉|多模态", re.IGNORECASE)
# Models that turned a picture down since the app started: earlier pictures are no longer sent to them.
_no_pictures: set[tuple[str, str]] = set()


def _refused_picture(exc: Exception) -> bool:
    """Whether the model service turned the request down because it holds a picture."""
    text = str(exc)
    return bool(_REFUSED.search(text) and _ABOUT_PICTURES.search(text))


def _picture_of(message: Any) -> str:
    return getattr(message, "picture", "")


class LlmStreamPipeline:
    """
    Manages asynchronous token streaming from an LLM adapter.
    """

    def __init__(
        self,
        adapter: Any,
        messages: list[dict[str, Any]],
        model_name: str,
        cancel_event: asyncio.Event | None = None,
        temperature: float | None = None,
        top_p: float | None = None,
        max_tokens: int | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        reasoning_effort: str | None = None,
    ) -> None:
        self.adapter = adapter
        self.messages = messages
        self.model_name = model_name
        self.cancel_event = cancel_event
        self.temperature = temperature
        self.top_p = top_p
        self.max_tokens = max_tokens
        self.frequency_penalty = frequency_penalty
        self.presence_penalty = presence_penalty
        self.reasoning_effort = reasoning_effort

    async def stream_tokens(self) -> AsyncGenerator[str, None]:
        """Streams the reply. A model that takes no pictures still answers a message sent after one."""
        shown = any(_picture_of(message) for message in self.messages)
        shows_now = shown and bool(_picture_of(self.messages[-1]))
        model = (str(getattr(self.adapter, "base_url", "")), self.model_name)
        if shown and not shows_now and model in _no_pictures:
            self._leave_out_pictures()
            shown = False
        started = False
        try:
            async with aclosing(self._stream_once()) as tokens:
                async for token in tokens:
                    started = True
                    yield token
            return
        except Exception as exc:
            if started or not shown or not _refused_picture(exc):
                raise
            _no_pictures.add(model)
            if shows_now:
                raise ConfigurationSelectionError(
                    "当前的对话模型没有收下这张图片", error_code="PICTURE_UNSUPPORTED", status_code=400
                ) from exc
            logger.info("The model takes no pictures; asking again without the earlier ones.")
        self._leave_out_pictures()
        async with aclosing(self._stream_once()) as tokens:
            async for token in tokens:
                yield token

    def _leave_out_pictures(self) -> None:
        self.messages = [
            message.model_copy(update={"content": with_picture_note(message.content, message.picture), "picture": ""})
            if _picture_of(message) else message
            for message in self.messages
        ]

    async def _stream_once(self) -> AsyncGenerator[str, None]:
        """
        Streams raw tokens from the underlying adapter while checking cancel_event.
        Guarantees socket/generator aclose() cleanup upon completion or interruption.
        """
        stream_kwargs: dict[str, Any] = {"model": self.model_name}
        if self.temperature is not None:
            stream_kwargs["temperature"] = self.temperature
        if self.top_p is not None:
            stream_kwargs["top_p"] = self.top_p
        if self.max_tokens is not None:
            stream_kwargs["max_tokens"] = self.max_tokens
        if self.frequency_penalty is not None:
            stream_kwargs["frequency_penalty"] = self.frequency_penalty
        if self.presence_penalty is not None:
            stream_kwargs["presence_penalty"] = self.presence_penalty
        if self.reasoning_effort is not None:
            stream_kwargs["reasoning_effort"] = self.reasoning_effort

        stream_gen = None
        try:
            stream_gen = self.adapter.stream_chat(self.messages, **stream_kwargs)
            async for token in stream_gen:
                if self.cancel_event and self.cancel_event.is_set():
                    break
                yield token
        finally:
            if stream_gen is not None and hasattr(stream_gen, "aclose"):
                try:
                    await asyncio.wait_for(stream_gen.aclose(), timeout=0.05)
                except (asyncio.TimeoutError, Exception) as exc:
                    logger.debug("Silently ignored stream generator close error: %s", exc)
