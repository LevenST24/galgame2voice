"""POST /api/providers/test: structured diagnostics, provider presets contract and connection probes."""

import json
from pathlib import Path
import re
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.adapters import registry
from galgame2voice.adapters.llm import openai_adapter
from galgame2voice.adapters.llm.anthropic_adapter import AnthropicAdapter
from galgame2voice.adapters.llm.openai_adapter import OpenAICompatibleLLMAdapter
from galgame2voice.adapters.llm.xai_adapter import XAILLMAdapter
from galgame2voice.adapters.registry import PROVIDER_PRESETS, list_provider_presets
from galgame2voice.database.session import init_db
from galgame2voice.main import create_app
from galgame2voice.utils.error_diagnostics import (
    EMPTY_REPLY_CONTENT_FILTERED,
    WEBPAGE_ENDPOINT_ACTION_ZH,
    ConfigurationSelectionError,
    EmptyReplyError,
    StreamIncompleteError,
    StreamTruncatedError,
    chat_error_payload,
    diagnose_llm_error,
)
from scripts.package_release import should_include

_CONTRACTS_DIR = Path(__file__).resolve().parent / "contracts"
_CJK_RE = re.compile(r"[一-鿿]")


@pytest.fixture
async def app_client(isolate_test_database):
    await init_db(isolate_test_database)
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as client:
        yield client


def _patch_upstream(monkeypatch, handler):
    """Send external httpx get/post calls to ``handler(method, url, kwargs)``; the app itself stays real."""
    for name in ("get", "post"):
        orig = getattr(httpx.AsyncClient, name)

        async def send(self_client, url, *args, _orig=orig, _method=name.upper(), **kwargs):
            url_str = str(url)
            if not url_str.startswith(("http://", "https://")) or url_str.startswith("http://127.0.0.1:8080"):
                return await _orig(self_client, url, *args, **kwargs)
            return await handler(_method, url_str, kwargs)

        monkeypatch.setattr(httpx.AsyncClient, name, send)


def _patch_upstream_response(monkeypatch, status_code: int, **response_kwargs):
    async def upstream(method, url, _kwargs):
        return httpx.Response(status_code, **response_kwargs, request=httpx.Request(method, url))

    _patch_upstream(monkeypatch, upstream)


def _patch_upstream_error(monkeypatch, exc_cls, message: str):
    async def upstream(method, url, _kwargs):
        raise exc_cls(message, request=httpx.Request(method, url))

    _patch_upstream(monkeypatch, upstream)


async def _post_provider_test(app_client, provider_id, api_key, base_url):
    return await app_client.post("/api/providers/test", json={"id": provider_id, "api_key": api_key, "base_url": base_url})


async def test_provider_test_402_insufficient_balance(app_client, monkeypatch):
    _patch_upstream_response(monkeypatch, 402, json={"error": {"message": "Insufficient Balance"}})
    resp = await _post_provider_test(app_client, "deepseek", "sk-deepseek-test-key-12345", "https://api.deepseek.com")
    assert resp.status_code == 200
    data = resp.json()
    assert (data["success"], data["status_code"], data["error_code"]) == (False, 402, "QUOTA_EXCEEDED")
    assert data["error_title"] and "余额" in data["error_title"]
    assert data["diagnostic"] and ("充值" in data["diagnostic"] or "账单" in data["diagnostic"])
    assert data["error"] == data["error_title"]


@pytest.mark.parametrize(
    ("upstream_error", "expected_code"),
    [
        ({"code": 403, "status": "PERMISSION_DENIED",
          "message": "Generative Language API has not been used in project 123 before or it is disabled."}, "GEMINI_PERMISSION_DENIED"),
        ({"code": 403, "message": "User location is not supported for the API use."}, "GEMINI_REGION_RESTRICTED"),
    ],
)
async def test_provider_test_gemini_403_permission_denied_vs_region(app_client, monkeypatch, upstream_error, expected_code):
    _patch_upstream_response(monkeypatch, 403, json={"error": upstream_error})
    data = (await _post_provider_test(
        app_client, "gemini", "AIzaSy-gemini-test-key-12345", "https://generativelanguage.googleapis.com/v1beta/openai"
    )).json()
    assert (data["success"], data["error_code"]) == (False, expected_code)


