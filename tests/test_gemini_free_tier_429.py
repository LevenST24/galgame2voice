"""Gemini's free-tier per-minute 429 (RESOURCE_EXHAUSTED) is a short wait, not an empty balance."""

import json

import httpx
import pytest

from galgame2voice.adapters.base import ChatMessage
from galgame2voice.adapters.llm import openai_adapter
from galgame2voice.adapters.llm.gemini_adapter import GeminiLLMAdapter
from galgame2voice.security import url_guard
from galgame2voice.utils.error_diagnostics import chat_error_payload


def gemini_rpm_429(retry_in: str, retry_delay: str) -> str:
    """The body Gemini's OpenAI-compatible endpoint returns when the free tier's requests per minute run out."""
    return json.dumps([{"error": {
        "code": 429,
        "message": (
            "You exceeded your current quota, please check your plan and billing details. "
            "For more information on this error, head to: https://ai.google.dev/gemini-api/docs/rate-limits.\n"
            "* Quota exceeded for metric: generativelanguage.googleapis.com/generate_content_free_tier_requests, "
            f"limit: 10, model: gemini-2.5-flash\nPlease retry in {retry_in}."
        ),
        "status": "RESOURCE_EXHAUSTED",
        "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": retry_delay}],
    }}])


OPENAI_NO_QUOTA = (
    '{"error":{"message":"You exceeded your current quota, please check your plan and billing details.",'
    '"type":"insufficient_quota","code":"insufficient_quota"}}'
)
GLM_NO_BALANCE = '{"error":{"code":"1113","message":"余额不足或无可用资源包,请充值。"}}'
STREAM_OK = 'data: {"choices":[{"delta":{"content":"嗯"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'


@pytest.mark.parametrize("provider_id", ["gemini", "custom"])
def test_free_tier_rpm_429_names_the_wait_instead_of_top_up(provider_id):
    payload = chat_error_payload(
        RuntimeError(f"Rate limit exceeded (429): {gemini_rpm_429('41.29s', '41s')}"),
        provider_id=provider_id,
        api_key_configured=True,
    )
    assert payload["diagnostic_code"] == "GEMINI_RATE_LIMIT"
    assert payload["retryable"] is True
    assert "充值" not in payload["error"]
    assert "约 42 秒后重试" in payload["error"]


def test_free_tier_wait_falls_back_to_retry_delay():
    body = gemini_rpm_429("a moment", "17s")
    payload = chat_error_payload(RuntimeError(f"Rate limit exceeded (429): {body}"), provider_id="gemini")
    assert "约 17 秒后重试" in payload["error"]


@pytest.mark.parametrize(("body", "expected_wait"), [
    (
        '[{"error":{"code":429,"message":"Resource has been exhausted (e.g. check quota).","status":"RESOURCE_EXHAUSTED"}}]',
        "请稍候重试",
    ),
    (
        '{"error":{"code":429,"message":"You exceeded your current quota, please check your plan and billing details. '
        'For more information on this error, head to: https://ai.google.dev/gemini-api/docs/rate-limits.\\n'
        'Please retry in 25.4s.","status":"RESOURCE_EXHAUSTED"}}',
        "约 26 秒后重试",
    ),
])
def test_custom_provider_gemini_429_without_googleapis_host_stays_rate_limit(body, expected_wait):
    payload = chat_error_payload(
        RuntimeError(f"Rate limit exceeded (429): {body}"),
        provider_id="custom",
        api_key_configured=True,
    )
    assert payload["diagnostic_code"] == "GEMINI_RATE_LIMIT"
    assert payload["retryable"] is True
    assert "充值" not in payload["error"]
    assert expected_wait in payload["error"]


@pytest.mark.parametrize(("provider_id", "body"), [
    ("openai", OPENAI_NO_QUOTA),
    ("custom", OPENAI_NO_QUOTA),
    ("glm", GLM_NO_BALANCE),
])
def test_real_out_of_balance_429_stays_quota_exceeded(provider_id, body):
    payload = chat_error_payload(
        RuntimeError(f"Rate limit exceeded (429): {body}"), provider_id=provider_id, api_key_configured=True
    )
    assert payload["diagnostic_code"] == "QUOTA_EXCEEDED"


async def test_free_tier_429_is_retried_after_the_wait_gemini_names(monkeypatch):
    calls, slept = [], []

    def handle(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, text=gemini_rpm_429("3.5s", "3s"), request=request)
        return httpx.Response(200, text=STREAM_OK, headers={"content-type": "text/event-stream"}, request=request)

    async def allow(*args, **kwargs):
        return None

    async def fake_sleep(delay, *args, **kwargs):
        slept.append(delay)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(url_guard, "assert_llm_url_safe", allow)
    monkeypatch.setattr(openai_adapter, "get_shared_async_client", lambda factory=None, **k: client)
    monkeypatch.setattr(openai_adapter.asyncio, "sleep", fake_sleep)
    adapter = GeminiLLMAdapter(api_key="AIzaSy-test")
    try:
        reply = [t async for t in adapter.stream_chat([ChatMessage(role="user", content="你好")], model="gemini-2.5-flash")]
    finally:
        await client.aclose()

    assert "".join(reply) == "嗯"
    assert len(calls) == 2
    assert slept and slept[0] >= 3.5
