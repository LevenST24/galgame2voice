"""Streamed replies from OpenAI-compatible and native Anthropic endpoints: completion, truncation and errors."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from galgame2voice.adapters.base import ChatMessage, extract_stream_token, parse_sse_lines
from galgame2voice.adapters.llm.anthropic_adapter import AnthropicAdapter
from galgame2voice.adapters.llm.openai_adapter import OpenAICompatibleLLMAdapter
from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.utils.error_diagnostics import WEBPAGE_ENDPOINT_ACTION_ZH

pytest_plugins = ["tests.test_stream_reply_lines"]

_ADAPTERS = {
    "openai": (OpenAICompatibleLLMAdapter, "galgame2voice.adapters.llm.openai_adapter.create_async_client"),
    "anthropic": (AnthropicAdapter, "galgame2voice.adapters.llm.anthropic_adapter.create_async_client"),
}


async def drive_stream_completion(
    coordinator_factory,
    monkeypatch,
    *,
    adapter_cls,
    client_patch: str,
    sse_body: str | None = None,
    response_factory=None,
    cancel_on_text: bool = False,
):
    """Install one mocked adapter, read ``coordinator.stream()`` until ``aclose``, and check the client.

    ``sse_body`` is one HTTP 200 ``text/event-stream`` payload and must be the only upstream call.
    ``response_factory`` replaces that payload for a non-SSE transport such as HTTP 500, which the adapter
    retries, so that path checks only that every response was closed.
    ``cancel_on_text`` sets the coordinator cancel event when the first ``text`` event arrives.
    """
    if (sse_body is None) == (response_factory is None):
        raise ValueError("pass exactly one of sse_body or response_factory")
    requests_log, clients_log, responses_log = [], [], []

    def handler(request):
        requests_log.append(request)
        if response_factory is not None:
            resp = response_factory(request)
        else:
            content = sse_body if len(requests_log) == 1 else ""
            resp = httpx.Response(200, text=content, headers={"Content-Type": "text/event-stream"})
        responses_log.append(resp)
        return resp

    def create_client(**kwargs):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
        clients_log.append(client)
        return client

    monkeypatch.setattr(client_patch, create_client)
    cancel = asyncio.Event() if cancel_on_text else None
    coordinator, _, database = coordinator_factory(**({"cancel_event": cancel} if cancel else {}))
    coordinator.adapter = adapter_cls(api_key="synthetic-key", base_url="https://synthetic.invalid/v1", allow_private=True)
    coordinator.messages = [ChatMessage(role="user", content="问题")]

    events = []
    stream = coordinator.stream()
    try:
        async for event in stream:
            events.append(event)
            if cancel is not None and event.get("event") == "text":
                cancel.set()
    finally:
        await stream.aclose()
    try:
        if sse_body is not None:
            assert len(requests_log) == 1, "Must never automatically retry after partial tokens yielded"
        assert all(resp.is_closed for resp in responses_log), "All HTTP stream responses must be closed"
    finally:
        for client in clients_log:
            if not client.is_closed:
                await client.aclose()
    return coordinator, database, events


def _sse(kind, text=None, finish=None, terminal=False):
    """One SSE body in the provider's own framing: text, then a finish/stop reason, then the end marker."""
    parts = []
    if kind == "openai":
        if text is not None:
            parts.append("data: " + json.dumps({"choices": [{"delta": {"content": text}}]}, ensure_ascii=False))
        if finish is not None:
            parts.append(f'data: {{"choices":[{{"delta":{{}},"finish_reason":"{finish}"}}]}}')
        if terminal:
            parts.append("data: [DONE]")
    else:
        if text is not None:
            parts.append("event: content_block_delta\ndata: " + json.dumps(
                {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}}, ensure_ascii=False))
        if finish is not None:
            parts.append(f'event: message_delta\ndata: {{"type":"message_delta","delta":{{"stop_reason":"{finish}"}}}}')
        if terminal:
            parts.append('event: message_stop\ndata: {"type":"message_stop"}')
    return "".join(p + "\n\n" for p in parts)