async def test_provider_test_429_rate_limit_not_misclassified_by_28401(app_client, monkeypatch):
    _patch_upstream_response(monkeypatch, 429, json={"error": {"message": (
        "Rate limit reached for gpt-4o on tokens per min (TPM): Limit 30000, Used 28401, Requested 2100."
    )}})
    resp = await _post_provider_test(app_client, "openai", "sk-openai-test-key-12345", "https://api.openai.com/v1")
    assert resp.status_code == 200
    data = resp.json()
    assert (data["success"], data["status_code"]) == (False, 429)
    assert data["error_code"] in ("OPENAI_RATE_LIMIT", "RATE_LIMIT", "OPENAI_QUOTA_EXCEEDED", "QUOTA_EXCEEDED")
    assert data["error_title"] and "频率超限" in data["error_title"]
    assert "401" not in data["error_title"] and "验证失败" not in data["error_title"]
    assert data["diagnostic"]


@pytest.mark.parametrize(("provider_id", "api_key", "base_url", "expected_code"), [
    ("openai", "sk-invalid-openai-key", "https://api.openai.com/v1", "OPENAI_AUTH_FAILED"),
    ("anthropic", "sk-ant-invalid-key", "https://api.anthropic.com/v1", "ANTHROPIC_AUTH_FAILED"),
])
async def test_provider_test_401_auth_failed_openai_and_anthropic(app_client, monkeypatch, provider_id, api_key, base_url, expected_code):
    _patch_upstream_response(monkeypatch, 401, text="Unauthorized")
    resp = await _post_provider_test(app_client, provider_id, api_key, base_url)
    assert resp.status_code == 200
    data = resp.json()
    assert (data["success"], data["status_code"], data["error_code"]) == (False, 401, expected_code)
    assert data["error_title"] and "验证失败" in data["error_title"]
    assert data["diagnostic"] and "密钥" in data["diagnostic"]


async def test_provider_test_timeout_and_connect_error_preserve_transport_diagnosis(app_client, monkeypatch):
    _patch_upstream_error(monkeypatch, httpx.ReadTimeout, "timed out")
    resp = await _post_provider_test(app_client, "openai", "sk-openai-timeout-key", "https://api.openai.com/v1")
    assert resp.status_code == 200
    data = resp.json()
    assert (data["success"], data["error_code"], data["status_code"]) == (False, "NETWORK_TIMEOUT", 408)
    assert data["error_title"] and "超时" in data["error_title"]
    assert data["diagnostic"] and ("代理" in data["diagnostic"] or "网络" in data["diagnostic"])

    _patch_upstream_error(monkeypatch, httpx.ConnectError, "TLS handshake failed")
    resp = await _post_provider_test(app_client, "openai", "sk-openai-tls-key", "https://api.openai.com/v1")
    assert resp.status_code == 200
    data = resp.json()
    assert (data["success"], data["error_code"]) == (False, "NETWORK_CONNECTION_FAILED")
    assert data["error_title"] and "连接失败" in data["error_title"]


def _assert_preflight_rejection(resp, code, detail=None, full=True):
    assert resp.status_code == 400
    data = resp.json()
    assert "detail" in data and (detail in data["detail"] if detail else data["detail"])
    assert (data.get("diagnostic_code"), data.get("error_code"), data.get("retryable")) == (code, code, False)
    fields = ("error_title", "summary_zh", "diagnostic", "action_zh") if full else ("summary_zh", "action_zh")
    for field in fields:
        assert data.get(field) and _CJK_RE.search(data[field]), field
    if full:
        assert (data.get("success"), data.get("status_code")) == (False, 400)


