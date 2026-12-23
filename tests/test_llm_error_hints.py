"""Provider and network failures become a Chinese hint that says what the player can do."""

import http.client
import json
from pathlib import Path
import re

import httpx
import pytest

from galgame2voice.utils.error_diagnostics import ConfigurationSelectionError, chat_error_payload, diagnose_llm_error
from tests.llm_support import app, chat, only, save_active, slept, upstream

RETRYABLE = {
    "RATE_LIMIT", "QWEN_RATE_LIMIT", "OPENAI_RATE_LIMIT", "ANTHROPIC_RATE_LIMIT", "GEMINI_RATE_LIMIT",
    "SERVER_OVERLOADED", "BAD_GATEWAY", "NETWORK_TIMEOUT", "CONNECTION_RESET", "NETWORK_CONNECTION_FAILED",
}
# Gemini words its per-minute and per-day limits like an empty account.
GEMINI_LIMIT = "RESOURCE_EXHAUSTED: You exceeded your current quota, please check your plan and billing details."
GEMINI_PER_DAY = f'{GEMINI_LIMIT} "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"'
CLOUDFLARE_524 = "<!DOCTYPE html><html><head><title>524 A timeout occurred</title></head><body>x</body></html>"


@pytest.mark.parametrize(("provider", "status", "error", "code", "hint"), [
    # The key.
    ("anthropic", 401, '{"type":"authentication_error"}', "ANTHROPIC_AUTH_FAILED", "console.anthropic.com"),
    ("xai", 400, "Incorrect API key provided.", "XAI_AUTH_FAILED", "console.x.ai"),
    ("custom", 401, "https://api.x.ai/v1: Unauthorized", "XAI_AUTH_FAILED", "console.x.ai"),
    ("custom", 401, "Unauthorized", "AUTH_FAILED", "API Key"),
    ("gemini", 400, "API key not valid. Please pass a valid API key.", "GEMINI_KEY_INVALID", "aistudio.google.com"),
    ("custom", None, UnicodeEncodeError("ascii", "Bearer 密钥", 7, 9, "ordinal not in range"),
     "AUTH_INVALID_KEY", "删掉密钥里的中文"),
    # What the account or the place may not do.
    ("gemini", 403, "Generative Language API has not been used in project 1", "GEMINI_PERMISSION_DENIED", "Cloud"),
    ("gemini", 403, "User location is not supported for the API use.", "GEMINI_REGION_RESTRICTED", "代理"),
    ("xai", 403, "nope", "XAI_FORBIDDEN", "代理节点"),
    # Money and quota.
    ("anthropic", 400, "Your credit balance is too low to access the Anthropic API.", "QUOTA_EXCEEDED", "充值"),
    ("qwen", 400, '{"code":"Arrearage","message":"Access denied"}', "QUOTA_EXCEEDED", "充值"),
    ("siliconflow", 403, "Sorry, your account balance is insufficient", "QUOTA_EXCEEDED", "充值"),
    ("glm", 429, '{"code":"1113","message":"余额不足或无可用资源包,请充值。"}', "QUOTA_EXCEEDED", "充值"),
    ("openai", 429, "You exceeded your current quota", "OPENAI_QUOTA_EXCEEDED", "充值"),
    ("xai", 429, "Rate limit exceeded for API key", "XAI_QUOTA_EXCEEDED", "充值积分"),
    ("qwen", 403, "AllocationQuota.FreeTierOnly", "QWEN_FREE_TIER_EXHAUSTED", "换用其他模型"),
    ("custom", 429, "Free allocated quota exceeded.", "QWEN_FREE_TIER_EXHAUSTED", "免费额度用完即停"),
    # Limits that pass by themselves do not ask for money.
    ("qwen", 429, "Allocated quota exceeded, please increase your quota limit.", "QWEN_RATE_LIMIT", "一分钟"),
    ("gemini", 429, f"{GEMINI_LIMIT} Please retry in 41.29s.", "GEMINI_RATE_LIMIT", "约 42 秒后重试"),
    ("custom", 429, f'{GEMINI_LIMIT} "retryDelay": "17s"', "GEMINI_RATE_LIMIT", "约 17 秒后重试"),
    ("custom", 429, GEMINI_PER_DAY, "GEMINI_DAILY_LIMIT", "换用其他模型"),
    ("openai", 429, "Rate limit on TPM: Limit 30000, Used 28401, Requested 2100", "OPENAI_RATE_LIMIT", "最大生成长度"),
    ("anthropic", None, "rate_limit_error", "ANTHROPIC_RATE_LIMIT", "限额"),
    ("custom", None, "Too Many Requests", "RATE_LIMIT", "最大生成长度"),
    # The request does not fit the model.
    ("openai", 400, "Invalid parameter 'reasoning_effort' is not supported", "PARAMETER_NOT_SUPPORTED", "思考强度"),
    ("custom", 400, "max_tokens is too large: 32768.", "MAX_TOKENS_TOO_LARGE", "「最大生成长度」调小"),
    ("custom", 500, "This model's maximum context length is 8192 tokens.", "CONTEXT_LENGTH_EXCEEDED", "新建会话"),
    ("anthropic", 400, "prompt is too long: 10053 tokens > 8192", "CONTEXT_LENGTH_EXCEEDED", "携带上下文条数"),
    ("deepseek", 400, "超出模型上下文限制", "CONTEXT_LENGTH_EXCEEDED", "上下文"),
    ("deepseek", 400, "Content Exists Risk", "CONTENT_FILTERED", "换个说法"),
    ("deepseek", 400, "Model Not Exist req_10054", "MODEL_NOT_FOUND", "模型名称"),
    ("custom", 503, "当前分组下对于模型 x 无可用渠道", "MODEL_NOT_FOUND", "模型名称"),
    ("custom", 500, "upstream returned (404) Not Found", "ENDPOINT_NOT_FOUND", "接口地址"),
    # The provider's own trouble.
    ("anthropic", 529, "Overloaded", "SERVER_OVERLOADED", "无需修改配置"),
    ("openai", 500, "The server had an error", "SERVER_OVERLOADED", "无需修改配置"),
    ("deepseek", None, CLOUDFLARE_524, "NETWORK_TIMEOUT", "思考强度"),
    ("custom", 504, "origin returned error 524 after waiting", "NETWORK_TIMEOUT", "网关"),
    # An ordinary 400 blames neither the key nor the network.
    ("xai", 400, 'Unknown key "temperature"', "PROVIDER_ERROR", "接口地址"),
    ("gemini", 400, 'Invalid JSON: missing key "contents"', "PROVIDER_ERROR", "接口地址"),
    ("openai", 400, "Upstream validation error 10054: ReadError policy invalid", "PROVIDER_ERROR", "接口地址"),
    # The network between here and the provider.
    ("openai", None, httpx.ConnectTimeout("timed out"), "NETWORK_TIMEOUT", "代理"),
    ("custom", None, "ReadTimeout: http://127.0.0.1:11434/v1", "NETWORK_TIMEOUT", "显存"),
    ("openai", None, httpx.ProxyError("407 Proxy Authentication Required"), "NETWORK_CONNECTION_FAILED", "代理软件"),
    ("openai", None, httpx.ConnectError("TLS handshake failed"), "NETWORK_CONNECTION_FAILED", "系统代理"),
    ("openai", None, httpx.ConnectError("getaddrinfo failed"), "DNS_ERROR", "网址拼写"),
    ("custom", None, httpx.ConnectError("[WinError 10061] refused"), "CONNECTION_REFUSED", "反向代理"),
    ("custom", None, "Connection refused: http://localhost:1234/v1", "CONNECTION_REFUSED", "Ollama"),
    ("openai", None, ConnectionResetError(10054, "远程主机强迫关闭了一个现有的连接。"), "CONNECTION_RESET", "重新发送"),
    ("openai", None, http.client.IncompleteRead(b"part", 256), "CONNECTION_RESET", "重新发送"),
    ("openai", None, "peer closed connection without sending complete body", "CONNECTION_RESET", "重新发送"),
])
def test_an_error_becomes_the_right_hint(provider, status, error, code, hint):
    if status is not None:
        error = RuntimeError(f"API returned status {status}: {error}")
    payload = chat_error_payload(error, provider_id=provider, api_key_configured=True)
    assert (payload["error_code"], payload["status_code"] is None) == (code, code == "AUTH_INVALID_KEY")
    assert hint in payload["action_zh"], payload["action_zh"]
    assert payload["retryable"] is (code in RETRYABLE)
    assert payload["error"] == f"{payload['summary_zh']}：{payload['action_zh']}"
    if "LIMIT" in code or code.startswith("PROVIDER"):
        assert "充值" not in payload["error"]
    # The provider's English and bare status codes stay in the log.
    assert not re.search(r"<html|not supported|Base URL|RPM/TPM|[（(]\d{3}[）)]", payload["error"])


