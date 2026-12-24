"""What each provider is asked: address, key, sampling and thinking fields, pictures, and Ollama's own API."""

import json

import httpx
import pytest

from galgame2voice.adapters.base import ChatMessage, bind_stream_progress_hook, reset_stream_progress_hook
from galgame2voice.adapters.llm import ollama_native
from galgame2voice.adapters.registry import PROVIDER_PRESETS, get_llm_adapter
from galgame2voice.services.pictures import save_picture
from galgame2voice.utils.error_diagnostics import StreamIncompleteError, StreamTruncatedError
from tests.llm_support import HI, slept, sse, upstream

SLIDERS = {"temperature": 1.5, "top_p": 0.9, "frequency_penalty": 0.5, "max_tokens": 512}
NOT_CLAUDE = "temperature top_p frequency_penalty"
OFF = {"thinking": {"type": "disabled"}}
CACHED = {"cache_control": {"type": "ephemeral"}}
LOW = {"output_config": {"effort": "low"}}


async def _ask(adapter, model, messages=HI, **kwargs):
    return "".join([token async for token in adapter.stream_chat(messages, model=model, max_retries=0, **kwargs)])


@pytest.mark.parametrize(("provider", "model", "effort", "dropped", "added"), [
    ("openai", "gpt-6-luna", "none", "max_tokens", {"reasoning_effort": "none", "max_completion_tokens": 512}),
    ("openai", "gpt-6-luna", None, "temperature top_p max_tokens", {"max_completion_tokens": 512}),
    ("openai", "gpt-6.1-sol", "none", "temperature top_p max_tokens",
     {"reasoning_effort": "low", "max_completion_tokens": 512}),
    ("deepseek", "deepseek-flash", "none", "", OFF),
    ("deepseek", "deepseek-flash", "low", "", {"reasoning_effort": "low"}),
    ("gemini", "gemini-3.8-flash", "none", "frequency_penalty", {"reasoning_effort": "minimal"}),
    ("xai", "grok-4.7", "none", "frequency_penalty", {"reasoning_effort": "low"}),
    ("xai", "grok-4.7", "high", "frequency_penalty", {"reasoning_effort": "high"}),
    ("xai", "grok-4.20-0309-non-reasoning", "high", "", {}),
    ("glm", "glm-5.3", "none", "", {"temperature": 1.0, "reasoning_effort": "low"}),
    ("glm", "glm-5.3", "medium", "", {"temperature": 1.0, "reasoning_effort": "high"}),
    ("glm", "glm-5.3", None, "", {"temperature": 1.0}),
    ("glm", "glm-5.2", "none", "", {"temperature": 1.0, "reasoning_effort": "none"}),
    ("glm", "glm-4.7-flash", "none", "", {"temperature": 1.0, **OFF}),
    ("glm", "glm-4-long", "low", "", {"temperature": 1.0}),
    ("moonshot", "kimi-k3.1-pro", "medium", "temperature top_p frequency_penalty max_tokens",
     {"reasoning_effort": "high", "max_completion_tokens": 512}),
    ("moonshot", "kimi-k2.6", "none", "", {"reasoning_effort": "none"}),
    ("qwen", "qwen-max-latest", "medium", "", {"reasoning_effort": "medium"}),
    ("siliconflow", "deepseek-ai/DeepSeek-V3", None, "", {}),
    ("anthropic", "claude-sonnet-5-5", "none", NOT_CLAUDE, {"thinking": {"type": "between_tools"}, **LOW}),
    ("anthropic", "claude-haiku-5-5", "none", NOT_CLAUDE, {**OFF, **LOW}),
    ("anthropic", "claude-opus-5-5", "none", NOT_CLAUDE, LOW),
    ("anthropic", "claude-sonnet-5-5", "medium", NOT_CLAUDE, {"output_config": {"effort": "medium"}}),
    ("anthropic", "claude-sonnet-5-5", None, NOT_CLAUDE, {}),
])
async def test_each_provider_gets_only_the_fields_it_accepts(upstream, provider, model, effort, dropped, added):
    upstream.answer(sse(provider if provider == "anthropic" else "openai", "你", "好"))
    adapter = get_llm_adapter(provider, api_key="  k-test ", reasoning_effort=effort, custom_headers={"X-Org": "a"})
    # A zero penalty is the default; relays that reject the field still work without it.
    assert await _ask(adapter, model, presence_penalty=0, **SLIDERS) == "你好"
    [request] = upstream.requests
    path = "/messages" if provider == "anthropic" else "/chat/completions"
    assert str(request.url) == PROVIDER_PRESETS[provider]["default_base_url"] + path
    key = request.headers.get("x-api-key") or request.headers["Authorization"].removeprefix("Bearer ")
    assert (key, request.headers["X-Org"]) == ("k-test", "a")
    kept = {name: value for name, value in SLIDERS.items() if name not in dropped.split()}
    messages = [{"role": "user", "content": "你好"}]
    # Known to report a stream's token usage only when asked; the others are not sent a field they may refuse.
    usage = {"stream_options": {"include_usage": True}} if provider in ("openai", "gemini", "qwen") else {}
    assert upstream.sent[0] == {"model": model, "messages": messages, "stream": True, **usage, **kept, **added}
    assert await _ask(adapter, model) == "你好", "the sliders are optional"