async def _run_stream(coordinator_factory, monkeypatch, kind="openai", **kwargs):
    adapter_cls, client_patch = _ADAPTERS[kind]
    coordinator, database, events = await drive_stream_completion(
        coordinator_factory, monkeypatch, adapter_cls=adapter_cls, client_patch=client_patch, **kwargs,
    )
    errors = [e for e in events if e.get("event") == "error"]
    dones = [e for e in events if e.get("event") == "done"]
    return coordinator, database, events, errors, dones


_PARTIAL = '{"chinese":"已经收到但未结束'
_COMPLETE = '{"chinese":"完整回答","japanese":"完全な回答"}'


async def _assert_partial_reply_saved(database):
    async with get_db(database) as conn:
        saved = await crud.get_recent_messages(conn, "lines")
    assert saved[-1].role == "assistant"
    assert "已经收到但未结束" in saved[-1].content_chinese
    assert saved[-1].reply_to_message_id == 1


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
async def test_stream_early_eof_without_terminal_signals(coordinator_factory, monkeypatch, kind):
    """Partial content that ends with no finish reason or end marker keeps the partial reply, is never retried
    (no duplicate billing), asks to retry, ends truncated and awards no favorability."""
    coordinator, database, events, errors, dones = await _run_stream(
        coordinator_factory, monkeypatch, kind, sse_body=_sse(kind, _PARTIAL),
    )
    assert len(errors) == 1, events
    assert any(word in errors[0]["data"]["error"] for word in ("未完整", "中断", "重试"))
    assert len(dones) == 1, events
    assert dones[0]["data"]["truncated"] is True
    assert "已经收到但未结束" in (dones[0]["data"]["chinese"] or "")
    coordinator.affection_service.handle_turn_affection.assert_not_called()
    await _assert_partial_reply_saved(database)


@pytest.mark.parametrize(("kind", "finish", "terminal"), [("openai", "length", False), ("anthropic", "max_tokens", True)])
async def test_stream_nonempty_length_truncation(coordinator_factory, monkeypatch, kind, finish, terminal):
    coordinator, database, events, errors, dones = await _run_stream(
        coordinator_factory, monkeypatch, kind, sse_body=_sse(kind, _PARTIAL, finish, terminal),
    )
    assert len(errors) == 1, events
    assert "长度" in errors[0]["data"]["error"]
    assert len(dones) == 1
    assert dones[0]["data"]["truncated"] is True
    coordinator.affection_service.handle_turn_affection.assert_not_called()
    await _assert_partial_reply_saved(database)


@pytest.mark.parametrize(("kind", "finish", "terminal"), [("openai", "length", False), ("anthropic", "max_tokens", True)])
async def test_stream_empty_length_keeps_original_diagnosis(coordinator_factory, monkeypatch, kind, finish, terminal):
    coordinator, _, _, errors, dones = await _run_stream(
        coordinator_factory, monkeypatch, kind, sse_body=_sse(kind, None, finish, terminal),
    )
    assert len(errors) == 1
    assert errors[0]["data"]["kind"] == "empty_reply"
    assert "生成长度用完" in errors[0]["data"]["error"]
    assert len(dones) == 0
    coordinator.affection_service.handle_turn_affection.assert_not_called()


