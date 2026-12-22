"""A local Ollama is asked through its own API, so a long prompt is not cut to its default context."""

import json

import httpx
import pytest

from galgame2voice.adapters.base import ChatMessage, bind_stream_progress_hook, reset_stream_progress_hook
from galgame2voice.adapters.llm import ollama_native, openai_adapter
from galgame2voice.adapters.llm.custom_adapter import CustomLLMAdapter
from galgame2voice.services.chat_pipelines.llm_pipeline import LlmStreamPipeline
from galgame2voice.services.chat_pipelines.reply_contract import render_lines_schema
from galgame2voice.utils.error_diagnostics import StreamIncompleteError, StreamTruncatedError

BASE = "http://127.0.0.1:11434/v1"
REPLY = [{"message": {"thinking": "嗯"}}, {"message": {"content": "你"}}, {"message": {"content": "好"}}]
DONE = {"message": {"content": ""}, "done": True, "done_reason": "stop"}


class FakeServer:
    """Answers like Ollama, or like another OpenAI-compatible server when ``version`` is None."""

    def __init__(self, *, version="0.6.1", show=None, chunks=(*REPLY, DONE), chat_status=200, low_memory=False):
        self.version, self.show, self.chunks, self.chat_status = version, show or {}, chunks, chat_status
        self.low_memory = low_memory
        self.requests: list[tuple[str, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((path, json.loads(request.content or b"{}")))
        if path == "/api/version":
            return httpx.Response(200, json={"version": self.version}) if self.version else httpx.Response(404)
        if path == "/api/show":
            return httpx.Response(200, json=self.show)
        if path == "/api/chat":
            if self.chat_status != 200:
                return httpx.Response(self.chat_status, json={"error": "model 'x' not found"})
            if self.low_memory and "num_ctx" in self.requests[-1][1]["options"]:
                error = "model requires more system memory (7.3 GiB) than is available (5.1 GiB)"
                return httpx.Response(500, json={"error": error})
            body = "".join(json.dumps(chunk, ensure_ascii=False) + "\n" for chunk in self.chunks)
            return httpx.Response(200, text=body, headers={"content-type": "application/x-ndjson"})
        sse = 'data: {"choices":[{"delta":{"content":"openai"}}]}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    def sent(self, path: str) -> list[dict]:
        return [body for sent_path, body in self.requests if sent_path == path]


@pytest.fixture
def serve(monkeypatch):
    ollama_native.forget_probed_servers()

    def install(server: FakeServer) -> FakeServer:
        client = httpx.AsyncClient(transport=httpx.MockTransport(server))
        monkeypatch.setattr(openai_adapter, "get_llm_http_client", lambda *_args, **_kwargs: client)
        return server

    yield install
    ollama_native.forget_probed_servers()


async def _reply(content: str = "你好", *, base_url: str = BASE, effort: str | None = None, model: str = "m:latest", **kwargs) -> str:
    adapter = CustomLLMAdapter(base_url=base_url, allow_private=True, reasoning_effort=effort)
    messages = [ChatMessage(role="user", content=content)]
    return "".join([token async for token in adapter.stream_chat(messages, model=model, max_retries=0, **kwargs)])


async def test_ollama_gets_a_context_the_prompt_fits_in(serve):
    server = serve(FakeServer())
    assert await _reply(temperature=0.7, top_p=0.9, max_tokens=300, frequency_penalty=0) == "你好"
    assert server.sent("/v1/chat/completions") == []
    [body] = server.sent("/api/chat")
    assert body == {
        "model": "m:latest", "messages": [{"role": "user", "content": "你好"}], "stream": True,
        "options": {"temperature": 0.7, "top_p": 0.9, "num_predict": 300, "num_ctx": 4096},
    }
    await _reply("长" * 7500)
    assert server.sent("/api/chat")[-1]["options"]["num_ctx"] == 12288


async def test_a_growing_chat_keeps_the_size_it_started_with():
    system = {"role": "system", "content": "设" * 2100}
    turns = [{"role": "user", "content": "问" * 40}, {"role": "assistant", "content": "答" * 200}] * 5
    sizes = {
        ollama_native.choose_context_length([system, *turns[:count]], {}, reserve=ollama_native.REPLY_TOKENS)
        for count in range(1, 11)
    }
    assert sizes == {6144}


@pytest.mark.parametrize(("model", "effort", "show", "expected"), [
    ("deepseek-r1:8b", None, {}, 6144),
    ("deepseek-r1:8b", "none", {}, 4096),
    ("gemma3:latest", None, {}, 4096),
    ("some-model", None, {"capabilities": ["thinking"]}, 6144),
    ("deepseek-r1:8b", None, {"capabilities": ["completion"]}, 6144),
])
def test_models_that_think_get_room_for_it(model, effort, show, expected):
    payload = {"model": model, "messages": [{"role": "user", "content": "你好"}], "temperature": 1.0}
    if effort:
        payload["reasoning_effort"] = effort
    assert ollama_native.build_ollama_payload("http://x", payload, show)["options"]["num_ctx"] == expected


@pytest.mark.parametrize(("show", "expected"), [
    ({"model_info": {"llama.context_length": 2048}}, 2048),
    ({"parameters": "stop \"<x>\"\nnum_ctx                        32768"}, None),
    ({"parameters": "num_ctx 2048"}, 4096),
])
async def test_context_respects_the_model_and_its_own_settings(serve, show, expected):
    server = serve(FakeServer(show=show))
    await _reply()
    assert server.sent("/api/chat")[0]["options"].get("num_ctx") == expected


@pytest.mark.parametrize(("effort", "capabilities", "expected"), [
    (None, ["completion", "thinking"], None),
    ("none", ["completion", "thinking"], False),
    ("none", ["completion"], False),
    ("low", ["completion", "thinking"], "low"),
    ("low", ["completion"], None),
])
async def test_thinking_effort_reaches_ollama_only_where_it_is_accepted(serve, effort, capabilities, expected):
    server = serve(FakeServer(show={"capabilities": capabilities}))
    await _reply(effort=effort)
    [body] = server.sent("/api/chat")
    assert body.get("think") is expected if expected in (None, False) else body["think"] == expected


async def test_thinking_is_reported_but_not_shown(serve):
    serve(FakeServer())
    stages: list[str] = []
    token = bind_stream_progress_hook(stages.append)
    try:
        assert await _reply() == "你好"
    finally:
        reset_stream_progress_hook(token)
    assert stages == ["thinking"]


@pytest.mark.parametrize(("chunks", "error"), [
    ((*REPLY, {**DONE, "done_reason": "length"}), StreamTruncatedError),
    ((*REPLY, {"error": "out of memory"}), RuntimeError),
    (REPLY, StreamIncompleteError),
])
async def test_a_reply_that_does_not_finish_raises(serve, chunks, error):
    serve(FakeServer(chunks=chunks))
    with pytest.raises(error):
        await _reply()


async def test_missing_model_error_is_passed_on(serve):
    serve(FakeServer(chat_status=404))
    with pytest.raises(RuntimeError, match="404.*not found"):
        await _reply()


async def test_other_servers_keep_the_openai_endpoint_and_are_asked_once(serve):
    server = serve(FakeServer(version=None))
    assert [await _reply(), await _reply()] == ["openai", "openai"]
    assert [path for path, _ in server.requests] == ["/api/version", "/v1/chat/completions", "/v1/chat/completions"]


async def test_remote_addresses_are_never_probed(serve):
    server = serve(FakeServer())
    assert await _reply(base_url="https://8.8.8.8/v1") == "openai"
    assert [path for path, _ in server.requests] == ["/v1/chat/completions"]


async def test_too_little_memory_falls_back_to_the_default_context(serve):
    server = serve(FakeServer(low_memory=True))
    assert [await _reply(), await _reply()] == ["你好", "你好"]
    assert ["num_ctx" in body["options"] for body in server.sent("/api/chat")] == [True, False, False]


SCHEMA = {"type": "object", "properties": {"lines": {"type": "array"}}}


@pytest.mark.parametrize(("model", "effort", "show", "enforced"), [
    # Ollama 0.6.1 cannot turn thinking off, but it holds the thinking to the format, which skips it.
    ("deepseek-r1:8b", "none", {}, True),
    ("deepseek-r1:8b", "none", {"capabilities": ["completion"]}, True),
    ("deepseek-r1:8b", None, {}, False),
    ("deepseek-r1:8b", "low", {}, False),
    ("deepseek-r1:8b", "none", {"capabilities": ["thinking"]}, False),
    ("gemma3:latest", "none", {}, False),
])
def test_schema_turns_thinking_off_where_ollama_cannot(model, effort, show, enforced):
    payload = {"model": model, "messages": [], "temperature": 1.0, "reasoning_effort": effort}
    body = ollama_native.build_ollama_payload("http://x", payload, show, SCHEMA)
    assert body.get("format") == (SCHEMA if enforced else None)


async def test_reply_schema_goes_to_ollama_and_not_to_other_servers(serve):
    server = serve(FakeServer())
    await _reply(model="deepseek-r1:8b", effort="none", reply_schema=SCHEMA)
    assert server.sent("/api/chat")[0]["format"] == SCHEMA
    ollama_native.forget_probed_servers()
    server = serve(FakeServer(version=None))
    await _reply(model="deepseek-r1:8b", effort="none", reply_schema=SCHEMA)
    [body] = server.sent("/v1/chat/completions")
    assert not {"format", "reply_schema", "response_format"} & body.keys()


@pytest.mark.parametrize("accepts", [True, False])
async def test_pipeline_offers_the_schema_only_to_adapters_that_take_it(accepts):
    seen = {}

    class Adapter:
        accepts_reply_schema = accepts

        async def stream_chat(self, messages, **kwargs):
            seen.update(kwargs)
            yield "x"

    pipeline = LlmStreamPipeline(adapter=Adapter(), messages=[], model_name="m", reply_schema=SCHEMA)
    assert [token async for token in pipeline.stream_tokens()] == ["x"]
    assert seen.get("reply_schema") == (SCHEMA if accepts else None)


def test_schema_offers_what_the_contract_lists():
    menu = {
        "faces": ["微笑"], "poses": ["站立", "抱臂"], "look_faces": {"站立": ["微笑", "生气"], "抱臂": ["微笑", "冷淡"]},
        "blush": True, "scenes": ["w/park"],
    }
    line = render_lines_schema(menu)["properties"]["lines"]["items"]
    assert list(line["properties"]) == ["zh", "ja", "emotion", "act"]
    act = line["properties"]["act"]
    assert act["properties"]["face"]["enum"] == ["微笑", "生气", "冷淡"]
    assert act["properties"]["pose"]["enum"] == ["站立", "抱臂"]
    assert {"blush", "scene"} <= act["properties"].keys()
    assert act["required"] == ["face"]
    bare = render_lines_schema(None)["properties"]["lines"]["items"]["properties"]["act"]
    assert not {"face", "pose", "blush", "scene"} & bare["properties"].keys()
    assert bare["required"] == []