async def test_qwen_slider_ends_stay_inside_the_range_dashscope_accepts(upstream):
    upstream.answer(sse("openai", "好"))
    await _ask(get_llm_adapter("qwen", api_key="k"), "qwen-plus", temperature=2.0, top_p=0)
    assert (upstream.sent[0]["temperature"], upstream.sent[0]["top_p"]) == (1.99, 0.01)


@pytest.mark.parametrize(("provider", "effort", "sent"), [
    ("openai", "none", {"max_completion_tokens": 1, "reasoning_effort": "none"}),
    ("moonshot", "none", {"max_completion_tokens": 1, "reasoning_effort": "low"}),
    ("deepseek", "none", {"max_tokens": 1, **OFF}),
    ("custom", None, {"max_tokens": 1}),
])
async def test_the_connection_test_asks_the_model_when_the_list_is_missing(upstream, provider, effort, sent):
    adapter = get_llm_adapter(provider, api_key="k", allow_private=True, reasoning_effort=effort)
    for models_answer in (httpx.Response(400, text="bad request"), httpx.Response(200, json={"data": []})):
        upstream.answer(models_answer, httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]}))
        result = await adapter.test_connection()
        assert (result.success, result.models) == (True, [adapter.default_model])
        assert [request.method for request in upstream.requests] == ["GET", "POST"]
        ping = {"model": adapter.default_model, "messages": [{"role": "user", "content": "ping"}]}
        assert upstream.sent[1] == {**ping, **sent}


@pytest.mark.parametrize(("provider", "base_url", "expected"), [
    ("deepseek", "https://api.deepseek.com/v1/Chat/Completions/", "https://api.deepseek.com/v1/chat/completions"),
    ("qwen", "\u200bhttps://relay.example.com/v1/ ", "https://relay.example.com/v1/chat/completions"),
    ("custom", "https://gemini.googleapis.com/v1", "https://gemini.googleapis.com/v1/chat/completions"),
    # The form Anthropic-compatible services publish for the official SDK, without /v1.
    ("anthropic", "https://api.deepseek.com/anthropic", "https://api.deepseek.com/anthropic/v1/messages"),
    ("anthropic", "https://api.anthropic.com/v1/", "https://api.anthropic.com/v1/messages"),
    ("anthropic", "https://relay.example.com/v1/messages", "https://relay.example.com/v1/messages"),
])
async def test_a_pasted_address_leads_to_the_chat_endpoint(upstream, provider, base_url, expected):
    upstream.answer(sse("openai", "好"))
    await _ask(get_llm_adapter(provider, "k", base_url), "m", frequency_penalty=0.5)
    assert str(upstream.requests[0].url) == expected
    # Google refuses penalties, also when its address is entered as a custom service.
    assert ("frequency_penalty" in upstream.sent[0]) is (provider in ("deepseek", "qwen"))