@pytest.mark.parametrize(("kind", "text", "finish", "terminal", "chinese"), [
    pytest.param("openai", _COMPLETE, "stop", False, "完整回答", id="openai-stop-without-done"),
    pytest.param("openai", '{"chinese":"正常完成","japanese":"完了"}', None, True, "正常完成", id="openai-done"),
    pytest.param("anthropic", _COMPLETE, "end_turn", True, "完整回答", id="anthropic-end-turn-message-stop"),
    pytest.param("anthropic", _COMPLETE, "end_turn", False, "完整回答", id="anthropic-end-turn-only"),
    pytest.param("anthropic", _COMPLETE, "stop_sequence", True, "完整回答", id="anthropic-stop-sequence"),
])
async def test_stream_with_a_clean_end_succeeds(coordinator_factory, monkeypatch, kind, text, finish, terminal, chinese):
    coordinator, _, _, errors, dones = await _run_stream(
        coordinator_factory, monkeypatch, kind, sse_body=_sse(kind, text, finish, terminal),
    )
    assert errors == []
    assert len(dones) == 1
    assert dones[0]["data"]["truncated"] is False
    assert dones[0]["data"]["chinese"] == chinese
    coordinator.affection_service.handle_turn_affection.assert_called_once()


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
async def test_stream_client_cancellation_exits(coordinator_factory, monkeypatch, kind):
    coordinator, _, _, _, dones = await _run_stream(
        coordinator_factory, monkeypatch, kind, sse_body=_sse(kind, '{"chinese":"句一。句二。'), cancel_on_text=True,
    )
    assert len(dones) == 1
    assert dones[0]["data"]["truncated"] is True
    coordinator.affection_service.handle_turn_affection.assert_not_called()


async def test_openai_stream_explicit_provider_error_terminal_without_done(coordinator_factory, monkeypatch):
    coordinator, _, _, errors, dones = await _run_stream(
        coordinator_factory, monkeypatch, response_factory=lambda _request: httpx.Response(500, text="Internal Server Error"),
    )
    assert (len(errors), len(dones)) == (1, 0)
    coordinator.affection_service.handle_turn_affection.assert_not_called()


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
async def test_stream_chat_webpage_response_points_at_base_url(coordinator_factory, monkeypatch, kind):
    """接口地址填成网页时，发消息提示去改「接口地址」，不再说「无需修改配置，可直接重新发送」。"""
    def page(request):
        return httpx.Response(200, text="<!doctype html><html><body>Console</body></html>",
                              headers={"Content-Type": "text/html; charset=utf-8"}, request=request)

    _, _, _, errors, _ = await _run_stream(coordinator_factory, monkeypatch, kind, response_factory=page)
    errors = [e["data"] for e in errors]
    assert [(e["error_code"], e["action_zh"]) for e in errors] == [("INVALID_BASE_URL", WEBPAGE_ENDPOINT_ACTION_ZH)]
    assert "无需修改配置" not in errors[0]["error"]


@pytest.mark.parametrize(("sse_body", "expected_code", "expected_retryable"), [
    (
        'data: {"choices":[{"delta":{"content":"{\\"chinese\\":\\"半句"}}]}\n\n'
        'data: {"error":{"message":"Upstream rejected request","type":"rate_limit_error"}}\n\n',
        "RATE_LIMIT", True,
    ),
    ('data: {"error":{"message":"Upstream rejected request","code":429}}\n\n', "RATE_LIMIT", True),
    ('data: {"error":{"message":"Upstream rejected request","type":"insufficient_quota"}}\n\n', "QUOTA_EXCEEDED", False),
    (
        'data: {"error":{"message":"You exceeded your current quota, please check your plan and billing details."}}\n\n',
        "QUOTA_EXCEEDED", False,
    ),
])
async def test_openai_stream_sse_error_frame_preserves_rate_limit_and_quota_diagnosis(
    coordinator_factory, monkeypatch, sse_body, expected_code, expected_retryable,
):
    _, _, _, errors, _ = await _run_stream(coordinator_factory, monkeypatch, sse_body=sse_body)
    assert len(errors) == 1
    data = errors[0]["data"]
    assert (data["error_code"], data["diagnostic_code"], data["retryable"]) == (expected_code, expected_code, expected_retryable)
    assert "检查「接口地址」「API 密钥」与「模型名称」" not in data["error"]


