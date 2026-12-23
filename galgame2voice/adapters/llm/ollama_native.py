"""
Ollama's own chat API, for what its OpenAI-compatible endpoint cannot do.

``/v1/chat/completions`` has no way to set the context length. Ollama then uses its default (2048
tokens in 0.6.1, 4096 in 0.40) and drops whatever does not fit without an error. A character's
persona and reply format alone take about 1,800 tokens. ``/api/chat`` takes the length per request.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
import json
import logging
import re
import time
from typing import Any

import httpx

from galgame2voice.adapters.base import assert_safe_llm_url
from galgame2voice.utils.http_client import is_local_or_lan_url

logger = logging.getLogger("galgame2voice.adapters.llm.ollama_native")

# Older versions reserve memory for four chats of this length, so no more is asked for than needed.
CONTEXT_SIZES = (4096, 6144, 8192, 12288, 16384, 32768)
# Room kept for a chat that has just begun to grow into, for the reply, and for the thinking before it.
HISTORY_TOKENS = 1500
REPLY_TOKENS = 1024
THINKING_TOKENS = 3072
_PROBE_TIMEOUT = httpx.Timeout(3.0)
# How long an address that is some other server is not asked again.
_NOT_OLLAMA_TTL_S = 300.0
_not_ollama_until: dict[str, float] = {}
# Models that did not fit in memory with the context asked for; they keep Ollama's own default.
_default_context_only: set[tuple[str, str]] = set()

# Ollama before 0.6.4 does not say which models think.
_RE_THINKING_MODEL = re.compile(r"r1|qwq|qwen3|gpt-oss|magistral|think|reason", re.IGNORECASE)
_RE_NUM_CTX = re.compile(r"^\s*num_ctx\s+(\d+)\s*$", re.MULTILINE)
_OPTION_NAMES = {
    "top_p": "top_p", "max_tokens": "num_predict", "seed": "seed",
    "frequency_penalty": "frequency_penalty", "presence_penalty": "presence_penalty",
}


def forget_probed_servers() -> None:
    """Clears what was learned about servers and models (used by tests)."""
    _not_ollama_until.clear()
    _default_context_only.clear()


def give_up_long_context(root: str, model: str, error: Exception) -> bool:
    """True when ``error`` says the model does not fit in memory and a shorter context was not tried yet."""
    if "more system memory" not in str(error) or (root, model) in _default_context_only:
        return False
    logger.warning("Ollama has too little memory for %s with a longer context, using its default", model)
    _default_context_only.add((root, model))
    return True


def ollama_root(endpoint_base_url: str) -> str | None:
    """``http://127.0.0.1:11434`` for ``http://127.0.0.1:11434/v1``; None if it cannot be a local Ollama."""
    url = endpoint_base_url.rstrip("/")
    if not url.lower().endswith("/v1") or not is_local_or_lan_url(url):
        return None
    return url[:-3].rstrip("/")


async def describe_ollama_model(
    root: str, model: str, *, client: Any, headers: dict[str, str], allow_private: bool,
) -> dict[str, Any] | None:
    """What Ollama says about ``model``, or None when this is not an Ollama that has it."""
    now = time.monotonic()
    if _not_ollama_until.get(root, 0.0) > now:
        return None
    try:
        await assert_safe_llm_url(root, allow_private=allow_private)
    except PermissionError:
        # The chat request is refused the same way, with its own explanation.
        return None
    try:
        version = await client.get(f"{root}/api/version", headers=headers, timeout=_PROBE_TIMEOUT)
        if version.status_code != 200 or not isinstance(version.json().get("version"), str):
            raise ValueError("no Ollama version")
    except httpx.HTTPError:
        # Not running or busy: the chat request itself reports that better.
        return None
    except (ValueError, AttributeError):
        _not_ollama_until[root] = now + _NOT_OLLAMA_TTL_S
        return None
    try:
        shown = await client.post(f"{root}/api/show", json={"model": model}, headers=headers, timeout=_PROBE_TIMEOUT)
        info = shown.json() if shown.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None
    return info if isinstance(info, dict) else None


def _model_context_length(info: dict[str, Any]) -> int | None:
    details = info.get("model_info")
    if not isinstance(details, dict):
        return None
    return next(
        (value for key, value in details.items()
         if key.endswith(".context_length") and isinstance(value, int) and value > 0),
        None,
    )