@pytest.mark.parametrize(("turns", "system", "expected"), [
    ([("user", "一"), ("user", "二"), ("assistant", "三"), ("assistant", "四")], None,
     [("user", "一\n\n二"), ("assistant", "三\n\n四")]),
    ([("system", "人设"), ("system", ""), ("assistant", "欢迎"), ("user", "  ")], "人设",
     [("user", "Hello"), ("assistant", "欢迎"), ("user", "...")]),
])
async def test_claude_turns_alternate_and_the_persona_goes_on_top(upstream, turns, system, expected):
    upstream.answer(sse("anthropic", "好", finish="end_turn"))
    messages = [ChatMessage(role=role, content=text) for role, text in turns]
    await _ask(get_llm_adapter("anthropic", api_key="k"), None, messages)
    assert [(m["role"], m["content"]) for m in upstream.sent[0]["messages"]] == expected
    assert upstream.sent[0].get("system") == system


@pytest.mark.parametrize(("model", "stable", "sent"), [
    ("claude-sonnet-5-5", 2, [{"type": "text", "text": "人设", **CACHED}, {"type": "text", "text": "，喜欢猫"}]),
    ("anthropic/claude-opus-4.8", 9, [{"type": "text", "text": "人设，喜欢猫", **CACHED}]),
    ("claude-sonnet-5-5", 0, "人设，喜欢猫"),
    ("deepseek-chat", 2, "人设，喜欢猫"),
])
async def test_only_claude_gets_the_unchanging_start_marked_for_its_cache(upstream, model, stable, sent):
    upstream.answer(sse("anthropic", "好"))
    system = ChatMessage(role="system", content="人设，喜欢猫", stable_chars=stable)
    await _ask(get_llm_adapter("anthropic", api_key="k"), model, [system, *HI])
    assert upstream.sent[0]["system"] == sent


# --- Ollama's own API ------------------------------------------------------------------------------------------------

OLLAMA_REPLY = [{"message": {"thinking": "嗯"}}, {"message": {"content": "你"}}, {"message": {"content": "好"}}]
OLLAMA_DONE = {"message": {"content": ""}, "done": True, "done_reason": "stop"}


def _ollama(*, version="0.6.1", show=None, chunks=(*OLLAMA_REPLY, OLLAMA_DONE), low_memory=False):
    """Answers like Ollama, or like another OpenAI-compatible server when ``version`` is None."""
    def answer(request):
        path, body = request.url.path, json.loads(request.content or b"{}")
        if path == "/api/version":
            return httpx.Response(200, json={"version": version}) if version else httpx.Response(404)
        if path == "/api/show":
            return httpx.Response(200, json=show or {})
        if path != "/api/chat":
            return sse("openai", "openai")
        if low_memory and "num_ctx" in body["options"]:
            error = "model requires more system memory (7.3 GiB) than is available (5.1 GiB)"
            return httpx.Response(500, json={"error": error})
        lines = "\n".join(json.dumps(chunk) for chunk in chunks)
        return httpx.Response(200, text=lines + "\n\nnot json\n[]\n", headers={"content-type": "application/x-ndjson"})
    return answer


async def _ollama_reply(content="你好", *, base_url="http://127.0.0.1:11434/v1", effort=None, picture="", **kwargs):
    adapter = get_llm_adapter("custom", base_url=base_url, allow_private=True, reasoning_effort=effort)
    return await _ask(adapter, "m:latest", [ChatMessage(role="user", content=content, picture=picture)], **kwargs)


@pytest.fixture
def ollama(upstream):
    return lambda **kwargs: upstream.answer(_ollama(**kwargs))


def _chats(upstream):
    return [json.loads(request.content) for request in upstream.requests if request.url.path == "/api/chat"]


async def test_ollama_gets_a_context_the_prompt_fits_in(ollama, upstream):
    ollama()
    stages = []
    token = bind_stream_progress_hook(stages.append)
    try:
        assert await _ollama_reply(temperature=0.7, top_p=0.9, max_tokens=300, frequency_penalty=0) == "你好"
    finally:
        reset_stream_progress_hook(token)
    assert stages == ["thinking"], "thinking is reported, not shown"
    assert _chats(upstream) == [{
        "model": "m:latest", "messages": [{"role": "user", "content": "你好"}], "stream": True,
        "options": {"temperature": 0.7, "top_p": 0.9, "num_predict": 300, "num_ctx": 4096},
    }]
    await _ollama_reply("长" * 7500)
    assert _chats(upstream)[-1]["options"]["num_ctx"] == 12288