async def test_anthropic_client_override_stream_error_chunk_raises():
    mock_resp = MagicMock(status_code=200, text=(
        'data: {"type": "content_block_delta", "delta": {"text": "Start"}}\n\n'
        'data: {"type": "error", "error": {"type": "rate_limit_error", "message": "Rate limited"}}\n\n'
    ))
    gen = AnthropicAdapter(api_key="test-key").stream_chat(
        messages=[ChatMessage(role="user", content="Hello")], client_override=AsyncMock(post=AsyncMock(return_value=mock_resp)),
    )
    assert await anext(gen) == "Start"
    with pytest.raises(RuntimeError, match="Anthropic stream error: .*rate_limit_error"):
        await anext(gen)


@pytest.mark.parametrize(("chunk", "token"), [
    ({"choices": [{"delta": {"content": "Hello"}}]}, "Hello"),
    ({"choices": [{"text": "World"}]}, "World"),
    ({"choices": [{"delta": {}}]}, None),
    ({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "AnthropicToken"}}, "AnthropicToken"),
    ({"type": "message_start"}, None),
    ({"error": None, "choices": [{"delta": {"content": "ValidContent"}}]}, "ValidContent"),
    ({"error": False, "choices": [{"delta": {"content": "StillValid"}}]}, "StillValid"),
])
def test_extract_stream_token(chunk, token):
    assert extract_stream_token(chunk) == token


def test_extract_stream_token_error_payload():
    with pytest.raises(RuntimeError, match="Rate limit exceeded"):
        extract_stream_token({"error": {"message": "Rate limit exceeded", "type": "rate_limit_error"}})


@pytest.mark.parametrize(("lines", "expected"), [
    pytest.param([": ping keepalive", 'data: {"choices": [{"delta": ', 'data: {"content": "Fragmented"}}]}', "",
                  ": another keepalive", 'data: {"choices": [{"delta": {"content": " Resolved"}}]}', "data: [DONE]"],
                 "Fragmented Resolved", id="fragmented_and_comments"),
    pytest.param(['data: {"choices": [{"delta": {"content": "Start "}}]}', "data: {corrupted json {[[[",
                  'data: {"choices": [{"delta": {"content": "End"}}]}', "data: [DONE]"],
                 "Start End", id="malformed_chunk_tolerance"),
    pytest.param(['data: {"choices": [', 'data: {"delta": ', 'data: {"content": "MultiFragmentTriplet"}}]}', "", "data: [DONE]"],
                 "MultiFragmentTriplet", id="multi_fragment_triplet"),
])
async def test_parse_sse_lines(lines, expected):
    async def line_gen():
        for line in lines:
            yield line

    assert "".join([t async for t in parse_sse_lines(line_gen())]) == expected


_OPENAI_CLIENT_PATCH = _ADAPTERS["openai"][1]
_ANTHROPIC_CLIENT_PATCH = _ADAPTERS["anthropic"][1]
_REPLY_TEXT = '{"chinese":"中转站一次性回复","japanese":"一度に返事"}'


def _json_200(body: str):
    def respond(request):
        return httpx.Response(200, text=body, headers={"Content-Type": "application/json"}, request=request)
    return respond


async def _drive_json_200(coordinator_factory, monkeypatch, kind: str, body: str):
    from galgame2voice.adapters.llm.anthropic_adapter import AnthropicAdapter

    coordinator, _, events = await drive_stream_completion(
        coordinator_factory,
        monkeypatch,
        adapter_cls=OpenAICompatibleLLMAdapter if kind == "openai" else AnthropicAdapter,
        client_patch=_OPENAI_CLIENT_PATCH if kind == "openai" else _ANTHROPIC_CLIENT_PATCH,
        response_factory=_json_200(body),
    )
    errors = [e["data"] for e in events if e.get("event") == "error"]
    dones = [e for e in events if e.get("event") == "done"]
    return coordinator, events, errors, dones