async def test_provider_test_ssrf_and_credential_mismatch_return_structured_diagnostics(app_client):
    # A private/loopback address is rejected while private endpoints are disabled.
    resp = await _post_provider_test(app_client, "custom", "dummy-local-key", "http://127.0.0.1:11434/v1")
    _assert_preflight_rejection(resp, "PRIVATE_ENDPOINT_BLOCKED", "允许连接本机或局域网的模型服务")

    # A stored OpenAI secret sent as a masked key to a custom base_url is rejected.
    save_resp = await app_client.post("/api/providers", json={
        "id": "openai", "api_key": "sk-real-secret-key-12345678", "api_base_url": "https://api.openai.com/v1",
    })
    assert save_resp.status_code == 200
    masked_key = save_resp.json()["provider"]["api_key"]
    assert masked_key.startswith("sk-****")
    resp = await _post_provider_test(app_client, "openai", masked_key, "https://api.example.com/v1")
    _assert_preflight_rejection(resp, "CREDENTIAL_HOST_MISMATCH", "Cannot test custom base_url with stored API key")

    # An invalid scheme is rejected with INVALID_BASE_URL while keeping the detail.
    resp = await _post_provider_test(app_client, "custom", "sk-explicit-key-12345", "ftp://api.example.com/v1")
    _assert_preflight_rejection(resp, "INVALID_BASE_URL", full=False)


async def test_get_providers_includes_builtin_presets_without_breaking_legacy_presets_contract(app_client):
    legacy_contract = json.loads((_CONTRACTS_DIR / "provider_presets_v1.json").read_text(encoding="utf-8"))
    resp = await app_client.get("/api/providers")
    assert resp.status_code == 200
    data = resp.json()
    # The legacy "presets" stay identical to the v1 contract.
    assert data["presets"] == legacy_contract["presets"]
    builtin = data["builtin_presets"]
    assert isinstance(builtin, list) and len(builtin) == 10
    assert [p["id"] for p in builtin] == [p["id"] for p in legacy_contract["presets"]]
    efforts = {"gemini": "low", "openai": "none", "deepseek": "none", "anthropic": "none", "xai": "low", "glm": "none", "moonshot": "low"}
    for item in builtin:
        assert set(item.keys()) == {
            "id", "name", "default_base_url", "default_chat_model", "default_stt_model",
            "default_reasoning_effort", "requires_api_key", "preset_models", "description",
        }
        assert item["requires_api_key"] is (item["id"] != "custom")
        assert item["default_reasoning_effort"] == efforts.get(item["id"])

    # Mutating returned preset_models must not mutate the global PROVIDER_PRESETS.
    first_builtin = registry.list_builtin_provider_presets()
    first_builtin[0]["preset_models"].append("mutated-model")
    assert "mutated-model" not in registry.list_builtin_provider_presets()[0]["preset_models"]


def test_provider_presets_contract_and_release_packaging():
    contract = json.loads((_CONTRACTS_DIR / "provider_presets_v1.json").read_text(encoding="utf-8"))
    assert contract["schema_version"] == "provider_presets_v1"
    assert contract["presets"] == list_provider_presets()
    assert should_include(Path("tests/contracts/provider_presets_v1.json")) is True


def _assert_contract(payload, expected, sid):
    assert payload["diagnostic_code"] == expected["diagnostic_code"], sid
    assert payload["retryable"] is expected["retryable"], sid
    assert payload["summary_zh"] == expected["summary_zh"], sid
    assert payload["action_zh"] == expected["action_zh"], sid
    assert payload["error_code"] == expected["legacy_error_code"], sid