@pytest.mark.parametrize(("show", "effort", "num_ctx", "think"), [
    ({"model_info": {"llama.context_length": 2048}}, None, 2048, None),
    ({"parameters": "stop \"<x>\"\nnum_ctx                        32768"}, None, None, None),
    ({"parameters": "num_ctx 2048"}, None, 4096, None),
    # A model that thinks needs room for it before the reply.
    ({"capabilities": ["completion", "thinking"]}, None, 6144, None),
    ({"capabilities": ["completion", "thinking"]}, "low", 6144, "low"),
    ({"capabilities": ["completion", "thinking"]}, "none", 4096, False),
    ({"capabilities": ["completion"]}, "low", 4096, None),
])
async def test_ollama_context_and_thinking_follow_the_model(ollama, upstream, show, effort, num_ctx, think):
    ollama(show=show)
    await _ollama_reply(effort=effort)
    [body] = _chats(upstream)
    assert (body["options"].get("num_ctx"), body.get("think")) == (num_ctx, think)


async def test_a_growing_ollama_chat_keeps_the_size_it_started_with():
    system = {"role": "system", "content": "设" * 2100}
    turns = [{"role": "user", "content": "问" * 40}, {"role": "assistant", "content": "答" * 200}] * 5
    payloads = [{"model": "m", "messages": [system, *turns[:count]], "temperature": 1} for count in range(1, 11)]
    sizes = {ollama_native.build_ollama_payload("http://x", body, {})["options"]["num_ctx"] for body in payloads}
    assert sizes == {6144}
    # Ollama before 0.6.4 does not say which models think, so the name decides.
    thinking = ollama_native.build_ollama_payload("http://x", {**payloads[0], "model": "deepseek-r1:8b"}, {})
    assert thinking["options"]["num_ctx"] == 8192


@pytest.mark.parametrize(("chunks", "error"), [
    ((*OLLAMA_REPLY, {**OLLAMA_DONE, "done_reason": "length"}), StreamTruncatedError),
    ([{"error": "model 'x' not found"}], RuntimeError),
    (OLLAMA_REPLY, StreamIncompleteError),
])
async def test_an_ollama_reply_that_does_not_finish_raises(ollama, chunks, error):
    ollama(chunks=chunks)
    with pytest.raises(error):
        await _ollama_reply()


async def test_other_servers_keep_the_openai_endpoint_and_are_asked_once(ollama, upstream):
    ollama(version=None)
    assert [await _ollama_reply(), await _ollama_reply()] == ["openai", "openai"]
    assert await _ollama_reply(base_url="https://8.8.8.8/v1") == "openai"
    assert [r.url.path for r in upstream.requests] == ["/api/version", *["/v1/chat/completions"] * 3]


async def test_ollama_without_memory_for_a_long_context_uses_its_default(ollama, upstream):
    ollama(low_memory=True)
    assert [await _ollama_reply(), await _ollama_reply()] == ["你好", "你好"]
    assert ["num_ctx" in body["options"] for body in _chats(upstream)] == [True, False, False]


async def test_a_shown_picture_reaches_every_kind_of_provider(ollama, upstream):
    name = save_picture(b"\x89PNG\r\n\x1a\npixels")
    data = "iVBORw0KGgpwaXhlbHM="
    ollama()
    await _ollama_reply("看", picture=name)
    assert _chats(upstream)[0]["messages"] == [{"role": "user", "content": "看", "images": [data]}]

    messages = [ChatMessage(role="user", content="早"), ChatMessage(role="user", content="看", picture=name)]
    upstream.answer(sse("openai", "好"))
    await _ask(get_llm_adapter("openai", api_key="k"), "gpt-6-luna", messages)
    assert upstream.sent[0]["messages"][1]["content"] == [
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}}, {"type": "text", "text": "看"},
    ]
    upstream.answer(sse("anthropic", "好", finish="end_turn"))
    await _ask(get_llm_adapter("anthropic", api_key="k"), None, messages)
    assert upstream.sent[0]["messages"] == [{"role": "user", "content": [
        {"type": "text", "text": "早"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}},
        {"type": "text", "text": "看"},
    ]}]
