"""How a provider's stream is read: complete, cut off, refused, empty or slow, and what is asked again."""

import email.utils
import json
from pathlib import Path
import re
import socket
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from galgame2voice.adapters import base
from galgame2voice.adapters.llm.anthropic_adapter import AnthropicAdapter
from galgame2voice.adapters.llm.openai_adapter import OpenAICompatibleLLMAdapter
from galgame2voice.database import crud
from galgame2voice.security import url_guard
from tests.llm_support import HI, PAGE, RELAY, REPLY, SSE, app, chat, only, save_active, slept, sse, upstream

KINDS = pytest.mark.parametrize("kind", ["openai", "anthropic"])
PROVIDER = {"openai": "custom", "anthropic": "anthropic"}
HALF = '{"lines":[{"zh":"你好呀","ja":"こんにちは"}],"rest":"'
LIMITED = httpx.Response(429, text='{"error":{"type":"rate_limit_error","message":"slow down"}}')


def _adapter(kind, base_url=RELAY, **kwargs):
    cls = OpenAICompatibleLLMAdapter if kind == "openai" else AnthropicAdapter
    return cls(api_key="sk-synthetic-key-123456", base_url=base_url, **kwargs)


async def _read(kind, base_url=RELAY, *, max_retries=3, **kwargs):
    tokens = _adapter(kind, base_url, **kwargs).stream_chat(HI, model="m", max_retries=max_retries)
    return "".join([token async for token in tokens])


def _wait(seconds, body=LIMITED.text):
    return httpx.Response(429, text=body, headers={"retry-after": str(seconds)})


# --- What the player gets from one answer of the provider ----------------------------------------------------------

def _json(body):
    return httpx.Response(200, text=body, headers={"content-type": "application/json"})


def _event(data):
    return httpx.Response(200, text=f"data: {data}\n\n", headers=SSE)


@pytest.mark.parametrize(("kind", "answer"), [
    ("openai", sse("openai", REPLY[:20], REPLY[20:], finish="stop", end=False)),
    ("openai", sse("openai", REPLY)),
    ("anthropic", sse("anthropic", REPLY[:20], REPLY[20:], finish="end_turn", end=False)),
    ("anthropic", sse("anthropic", REPLY)),
    # Some relays ignore stream:true and send one JSON body, others label the stream as JSON.
    ("openai", _json(json.dumps({"choices": [{"message": {"content": REPLY}, "finish_reason": "stop"}]}))),
    ("anthropic", _json(json.dumps({"content": [{"type": "text", "text": REPLY}], "stop_reason": "end_turn"}))),
    ("openai", _json(sse("openai", REPLY).text)),
])
async def test_a_finished_answer_is_a_full_reply(app, upstream, kind, answer):
    await save_active(app, PROVIDER[kind], custom_headers={"X-Org": "org-1"})
    upstream.answer(answer)
    events = await chat(app)
    assert upstream.requests[0].headers["X-Org"] == "org-1"
    [done] = only(events, "done")
    assert (done["truncated"], done["chinese"], done["japanese"]) == (False, "你好呀", "こんにちは")
    assert only(events, "error") == []


@pytest.mark.parametrize(("kind", "chunks", "expected"), [
    # OpenAI, Qwen and Gemini: a last chunk without choices. DeepSeek: with the finish reason, its own cache field.
    ("openai", [{"choices": [], "usage": {"prompt_tokens": 1200, "completion_tokens": 40,
                                          "prompt_tokens_details": {"cached_tokens": 1024}}}], (1200, 40, 1024, 1)),
    ("openai", [{"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": {
        "prompt_tokens": 900, "completion_tokens": 30, "prompt_cache_hit_tokens": 0}}], (900, 30, 0, 1)),
    # Kimi: inside the choice. SiliconFlow: a growing count with every chunk, without a word about a cache.
    ("openai", [{"choices": [{"delta": {}, "finish_reason": "stop", "usage": {
        "prompt_tokens": 500, "completion_tokens": 20, "cached_tokens": 256}}]}], (500, 20, 256, 1)),
    ("openai", [{"choices": [], "usage": {"prompt_tokens": 500, "completion_tokens": n}} for n in (1, 9)], (500, 9, None, 1)),
    # Claude: the prompt at the start, without its cached part, and the reply at the end.
    ("anthropic", [{"type": "message_start", "message": {"usage": {
        "input_tokens": 50, "cache_read_input_tokens": 800, "cache_creation_input_tokens": 100, "output_tokens": 1}}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 33}}], (950, 33, 800, 1)),
    ("openai", [{"choices": [], "usage": None}, {"choices": [], "usage": {"prompt_tokens": "many"}}], (None, None, None, 0)),
])
async def test_the_tokens_a_provider_reports_are_what_is_counted(app, upstream, monkeypatch, kind, chunks, expected):
    monkeypatch.setattr(crud, "insert_token_metric", saved := AsyncMock())
    await save_active(app, PROVIDER[kind])
    body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
    reply = sse(kind, REPLY)
    if kind == "anthropic":  # message_start comes before the text
        first, rest = body.split("\n\n", 1)
        text = first + "\n\n" + reply.text.replace("event: message_stop", rest + "event: message_stop")
    else:
        text = reply.text.replace("data: [DONE]", body + "data: [DONE]")
    upstream.answer(httpx.Response(200, text=text, headers=SSE))
    only(await chat(app), "done")
    kept = saved.await_args.kwargs
    row = tuple(kept[name] for name in ("prompt_tokens", "completion_tokens", "cached_tokens", "usage_reported"))
    if expected[0] is None:
        assert row[0] > 0 and row[1] > 0 and row[2:] == (None, 0), "estimated instead"
    else:
        assert row == expected