async def test_provider_diagnostics_v1_contract_samples(app_client, monkeypatch):
    assert should_include(Path("tests/contracts/provider_diagnostics_v1.json")) is True
    contract = json.loads((_CONTRACTS_DIR / "provider_diagnostics_v1.json").read_text(encoding="utf-8"))
    assert contract["schema_version"] == "provider_diagnostics_v1"
    samples = contract["samples"]
    assert len(samples) >= 8

    for sample in samples:
        kind, expected, sid = sample["kind"], sample["expected"], sample["id"]
        assert _CJK_RE.search(expected["summary_zh"]), f"{sid} summary_zh must be Chinese"
        assert _CJK_RE.search(expected["action_zh"]), f"{sid} action_zh must be Chinese"

        if kind in ("upstream_http", "transport_timeout", "preflight_private_endpoint", "preflight_credential_mismatch"):
            key = "sk-contract-test-key-12345"
            base_url = sample.get("base_url")
            if kind == "upstream_http":
                _patch_upstream_response(monkeypatch, sample["upstream_status"], text=sample["upstream_body"])
            elif kind == "transport_timeout":
                _patch_upstream_error(monkeypatch, httpx.ReadTimeout, sample["exception_message"])
                key = "sk-contract-timeout-key-12345"
            elif kind == "preflight_private_endpoint":
                key = "dummy-key"
            else:
                await app_client.post("/api/providers", json={
                    "id": sample["provider_id"], "api_key": "sk-stored-secret-key-99887766", "api_base_url": sample["stored_base_url"],
                })
                key, base_url = "sk-****7766", sample["test_base_url"]
            resp = await _post_provider_test(app_client, sample["provider_id"], key, base_url)
            assert resp.status_code == expected["provider_test_http_status"], sid
            payload = resp.json()
            _assert_contract(payload, expected, sid)
            if kind.startswith("preflight"):
                assert "detail" in payload and payload["detail"], sid

        if kind == "upstream_http":
            assert payload["error"] == payload["error_title"] == expected["summary_zh"], sid
            body = sample["upstream_body"]
            chat_payload = chat_error_payload(RuntimeError(f"API returned status {sample['upstream_status']}: {body}"),
                                              provider_id=sample["provider_id"], api_key_configured=True)
            _assert_contract(chat_payload, expected, sid)
            assert expected["summary_zh"] in chat_payload["error"], sid
        elif kind == "transport_timeout":
            timeout_exc = httpx.ReadTimeout(sample["exception_message"], request=httpx.Request("POST", sample["base_url"]))
            for key_configured in (True, False):
                _assert_contract(chat_error_payload(timeout_exc, provider_id=sample["provider_id"], api_key_configured=key_configured), expected, sid)
        elif kind == "chat_empty_reply":
            exc = EmptyReplyError(stopped_on_length=sample["stopped_on_length"])
            chat_payload = chat_error_payload(exc)
            _assert_contract(chat_payload, expected, sid)
            assert (chat_payload["kind"], chat_payload["error"]) == ("empty_reply", str(exc)), sid
        elif kind == "chat_stream_incomplete":
            exc = StreamIncompleteError()
            chat_payload = chat_error_payload(exc)
            _assert_contract(chat_payload, expected, sid)
            assert chat_payload["error"] == str(exc), sid
        elif not kind.startswith("preflight"):
            pytest.fail(f"Unhandled contract sample kind: {kind}")

    # The remaining chat_error_payload branches.
    for exc, diagnostic_code, error_code in (
        (EmptyReplyError(EMPTY_REPLY_CONTENT_FILTERED), "EMPTY_REPLY_CONTENT_FILTERED", "empty_reply"),
        (StreamTruncatedError(stopped_on_length=True), "STREAM_TRUNCATED_ON_LENGTH", "stream_truncated_on_length"),
        (StreamTruncatedError(stopped_on_length=False), "STREAM_TRUNCATED_CONTENT_FILTERED", "stream_truncated_content_filtered"),
        (ConfigurationSelectionError("指定的模型配置已不存在", error_code="provider_not_found", status_code=404),
         "PROVIDER_NOT_FOUND", "provider_not_found"),
    ):
        payload = chat_error_payload(exc)
        assert (payload["diagnostic_code"], payload["error_code"], payload["retryable"]) == (diagnostic_code, error_code, False)
        assert _CJK_RE.search(payload["summary_zh"]) and _CJK_RE.search(payload["action_zh"])
    assert chat_error_payload(EmptyReplyError(EMPTY_REPLY_CONTENT_FILTERED))["kind"] == "empty_reply"