@pytest.mark.parametrize(("kind", "body"), [
    ("openai", '{"error":{"message":"无效的令牌 (request id: 2026120212)","type":"new_api_error","code":"invalid_api_key"}}'),
    ("anthropic", '{"type":"error","error":{"type":"authentication_error","message":"invalid x-api-key"}}'),
    ("openai", '[{"error":{"code":400,"message":"API key not valid.","status":"INVALID_ARGUMENT"}}]'),
    ("anthropic", '[{"type":"error","error":{"type":"authentication_error","message":"invalid x-api-key"}}]'),
], ids=["openai", "anthropic", "openai-array", "anthropic-array"])
async def test_relay_json_error_with_http_200_is_not_reported_as_a_dropped_stream(
    coordinator_factory, monkeypatch, kind, body,
):
    """中转站用 HTTP 200 + JSON 返回错误时，不能提示「连接意外中断，无需修改配置」。"""
    _, _, errors, dones = await _drive_json_200(coordinator_factory, monkeypatch, kind, body)
    assert len(errors) == 1
    assert errors[0]["diagnostic_code"] != "STREAM_INCOMPLETE"
    assert errors[0]["retryable"] is False
    assert "无需修改配置" not in errors[0]["action_zh"]
    assert not dones


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
async def test_json_200_transient_read_error_retries_before_yielding(monkeypatch, kind):
    """HTTP 200 application/json 响应在读正文时遇到瞬时网络错误，未输出前应按既有重试策略重试。"""
    from galgame2voice.adapters.llm.anthropic_adapter import AnthropicAdapter

    class _FailingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            raise httpx.RemoteProtocolError("Server disconnected while sending the json body")
            yield b""

    attempts = 0
    responses: list[httpx.Response] = []
    clients: list[httpx.AsyncClient] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            resp = httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                stream=_FailingStream(),
                request=request,
            )
        else:
            body = (
                json.dumps({"choices": [{"message": {"role": "assistant", "content": _REPLY_TEXT}, "finish_reason": "stop"}]})
                if kind == "openai"
                else json.dumps({"type": "message", "content": [{"type": "text", "text": _REPLY_TEXT}], "stop_reason": "end_turn"})
            )
            resp = httpx.Response(200, text=body, headers={"Content-Type": "application/json"}, request=request)
        responses.append(resp)
        return resp

    def create_client(**kwargs):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False)
        clients.append(client)
        return client

    monkeypatch.setattr(_OPENAI_CLIENT_PATCH if kind == "openai" else _ANTHROPIC_CLIENT_PATCH, create_client)
    adapter_cls = OpenAICompatibleLLMAdapter if kind == "openai" else AnthropicAdapter
    adapter = adapter_cls(
        api_key="synthetic-key",
        base_url="https://synthetic.invalid/v1",
        allow_private=True,
        max_retries=1,
        base_delay=0.0,
    )
    try:
        tokens = [t async for t in adapter.stream_chat([ChatMessage(role="user", content="hi")], model="fake")]
        assert "".join(tokens) == _REPLY_TEXT
        assert attempts == 2
        assert all(resp.is_closed for resp in responses)
    finally:
        for client in clients:
            if not client.is_closed:
                await client.aclose()


@pytest.mark.parametrize(("kind", "body"), [
    ("openai", json.dumps({
        "object": "chat.completion",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": _REPLY_TEXT}, "finish_reason": "stop"}],
    }, ensure_ascii=False)),
    ("anthropic", json.dumps({
        "type": "message", "role": "assistant",
        "content": [{"type": "text", "text": _REPLY_TEXT}], "stop_reason": "end_turn",
    }, ensure_ascii=False)),
], ids=["openai", "anthropic"])
async def test_relay_non_stream_reply_to_a_stream_request_is_shown(coordinator_factory, monkeypatch, kind, body):
    """中转站忽略 stream:true、直接返回完整 JSON 回复时，照常显示这段回复。"""
    coordinator, events, errors, dones = await _drive_json_200(coordinator_factory, monkeypatch, kind, body)
    assert errors == []
    assert len(dones) == 1
    assert "中转站一次性回复" in json.dumps(events, ensure_ascii=False)
    assert coordinator.adapter.last_finish_reason == ("stop" if kind == "openai" else "end_turn")