@pytest.mark.parametrize(("kind", "finish", "end", "code"), [
    ("openai", None, False, "STREAM_INCOMPLETE"),
    ("anthropic", None, False, "STREAM_INCOMPLETE"),
    ("openai", "insufficient_system_resource", True, "STREAM_INCOMPLETE"),
    ("openai", "length", True, "STREAM_TRUNCATED_ON_LENGTH"),
    ("anthropic", "max_tokens", True, "STREAM_TRUNCATED_ON_LENGTH"),
    ("openai", "content_filter", True, "STREAM_TRUNCATED_CONTENT_FILTERED"),
    ("anthropic", "refusal", True, "STREAM_TRUNCATED_CONTENT_FILTERED"),
])
async def test_a_cut_reply_is_kept_marked_and_never_asked_twice(app, upstream, kind, finish, end, code):
    await save_active(app, PROVIDER[kind])
    upstream.answer(sse(kind, HALF, finish=finish, end=end))
    events = await chat(app)
    [error], [done] = only(events, "error"), only(events, "done")
    assert (error["diagnostic_code"], error["retryable"]) == (code, code == "STREAM_INCOMPLETE")
    assert (done["truncated"], done["chinese"]) == (True, "你好呀")
    assert done.get("affection") is None, "a cut reply earns no affection"
    assert len(upstream.requests) == 1
    history = (await app.get("/api/chat/history?session_id=s")).json()["messages"]
    assert history[-1]["role"] == "assistant" and "你好呀" in history[-1]["content_chinese"]


@pytest.mark.parametrize(("kind", "answer", "code"), [
    ("openai", sse("openai", finish="length"), "EMPTY_REPLY_LENGTH_LIMIT"),
    ("anthropic", sse("anthropic", finish="max_tokens"), "EMPTY_REPLY_LENGTH_LIMIT"),
    ("openai", sse("openai", finish="content_filter"), "EMPTY_REPLY_CONTENT_FILTERED"),
    ("openai", sse("openai", '{"lines":[]}'), "EMPTY_REPLY"),
    ("openai", PAGE, "INVALID_BASE_URL"),
    ("anthropic", PAGE, "INVALID_BASE_URL"),
    # Relays answer HTTP 200 with an error, as plain JSON or inside the stream.
    ("openai", _json('{"error":{"message":"无效的令牌","code":"invalid_api_key"}}'), "PROVIDER_ERROR"),
    ("openai", _json('[{"error":{"code":400,"message":"model not found"}}]'), "MODEL_NOT_FOUND"),
    ("anthropic", _json('{"type":"error","error":{"type":"authentication_error"}}'), "AUTH_INVALID_KEY"),
    ("anthropic", _json('[{"error":{"message":"invalid x-api-key"}}]'), "PROVIDER_ERROR"),
    ("openai", _event('{"error":{"message":"rejected","type":"rate_limit_error"}}'), "RATE_LIMIT"),
    ("openai", _event('{"error":{"message":"rejected","code":"insufficient_quota"}}'), "QUOTA_EXCEEDED"),
    ("openai", _event('{"error":"model not found"}'), "MODEL_NOT_FOUND"),
    ("anthropic", _event('{"type":"error","error":{"type":"overloaded_error"}}'), "SERVER_OVERLOADED"),
])
async def test_an_answer_without_a_reply_says_why(app, upstream, kind, answer, code):
    await save_active(app, PROVIDER[kind])
    upstream.answer(answer)
    events = await chat(app)
    [error] = only(events, "error")
    assert (error["diagnostic_code"], error.get("kind") == "empty_reply") == (code, code.startswith("EMPTY"))
    hint = {"EMPTY_REPLY_LENGTH_LIMIT": "思考强度", "EMPTY_REPLY": "重新发送"}.get(code, "")
    assert hint in error["action_zh"] and "无需修改配置，可直接" not in error["error"]
    assert only(events, "done") == []