def _patched_models_and_chat(get_resp, post_resp, calls):
    async def mock_get(client, url, *args, **kwargs):
        return get_resp(str(url))

    async def mock_post(client, url, *args, **kwargs):
        calls.append((str(url), kwargs.get("json")))
        return post_resp(str(url))

    return patch.object(httpx.AsyncClient, "get", mock_get), patch.object(httpx.AsyncClient, "post", mock_post)


@pytest.mark.parametrize(("adapter", "body", "hint"), [
    (lambda: XAILLMAdapter(api_key="xai-invalid-key"),
     '{"code":"invalid-argument","error":"Incorrect API key provided. You can obtain an API key from https://console.x.ai."}',
     lambda diagnostic: "xai" in diagnostic.lower() or "console.x.ai" in diagnostic.lower()),
    (lambda: OpenAICompatibleLLMAdapter(api_key="bad-gemini-key", base_url="https://generativelanguage.googleapis.com/v1beta/openai", provider_id="gemini"),
     '{"error":{"code":400,"message":"Please pass a valid API key","status":"INVALID_ARGUMENT"}}',
     lambda diagnostic: "aistudio.google.com" in diagnostic),
], ids=["xai", "gemini"])
async def test_test_connection_http_400_auth_error_no_fallthrough(adapter, body, hint):
    """An HTTP 400 that means a bad key is an auth failure and must not fall through to /chat/completions."""
    calls = []
    p_get, p_post = _patched_models_and_chat(
        lambda url: httpx.Response(400, text=body, request=httpx.Request("GET", url)),
        lambda url: httpx.Response(200, json={}, request=httpx.Request("POST", url)),
        calls,
    )
    with p_get, p_post:
        result = await adapter().test_connection()
    assert result.success is False
    assert "Authentication failed (400)" in result.message
    assert result.diagnostic is not None
    assert hint(result.diagnostic)
    assert calls == []


@pytest.mark.parametrize("models_resp", [
    lambda url: httpx.Response(404, text="Not Found", request=httpx.Request("GET", url)),
    lambda url: httpx.Response(200, json={"data": []}, request=httpx.Request("GET", url)),
], ids=["models_unsupported", "models_empty"])
@pytest.mark.parametrize("chat_ok", [True, False])
async def test_test_connection_falls_back_to_chat_probe(models_resp, chat_ok):
    """When /models is unsupported or empty, /chat/completions verifies the model and decides the result."""
    adapter = OpenAICompatibleLLMAdapter(api_key="sk-relay-valid-key", base_url="https://relay.example.com/v1", provider_id="custom")
    model = "relay-custom-model" if chat_ok else "bad-model"
    calls = []
    p_get, p_post = _patched_models_and_chat(
        models_resp,
        lambda url: httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]}, request=httpx.Request("POST", url)) if chat_ok
        else httpx.Response(404, text='{"error":{"message":"The model `bad-model` does not exist"}}', request=httpx.Request("POST", url)),
        calls,
    )
    with patch("galgame2voice.security.url_guard.assert_llm_url_safe", new_callable=AsyncMock), p_get, p_post:
        result = await adapter.test_connection(model=model)
    assert result.success is chat_ok
    if chat_ok:
        assert result.models == [model]
        assert len(calls) == 1
        assert calls[0][0].endswith("/chat/completions")
        assert calls[0][1]["model"] == model