@pytest.mark.parametrize(("error", "status"), [
    ("API returned status 502: request took 400 ms", 502),
    ("Client error '402' for url 'https://api.deepseek.com'", 402),
    ("status_code=404 message: gone", 404),
    ("Server error: [524] Gateway timeout", 524),
    ("<h1>503 Service Unavailable</h1>", 503),
    ("the relay said 403 and hung up", 403),
    (httpx.HTTPStatusError("x", request=httpx.Request("GET", "https://a.example.com"), response=httpx.Response(402)),
     402),
])
def test_the_status_is_found_in_the_error(error, status):
    assert diagnose_llm_error(error).status_code == status


@pytest.mark.parametrize(("raw", "kept"), [
    ("<html><head><title></title></head><body><h1>502 Bad Gateway</h1></body></html>", "502 Bad Gateway"),
    ('status 504: <html><script>var x="<title>no</title>";</script><title>Gateway &mdash; x</title></html>',
     "status 504: Gateway — x"),
    ("Invalid value for <model_name>: sk-abcdefghijklmnop", "Invalid value for <model_name>: sk-abc****mnop"),
])
def test_the_log_text_has_no_markup_and_no_key(raw, kept):
    assert diagnose_llm_error(raw_body=raw).raw_error == kept


@pytest.mark.parametrize("provider", ["gemini", "anthropic", "unlisted"])
async def test_a_missing_key_is_named_before_anything_is_sent(app, upstream, provider):
    await save_active(app, provider, api_key="")
    [error] = only(await chat(app), "error")
    name = {"gemini": "Google Gemini", "anthropic": "Anthropic Claude"}.get(provider, "尚未填写")
    assert error["error_code"] == "API_KEY_MISSING" and name in error["error"]
    assert "请到「设置中心 → 对话模型」填写 API 密钥，点「保存并启用此模型」后再试" in error["error"]
    tested = (await app.post("/api/providers/test", json={"id": provider})).json()
    assert (tested["success"], tested["error_code"], upstream.requests) == (False, "API_KEY_MISSING", [])
    refused = ValueError("Authentication error (401): bad")
    assert chat_error_payload(refused, provider, api_key_configured=False)["error_code"] == "API_KEY_MISSING"
    timeout = httpx.ReadTimeout("timed out checking the api key")
    assert chat_error_payload(timeout, provider, api_key_configured=False)["error_code"] == "NETWORK_TIMEOUT"