def estimate_tokens(text: str) -> int:
    """A cautious guess: one token per Chinese or Japanese character, one per three others."""
    wide = sum(1 for ch in text if ord(ch) >= 0x2E80)
    return wide + (len(text) - wide + 2) // 3


def choose_context_length(messages: list[dict[str, Any]], info: dict[str, Any], *, reserve: int) -> int | None:
    """The ``num_ctx`` to ask for, or None to keep a longer one set in the model's own Modelfile.

    Only a few sizes are used, and a new chat gets room to grow, because Ollama reloads the model
    whenever the size changes.
    """
    system = history = 0
    for message in messages:
        tokens = estimate_tokens(str(message["content"] or "")) + 8
        if message["role"] == "system":
            system += tokens
        else:
            history += tokens
    need = system + max(history, HISTORY_TOKENS) + reserve
    size = next((size for size in CONTEXT_SIZES if size >= need), CONTEXT_SIZES[-1])
    limit = _model_context_length(info)
    if limit is not None:
        size = min(size, limit)
    own = _RE_NUM_CTX.search(str(info.get("parameters") or ""))
    return None if own is not None and int(own.group(1)) >= size else size


def _native_message(message: dict[str, Any]) -> dict[str, Any]:
    """``/api/chat`` takes a message's pictures beside its text."""
    if not isinstance(message["content"], list):
        return message
    text = "".join(part["text"] for part in message["content"] if part["type"] == "text")
    pictures = [part["image_url"]["url"].partition(",")[2] for part in message["content"] if part["type"] == "image_url"]
    return {**message, "content": text, "images": pictures}


def build_ollama_payload(root: str, openai_payload: dict[str, Any], info: dict[str, Any]) -> dict[str, Any]:
    """Rewrites a chat completions payload for ``/api/chat``."""
    capabilities = info.get("capabilities")
    can_think = isinstance(capabilities, list) and "thinking" in capabilities
    may_think = can_think or (capabilities is None and bool(_RE_THINKING_MODEL.search(openai_payload["model"])))
    effort = openai_payload.get("reasoning_effort")
    options: dict[str, Any] = {"temperature": openai_payload["temperature"]}
    for name, option in _OPTION_NAMES.items():
        if openai_payload.get(name) is not None:
            options[option] = openai_payload[name]
    reserve = openai_payload.get("max_tokens") or REPLY_TOKENS + (THINKING_TOKENS if may_think and effort != "none" else 0)
    messages = [_native_message(message) for message in openai_payload["messages"]]
    num_ctx = choose_context_length(messages, info, reserve=reserve)
    if num_ctx is not None and (root, openai_payload["model"]) not in _default_context_only:
        options["num_ctx"] = num_ctx
    payload: dict[str, Any] = {
        "model": openai_payload["model"], "messages": messages, "stream": True, "options": options,
    }
    # A model that cannot think refuses any level, and an Ollama too old to know "think" ignores false.
    if effort == "none":
        payload["think"] = False
    elif effort and can_think:
        payload["think"] = effort
    return payload


async def as_openai_events(lines: AsyncIterator[str]) -> AsyncIterator[str]:
    """Rewrites Ollama's one-JSON-object-per-line stream as chat completions events."""
    async for line in lines:
        if not line.strip():
            continue
        try:
            chunk = json.loads(line)
        except ValueError:
            continue
        if not isinstance(chunk, dict):
            continue
        if chunk.get("error"):
            yield "data: " + json.dumps({"error": chunk["error"]}, ensure_ascii=False)
            continue
        message = chunk.get("message") if isinstance(chunk.get("message"), dict) else {}
        delta = {"content": message.get("content") or "", "reasoning": message.get("thinking") or ""}
        done = bool(chunk.get("done"))
        reason = (chunk.get("done_reason") or "stop") if done else None
        yield "data: " + json.dumps({"choices": [{"delta": delta, "finish_reason": reason}]}, ensure_ascii=False)
        if done:
            yield "data: [DONE]"


def ollama_consumer(
    consume_sse: Callable[[AsyncIterator[str]], AsyncIterator[str]],
) -> Callable[[AsyncIterator[str]], AsyncIterator[str]]:
    """Wraps a chat completions stream reader so that it reads ``/api/chat``."""
    return lambda lines: consume_sse(as_openai_events(lines))