async def test_pasted_chat_completions_suffix_is_dropped(monkeypatch):
    """接口地址照教程粘成完整的 …/v1/chat/completions 时，测试连通性和聊天都请求到正确的地址。"""
    seen = []

    def handler(request):
        seen.append(str(request.url))
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "deepseek-chat"}]})
        return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n',
                              headers={"Content-Type": "text/event-stream"})

    monkeypatch.setattr(openai_adapter, "create_async_client",
                        lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False))
    adapter = OpenAICompatibleLLMAdapter(api_key="sk-test", base_url="https://api.deepseek.com/v1/Chat/Completions/", default_model="deepseek-chat")
    assert (await adapter.test_connection()).success is True
    assert [t async for t in adapter.stream_chat([{"role": "user", "content": "hi"}], model="deepseek-chat")] == ["ok"]
    assert set(seen) == {"https://api.deepseek.com/v1/models", "https://api.deepseek.com/v1/chat/completions"}


@pytest.fixture
def any_base_url(monkeypatch):
    monkeypatch.setattr("galgame2voice.security.url_guard.validate_llm_base_url", lambda *_a, **_kw: (True, ""))
    monkeypatch.setattr("galgame2voice.security.url_guard.assert_llm_url_safe", AsyncMock())


async def test_provider_test_fails_for_webpage_or_error_json(app_client, monkeypatch, any_base_url):
    """接口地址填成网页，或中转站用 200 返回错误 JSON 时，「测试连通性」不再显示通过。"""
    page = "<!doctype html><html><body>Console</body></html>"
    _patch_upstream_response(monkeypatch, 200, text=page, headers={"Content-Type": "text/html; charset=utf-8"})
    for provider_id, base_url in (("deepseek", "https://chat.deepseek.com"), ("anthropic", "https://claude.ai")):
        data = (await _post_provider_test(app_client, provider_id, "sk-test-webpage-key-12345", base_url)).json()
        assert (data["success"], data["error_code"], data["action_zh"]) == (False, "INVALID_BASE_URL", WEBPAGE_ENDPOINT_ACTION_ZH), provider_id

    _patch_upstream_response(monkeypatch, 200, json={"code": 401, "msg": "Invalid token"})
    data = (await _post_provider_test(app_client, "custom", "sk-test-key-12345", "https://relay.example.com/v1")).json()
    assert data["success"] is False


async def test_provider_test_passes_when_only_models_is_a_webpage(app_client, monkeypatch, any_base_url):
    """中转站的 /models 是网页、/chat/completions 能用时，「测试连通性」照样通过。"""
    async def relay(method, url, _kwargs):
        if method == "GET" and url.endswith("/models"):
            return httpx.Response(200, text="<!doctype html><html></html>", headers={"Content-Type": "text/html"}, request=httpx.Request(method, url))
        return httpx.Response(200, json={"choices": [{"message": {"content": "pong"}}]}, request=httpx.Request(method, url))

    _patch_upstream(monkeypatch, relay)
    data = (await _post_provider_test(app_client, "custom", "sk-relay-valid-key-12345", "https://relay.example.com/v1")).json()
    assert data["success"] is True


async def test_provider_test_endpoint_probes_preset_model_for_unregistered_custom_id(app_client, monkeypatch, any_base_url):
    """An unregistered id with a Moonshot URL probes Moonshot's default model."""
    probed_models = []

    async def moonshot(method, url, kwargs):
        assert "api.moonshot.cn" in url
        if method == "GET":
            return httpx.Response(404, text="Not Found", request=httpx.Request(method, url))
        probed_models.append((kwargs.get("json") or {}).get("model", ""))
        return httpx.Response(200, json={"choices": [{"message": {"content": "pong"}}]}, request=httpx.Request(method, url))

    _patch_upstream(monkeypatch, moonshot)
    resp = await app_client.post("/api/providers/test", json={
        "id": "moonshot_gateway", "api_key": "sk-moonshot-test", "api_base_url": "https://api.moonshot.cn/v1", "chat_model": "",
    })
    assert resp.status_code == 200
    assert resp.json()["success"] is True
    assert probed_models == [PROVIDER_PRESETS["moonshot"]["default_chat_model"]]