@pytest.mark.parametrize(("code", "message", "summary", "hint"), [
    ("provider_not_found", "x", "指定的模型服务配置不存在", "重新选择并启用"),
    ("picture_unsupported", "x", "当前的对话模型没有收下这张图片", "能看图的模型"),
    ("something_else", "角色不见了", "角色不见了", "检查对话模型"),
    ("something_else", "gone", "当前模型或角色配置不可用", "检查对话模型"),
])
def test_a_missing_choice_points_at_the_settings(code, message, summary, hint):
    payload = chat_error_payload(ConfigurationSelectionError(message, error_code=code))
    assert (payload["diagnostic_code"], payload["status_code"]) == (code.upper(), 404)
    assert payload["summary_zh"] == summary and hint in payload["action_zh"]


CONTRACT = Path(__file__).parent / "contracts/provider_diagnostics_v1.json"
SAMPLES = [s for s in json.loads(CONTRACT.read_text(encoding="utf-8"))["samples"] if s["kind"] == "upstream_http"]


@pytest.mark.parametrize("sample", SAMPLES, ids=[sample["id"] for sample in SAMPLES])
async def test_the_page_gets_the_fields_its_own_tests_expect(app, upstream, sample):
    expected = sample["expected"]
    upstream.answer(httpx.Response(sample["upstream_status"], text=sample["upstream_body"]))
    await save_active(app, sample["provider_id"], sample["base_url"])
    tested = (await app.post("/api/providers/test", json={"id": sample["provider_id"]})).json()
    [chatted] = only(await chat(app), "error")
    for payload in (tested, chatted):
        assert payload["error_code"] == expected["legacy_error_code"]
        for name in ("diagnostic_code", "retryable", "summary_zh", "action_zh"):
            assert payload[name] == expected[name]