@pytest.mark.parametrize(("kind", "body"), [
    ("openai", 'data: {"choices":[{"delta":{"content":' + json.dumps(_REPLY_TEXT) + '},"finish_reason":"stop"}]}\n\n'
               'data: [DONE]\n\n'),
    ("anthropic", 'event: content_block_delta\n'
                  'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":'
                  + json.dumps(_REPLY_TEXT) + '}}\n\n'
                  'event: message_stop\ndata: {"type":"message_stop"}\n\n'),
], ids=["openai", "anthropic"])
async def test_sse_stream_labelled_as_json_is_still_read(coordinator_factory, monkeypatch, kind, body):
    """流式内容被标成 application/json 时，仍按流式解析，照常显示回复。"""
    _, events, errors, dones = await _drive_json_200(coordinator_factory, monkeypatch, kind, body)
    assert errors == []
    assert len(dones) == 1
    assert "中转站一次性回复" in json.dumps(events, ensure_ascii=False)


_MISTRAL_THINKING = "先在心里想一想"


def _mistral_thinking_part(text: str) -> dict:
    return {"type": "thinking", "thinking": [{"type": "text", "text": text}]}


@pytest.mark.parametrize("body", [
    pytest.param(
        "".join(
            "data: " + json.dumps({"choices": [{"index": 0, "delta": delta, "finish_reason": None}]}, ensure_ascii=False)
            + "\n\n"
            for delta in (
                {"role": "assistant", "content": [_mistral_thinking_part(_MISTRAL_THINKING)]},
                {"content": [_mistral_thinking_part("再确认一次")]},
                {"content": _REPLY_TEXT[:12]},
                {"content": [{"type": "text", "text": _REPLY_TEXT[12:]}]},
            )
        )
        + 'data: {"choices":[{"index":0,"delta":{"content":""},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
        id="stream",
    ),
    pytest.param(
        json.dumps({
            "object": "chat.completion",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": [
                _mistral_thinking_part(_MISTRAL_THINKING), {"type": "text", "text": _REPLY_TEXT},
            ]}}],
        }, ensure_ascii=False),
        id="json",
    ),
])
async def test_mistral_thinking_parts_stay_out_of_the_reply(coordinator_factory, monkeypatch, body):
    """Mistral 的 Magistral 推理模型把 content 发成分段列表，思考段不能变成台词，正文段照常显示。"""
    is_stream = body.startswith("data:")
    content_type = "text/event-stream" if is_stream else "application/json"

    def respond(request):
        return httpx.Response(200, text=body, headers={"Content-Type": content_type}, request=request)

    _, _, events, errors, dones = await _run_stream(coordinator_factory, monkeypatch, response_factory=respond)
    dumped = json.dumps(events, ensure_ascii=False)
    assert errors == []
    assert len(dones) == 1
    assert dones[0]["data"]["chinese"] == "中转站一次性回复"
    assert _MISTRAL_THINKING not in dumped and "'type'" not in dumped
    if is_stream:
        assert any(
            ev.get("event") == "progress" and ev.get("data", {}).get("stage") == "thinking"
            for ev in events
        )


def test_typed_thinking_part_helpers_handle_string_and_whitespace():
    from galgame2voice.adapters.base import _has_thinking_part, content_text

    assert content_text([{"type": "thinking", "thinking": "secret"}, {"type": "text", "text": "hello"}]) == "hello"
    assert content_text([{"type": "text", "text": None}]) == ""
    assert content_text([]) == ""
    assert _has_thinking_part([{"type": "thinking", "thinking": "step 1"}]) is True
    assert _has_thinking_part([{"type": "thinking", "thinking": "   "}]) is False
    assert _has_thinking_part([{"type": "thinking", "thinking": [{"type": "text", "text": "  "}]}]) is False