def test_url_default_test_models_derive_from_provider_presets():
    def resolve(base_url, model=None, **kwargs):
        return OpenAICompatibleLLMAdapter(api_key="sk-test", base_url=base_url, **kwargs)._resolve_test_model(model)

    non_custom = [p for p in PROVIDER_PRESETS.values() if p["id"] != "custom"]
    assert non_custom
    assert {p["id"]: resolve(p["default_base_url"]) for p in non_custom} == {p["id"]: p["default_chat_model"] for p in non_custom}
    for url, preset in (
        ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini"),
        ("https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "qwen"),
        ("https://api.moonshot.cn/v1", "moonshot"),
        ("api.moonshot.cn/v1", "moonshot"),
    ):
        assert resolve(url) == PROVIDER_PRESETS[preset]["default_chat_model"]
    assert not hasattr(openai_adapter, "_URL_DEFAULT_MODELS")

    # An explicit model and a non-generic default_model keep priority; a generic fallback yields to the URL preset.
    assert resolve("https://api.moonshot.cn/v1", "kimi-k3.1-pro-highspeed", default_model="kimi-k3") == "kimi-k3.1-pro-highspeed"
    assert resolve("https://api.moonshot.cn/v1", default_model="kimi-k3") == "kimi-k3"
    assert resolve("https://api.moonshot.cn/v1", default_model="gpt-6-luna") == PROVIDER_PRESETS["moonshot"]["default_chat_model"]

    # Unrelated hosts, lookalike domains, path substrings and multi-tenant suffixes match no preset.
    resolve_by_url = getattr(registry, "resolve_preset_default_model_by_url", None)
    assert callable(resolve_by_url)
    for non_preset_url in (None, "", "https://", "http://127.0.0.1:11434/v1", "https://evil-openai.com/v1",
                           "https://proxy.example.org/openai.com/v1", "https://my-gateway.workers.dev/v1"):
        assert resolve_by_url(non_preset_url) is None
    assert resolve("https://proxy.example.org/openai.com/v1") == "gpt-6-luna"


@pytest.mark.parametrize(("bad_url", "punct"), [
    ("https：//api.deepseek.com", "："),
    ("https://api。deepseek。com", "。"),
    ("https://api.deepseek.com／v1", "／"),
])
async def test_provider_url_with_fullwidth_punctuation_rejected(app_client, bad_url, punct):
    expected = f"接口地址里有中文标点「{punct}」，请切换到英文输入法后重新输入"
    save_resp = await app_client.post("/api/providers", json={"id": "deepseek", "api_base_url": bad_url, "api_key": "sk-deepseek-test-12345"})
    assert (save_resp.status_code, save_resp.json()["detail"]) == (400, expected)
    assert (await app_client.get("/api/providers/deepseek")).json()["provider"]["api_base_url"] == "https://api.deepseek.com"
    test_resp = await _post_provider_test(app_client, "deepseek", "sk-deepseek-test-12345", bad_url)
    assert (test_resp.status_code, test_resp.json()["detail"]) == (400, expected)


@pytest.mark.parametrize("bad_key", ["密钥：sk-deepseek-test-12345", "请填写你的密钥"])
async def test_provider_non_ascii_api_key_rejected_and_diagnosed(app_client, bad_key):
    save_resp = await app_client.post("/api/providers", json={"id": "deepseek", "api_base_url": "https://api.deepseek.com", "api_key": bad_key})
    assert save_resp.status_code == 400
    assert "中文或无效字符" in save_resp.json()["detail"]
    assert not (await app_client.get("/api/providers/deepseek")).json()["provider"]["api_key"]

    test_resp = await _post_provider_test(app_client, "deepseek", bad_key, "https://api.deepseek.com")
    assert test_resp.status_code == 400
    assert test_resp.json()["diagnostic_code"] == "AUTH_INVALID_KEY"
    assert "设置中心 → 对话模型" in test_resp.json()["action_zh"]

    diag = diagnose_llm_error(UnicodeEncodeError("ascii", f"Bearer {bad_key}", 7, 10, "ordinal not in range(128)"),
                              provider_id="deepseek", api_key_configured=True)
    assert diag.error_code == "AUTH_INVALID_KEY"
    assert "中文或无效字符" in diag.message
    assert "设置中心 → 对话模型" in diag.guidance


async def test_custom_provider_without_key_401_reports_missing_key(app_client, isolate_test_database, mock_gpt_sovits, tmp_path, monkeypatch):
    from galgame2voice.services.chat_service import ChatService
    from galgame2voice.services.gpt_sovits_client import GptSovitsClient
    from galgame2voice.services.tts_service import TtsService

    auth_headers = []
    url = "https://relay.example.com/v1"

    def handler(request):
        auth_headers.append(request.headers.get("authorization"))
        return httpx.Response(401, json={"error": {"message": "Incorrect API key provided: custom"}})

    monkeypatch.setattr(openai_adapter, "create_async_client",
                        lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False))
    test_data = (await _post_provider_test(app_client, "custom", "", url)).json()
    assert (test_data["error_code"], test_data["diagnostic_code"]) == ("API_KEY_MISSING", "MISSING_API_KEY")
    assert "密钥不被接受" not in test_data["error_title"]
    await app_client.post("/api/providers", json={"id": "custom", "api_base_url": url, "is_active": True})
    tts = TtsService(client=GptSovitsClient(server=mock_gpt_sovits), audio_dir=tmp_path)
    chat = ChatService(tts_service=tts, db_path=isolate_test_database)
    errors = [e["data"] async for e in chat.stream_chat(prompt="你好", session_id="c401") if e["event"] == "error"]
    assert len(errors) == 1 and errors[0]["error_code"] == "API_KEY_MISSING"
    assert "密钥不被接受" not in errors[0]["error"] and auth_headers == ["Bearer custom", "Bearer custom"]