THOUGHT = "先想很久"


@pytest.mark.parametrize("chunk", [
    {"choices": [{"delta": {"reasoning_content": THOUGHT, "content": None}}]},
    {"choices": [{"delta": {"reasoning": THOUGHT}}]},
    {"choices": [{"delta": {"content": [{"type": "thinking", "thinking": [{"type": "text", "text": THOUGHT}]}]}}]},
    {"choices": [{"delta": {"content": [{"type": "thinking", "thinking": THOUGHT}]}}]},
    {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": THOUGHT}},
])
async def test_thinking_shows_as_progress_and_stays_out_of_the_reply(app, upstream, chunk):
    await save_active(app)
    parts = [{"type": "text", "text": REPLY}, {"type": "text", "text": None}]
    body = f"data: {json.dumps(chunk)}\n\n" + sse("openai", parts).text
    upstream.answer(httpx.Response(200, text=body, headers=SSE))
    events = await chat(app)
    assert {"stage": "thinking"} in only(events, "progress")
    assert only(events, "done")[0]["chinese"] == "你好呀"
    assert THOUGHT not in json.dumps(events, ensure_ascii=False)


@pytest.mark.parametrize(("body", "expected"), [
    (': ping\n\nevent: x\ndata: {"choices":[\ndata: {"delta":\ndata: {"content":"断开"}}]}\n\n'
     'data:{"choices":[{"text":"旧式"}],"error":null}\r\n\r\ndata: [DONE]\n\ndata: {"choices":[{"text":"多余"}]}\n\n',
     "断开旧式"),
    ('data: {"choices":[{"delta":{"content":"前"}}]}\n\ndata: {broken [[[\n'
     'data: {"choices":[{"delta":{"content":"后"},"finish_reason":"stop"}]}', "前后"),
    ('data: {"choices":[{"delta":\nid: 3\n{"content":"续行"}}]}\n\ndata: {"choices":[]}\n\ndata:\n\ndata: [DONE]',
     "续行"),
])
async def test_split_broken_and_commented_stream_lines_are_read(upstream, body, expected):
    upstream.answer(httpx.Response(200, text=body, headers=SSE))
    assert await _read("openai") == expected


# --- What is asked again, and when the player is told instead ------------------------------------------------------

@KINDS
async def test_a_busy_provider_is_asked_again_after_the_wait_it_names(app, upstream, slept, kind):
    await save_active(app, PROVIDER[kind])
    upstream.answer(_wait(2), httpx.Response(529, text="overloaded"), httpx.ReadError("lost"), sse(kind, REPLY))
    events = await chat(app)
    assert only(events, "done")[0]["chinese"] == "你好呀"
    assert {"stage": "retrying"} in only(events, "progress")
    assert len(upstream.requests) == 4
    assert [2 <= slept[0] < 3, 2 <= slept[1] < 3, 4 <= slept[2] < 5] == [True] * 3
    assert all(response.is_closed for response in upstream.responses)


@KINDS
async def test_a_wait_the_page_would_not_outlast_is_told_at_once(app, upstream, slept, kind):
    await save_active(app, PROVIDER[kind])
    source = (Path(__file__).resolve().parents[1] / "frontend/src/ai.js").read_text(encoding="utf-8")
    page_waits_s = int(re.search(r"idleTimeoutMs = (\d+)", source).group(1)) / 1000
    assert base.STREAM_READ_TIMEOUT_S < page_waits_s - 5
    upstream.answer(_wait(60))
    [error] = only(await chat(app), "error")
    assert "约 60 秒后重试" in error["error"] and error["retryable"] is True
    assert (len(upstream.requests), slept) == (1, [])
    # Many short waits must not add up past the page's patience either.
    upstream.answer(_wait(19))
    with pytest.raises(RuntimeError, match="429"):
        await _read(kind, max_retries=10)
    assert len(upstream.requests) == 6 and sum(slept) < page_waits_s


@pytest.mark.parametrize(("status", "body", "requests"), [
    (401, "bad key", 1), (404, "no such page", 1),
    (429, '{"error":{"code":"1113","message":"余额不足或无可用资源包,请充值。"}}', 1),
    (429, '{"error":{"message":"You exceeded your current quota","code":"insufficient_quota"}}', 1),
    # DashScope's tokens-per-minute limit is worded as a quota but passes by itself.
    (429, '{"error":{"message":"Allocated quota exceeded, please increase your quota limit.",'
          '"code":"insufficient_quota"}}', 4),
    (429, "You exceeded your current quota: generate_content_free_tier_requests", 4),
    (500, "Internal Server Error", 4),
])
async def test_only_passing_faults_are_asked_again(upstream, status, body, requests):
    upstream.answer(httpx.Response(status, text=body))
    with pytest.raises((RuntimeError, ValueError), match=str(status)):
        await _read("openai")
    assert len(upstream.requests) == requests


async def test_gemini_waits_as_long_as_its_error_text_says(upstream, slept):
    for body in ('Please retry in 3.5s.', '{"retryDelay": "3.5s"}'):
        upstream.answer(httpx.Response(429, text=body), sse("openai", "好"))
        assert await _read("openai") == "好"
        assert 3.5 < slept.pop() < 4


def test_retry_after_may_be_a_date():
    later = email.utils.formatdate(time.time() + 120, usegmt=True)
    assert 110 < base.parse_retry_after({"Retry-After": later}) < 130
    assert base.parse_retry_after({"retry-after": "soon"}) is None and base.parse_retry_after({}) is None
    assert base.calculate_backoff_delay(20, 10.0, 120.0) == 60.0
    assert 10 < base.calculate_backoff_delay(20) < 11


@KINDS
@pytest.mark.parametrize("started", [True, False])
async def test_a_dropped_line_is_asked_again_only_before_the_first_word(monkeypatch, upstream, kind, started):
    class Dropped(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield sse(kind, "前半", end=False).content if started else b""
            raise httpx.ReadError("connection reset")

    answers = [httpx.Response(200, headers=SSE, stream=Dropped()), sse(kind, "全部")]
    transport = httpx.MockTransport(lambda _request: answers.pop(0))
    module = type(_adapter(kind)).__module__
    monkeypatch.setattr(f"{module}.create_async_client", lambda **_: httpx.AsyncClient(transport=transport))
    tokens = _adapter(kind).stream_chat(HI, model="m", max_retries=3)
    if started:
        assert await anext(tokens) == "前半"
        with pytest.raises(RuntimeError, match="connection reset"):
            await anext(tokens)
    else:
        assert [token async for token in tokens] == ["全部"]
    assert len(answers) == (1 if started else 0), "a second request would pay for the same reply twice"


@KINDS
async def test_stopping_a_reply_closes_the_line_to_the_provider(upstream, kind):
    upstream.answer(sse(kind, "一", "二"))
    tokens = _adapter(kind).stream_chat(HI, model="m")
    assert await anext(tokens) == "一"
    await tokens.aclose()
    assert upstream.responses[0].is_closed


@KINDS
@pytest.mark.parametrize("mode", ["blocked", "allowed", "public"])
async def test_the_address_is_checked_again_before_every_retry(monkeypatch, upstream, kind, mode):
    addresses, resolved = ["1.1.1.1", "127.0.0.1" if mode == "blocked" else "1.1.1.1"], []

    def resolve(host, port, **_kwargs):
        resolved.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (addresses[len(resolved) - 1], port))]

    url_guard.clear_dns_cache()
    monkeypatch.setattr(url_guard.socket, "getaddrinfo", resolve)
    upstream.answer(httpx.ConnectError("lost"), sse(kind, "好"))
    reading = _read(kind, "https://rebinding.invalidhost/v1", allow_private=mode == "allowed")
    if mode == "blocked":
        with pytest.raises(PermissionError, match="SSRF"):
            await reading
    else:
        assert await reading == "好"
    url_guard.clear_dns_cache()
    assert len(upstream.requests) == (1 if mode == "blocked" else 2), "nothing is sent to a private address"
    assert len(resolved) == (0 if mode == "allowed" else 2)
