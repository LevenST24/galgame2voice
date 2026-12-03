"""Alibaba Cloud Model Studio (百炼, Qwen) quota errors that are not an empty balance."""

import json

import httpx
import pytest

from galgame2voice.adapters.base import ChatMessage, extract_stream_token
from galgame2voice.adapters.llm import openai_adapter
from galgame2voice.security import url_guard
from galgame2voice.utils.error_diagnostics import chat_error_payload, is_out_of_balance


def _body(message, code):
    return json.dumps(
        {"error": {"message": message, "type": code, "param": None, "code": code}, "request_id": "r-1"},
        ensure_ascii=False,
    )


FREE_TIER_ONLY = _body(
    "The free tier of the model has been exhausted. If you wish to continue access the model on a paid basis, "
    'please disable the "use free tier only" mode in the management console.',
    "AllocationQuota.FreeTierOnly",
)
FREE_ALLOCATED = _body("Free allocated quota exceeded.", "insufficient_quota")
TOKENS_PER_MINUTE = _body("Allocated quota exceeded, please increase your quota limit.", "insufficient_quota")


def _payload(message, provider_id):
    return chat_error_payload(RuntimeError(message), provider_id=provider_id, api_key_configured=True)


@pytest.mark.parametrize("provider_id", ["qwen", "custom"])
def test_free_tier_only_says_the_free_quota_ran_out_not_access_denied(provider_id):
    payload = _payload(f"API returned status 403: {FREE_TIER_ONLY}", provider_id)
    assert payload["diagnostic_code"] == "QWEN_FREE_TIER_EXHAUSTED"
    assert payload["retryable"] is False
    assert "免费额度用完即停" in payload["error"]
    assert "换用其他模型" in payload["error"]
    assert "网络" not in payload["error"]


@pytest.mark.parametrize("provider_id", ["qwen", "custom"])
def test_a_model_with_no_paid_option_left_says_switch_model(provider_id):
    payload = _payload(f"Rate limit exceeded (429): {FREE_ALLOCATED}", provider_id)
    assert payload["diagnostic_code"] == "QWEN_FREE_TIER_EXHAUSTED"
    assert "换用其他模型" in payload["error"]


@pytest.mark.parametrize("provider_id", ["qwen", "custom"])
def test_the_tokens_per_minute_limit_says_wait_not_top_up(provider_id):
    payload = _payload(f"Rate limit exceeded (429): {TOKENS_PER_MINUTE}", provider_id)
    assert payload["diagnostic_code"] == "QWEN_RATE_LIMIT"
    assert payload["retryable"] is True
    assert "充值" not in payload["error"]
    assert "一分钟" in payload["error"]


def test_arrearage_still_says_top_up():
    body = _body("Access denied, please make sure your account is in good standing.", "Arrearage")
    payload = _payload(f"API returned status 400: {body}", "qwen")
    assert payload["diagnostic_code"] == "QUOTA_EXCEEDED"


@pytest.mark.parametrize(
    ("body_json", "expected_code", "expected_retryable"),
    [
        (FREE_ALLOCATED, "QWEN_FREE_TIER_EXHAUSTED", False),
        (TOKENS_PER_MINUTE, "QWEN_RATE_LIMIT", True),
    ],
)
def test_in_stream_sse_error_frames_keep_qwen_diagnosis(body_json, expected_code, expected_retryable):
    with pytest.raises(RuntimeError) as raised:
        extract_stream_token(json.loads(body_json))
    payload = chat_error_payload(raised.value, provider_id="qwen", api_key_configured=True)
    assert payload["diagnostic_code"] == expected_code
    assert payload["retryable"] is expected_retryable


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "expected_calls", "expected_out_of_balance"),
    [
        (TOKENS_PER_MINUTE, 4, False),
        (FREE_ALLOCATED, 1, True),
    ],
)
async def test_qwen_429_retry_policy_distinguishes_tpm_from_exhausted_free_quota(
    monkeypatch, body, expected_calls, expected_out_of_balance
):
    assert is_out_of_balance(body) is expected_out_of_balance

    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(429, text=body, request=request)

    async def allow(*args, **kwargs):
        return None

    async def no_wait(*args, **kwargs):
        return None

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(url_guard, "assert_llm_url_safe", allow)
    monkeypatch.setattr(openai_adapter, "get_shared_async_client", lambda factory=None: client)
    monkeypatch.setattr(openai_adapter.asyncio, "sleep", no_wait)
    adapter = openai_adapter.OpenAICompatibleLLMAdapter(
        api_key="sk-test",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
    )
    try:
        with pytest.raises(RuntimeError):
            async for _ in adapter.stream_chat([ChatMessage(role="user", content="你好")], model="qwen-max-latest"):
                pass
    finally:
        await client.aclose()
    assert len(calls) == expected_calls