async def test_anthropic_provider_test_default_effort_and_fast_probe_timeout(app_client, monkeypatch):
    seen = []

    async def strict_upstream(method, url, kwargs):
        body = kwargs.get("json") or {}
        seen.append((body, kwargs.get("timeout")))
        if "thinking" in body or "output_config" in body:
            msg = "thinking.type: invalid" if "thinking" in body else "output_config: Extra inputs are not permitted"
            return httpx.Response(400, json={"error": {"type": "invalid_request_error", "message": msg}}, request=httpx.Request(method, url))
        return httpx.Response(200, json={"content": [{"type": "text", "text": "Hi"}], "stop_reason": "end_turn"}, request=httpx.Request(method, url))

    _patch_upstream(monkeypatch, strict_upstream)
    req = {"id": "anthropic", "api_key": "sk-ant-test-12345", "api_base_url": "https://api.deepseek.com/anthropic"}
    ok = (await app_client.post("/api/providers/test", json={**req, "chat_model": "claude-sonnet-5-5", "reasoning_effort": None})).json()
    assert ok["success"] is True and seen == [({"model": "claude-sonnet-5-5", "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 64, "stream": False}, 10.0)]

    for extra in ({"chat_model": "deepseek-chat", "reasoning_effort": "low"}, {"chat_model": "claude-sonnet-5-5", "reasoning_effort": "none"}):
        err = (await app_client.post("/api/providers/test", json={**req, **extra})).json()
        assert (err["success"], err["diagnostic_code"]) == (False, "PARAMETER_NOT_SUPPORTED") and "思考强度" in err["action_zh"]

    timeouts = []

    async def timeout_upstream(method, url, kwargs):
        timeouts.append(kwargs.get("timeout"))
        raise httpx.ConnectTimeout("timed out", request=httpx.Request(method, url))

    _patch_upstream(monkeypatch, timeout_upstream)
    to_data = (await app_client.post("/api/providers/test", json={**req, "reasoning_effort": None})).json()
    assert (to_data["diagnostic_code"], timeouts) == ("NETWORK_TIMEOUT", [10.0]) and "代理" in to_data["action_zh"]
    await AnthropicAdapter(api_key="sk-ant-test-12345", timeout_s=60.0).test_connection()
    assert timeouts == [10.0, 10.0]
