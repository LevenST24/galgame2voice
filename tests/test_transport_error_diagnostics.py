"""Transport failures must not invent a refused port or hide a DNS failure."""

import http.client
import urllib.request

import httpcore
import httpx
import pytest

from galgame2voice.utils.error_diagnostics import (
    _clean_html_text,
    _extract_status_code,
    chat_error_payload,
    diagnose_llm_error,
    format_provider_error,
)

_CHECK_SETTINGS = "请打开「设置中心 → 对话模型」检查「接口地址」「API 密钥」与「模型名称」是否正确"
_NO_CHANGE = "无需修改 API Key 或模型名称"
_RESET = "网络连接被中途断开或重置"


@pytest.mark.parametrize("failure", [
    httpx.ConnectError(""),
    httpx.ConnectError("TLS handshake failed"),
    "ConnectError: ",
    "ConnectError: All connection attempts failed",
])
def test_unspecified_connection_failure_does_not_claim_the_port_is_closed(failure):
    result = diagnose_llm_error(failure, status_code=502)
    assert result.error_code == "NETWORK_CONNECTION_FAILED"
    assert "代理" in result.guidance
    assert "端口未开放" not in result.guidance


@pytest.mark.parametrize("message", [
    "[WinError 10061] No connection could be made",
    "Connection refused",
])
def test_explicit_refusal_keeps_its_specific_diagnosis(message):
    assert diagnose_llm_error(httpx.ConnectError(message), status_code=502).error_code == "CONNECTION_REFUSED"


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:11434/v1/chat/completions",
    "http://localhost:1234/v1/chat/completions",
    "http://[::1]:11434/v1/chat/completions",
])
def test_refused_loopback_points_at_the_local_model_service_not_a_proxy(url):
    request = httpx.Request("POST", url)
    refused = httpx.ConnectError("[WinError 10061] 由于目标计算机积极拒绝，无法连接。", request=request)
    result = diagnose_llm_error(refused, provider_id="custom")
    assert result.error_code == "CONNECTION_REFUSED"
    assert "Ollama" in result.guidance
    assert "反向代理" not in result.guidance


def test_refused_remote_host_keeps_the_proxy_guidance(monkeypatch):
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(urllib.request, "getproxies_registry", lambda: {}, raising=False)
    monkeypatch.setattr(urllib.request, "getproxies_macosx_sysconf", lambda: {}, raising=False)
    request = httpx.Request("POST", "https://api.example.com/v1/chat/completions")
    refused = httpx.ConnectError("[WinError 10061] No connection could be made", request=request)
    result = diagnose_llm_error(refused, provider_id="custom")
    assert result.error_code == "CONNECTION_REFUSED"
    assert "反向代理" in result.guidance
    assert "Ollama" not in result.guidance


def test_refused_localhost_exception_group_points_at_the_local_model_service():
    try:
        exc_group_cls = ExceptionGroup
    except NameError:  # Python 3.10
        from exceptiongroup import ExceptionGroup as exc_group_cls

    group = exc_group_cls(
        "multiple connection attempts failed",
        [
            ConnectionRefusedError("远程计算机拒绝网络连接。"),
            ConnectionRefusedError("远程计算机拒绝网络连接。"),
        ],
    )
    os_err = OSError("All connection attempts failed")
    os_err.__cause__ = group
    refused = httpx.ConnectError(
        "All connection attempts failed",
        request=httpx.Request("GET", "http://localhost:11434/v1/models"),
    )
    refused.__cause__ = os_err

    result = diagnose_llm_error(refused, provider_id="custom")
    assert result.error_code == "CONNECTION_REFUSED"
    assert "本机模型服务未启动" in result.message
    assert "Ollama" in result.guidance
    assert "反向代理" not in result.guidance


def test_dns_connect_error_keeps_the_dns_diagnosis():
    assert diagnose_llm_error(httpx.ConnectError("getaddrinfo failed"), status_code=502).error_code == "DNS_ERROR"


def test_model_not_found_versus_endpoint_404_and_overload_and_local_timeout():
    # An explicit model_not_found points at the model name.
    payload = chat_error_payload(RuntimeError(
        'API returned status 404: {"error": {"code": "model_not_found", "message": "The model `xyz` does not exist."}}'
    ), provider_id="openai")
    assert payload["error_code"] == "MODEL_NOT_FOUND"
    assert "模型名称不存在" in payload["error"]

    # A 404 without a model points at the address.
    payload = chat_error_payload(RuntimeError("API returned status 404: <html><body>404 Not Found</body></html>"), provider_id="custom")
    assert payload["error_code"] == "ENDPOINT_NOT_FOUND"
    assert "接口地址" in payload["error"] and "Base URL" not in payload["error"]
    assert "模型名称不存在" not in payload["error"]

    # A 503 overload says the service is busy and does not ask to change settings.
    payload = chat_error_payload(RuntimeError(
        'API returned status 503: {"error":{"message":"The model is currently overloaded. Please try again."}}'
    ), provider_id="openai")
    assert (payload["error_code"], payload["status_code"]) == ("SERVER_OVERLOADED", 503)
    assert "繁忙" in payload["error"] or "过载" in payload["error"]
    assert "模型名称不存在" not in payload["error"] and "404" not in payload["error"]

    # A timeout to a local model blames the slow local model, not the proxy, key or model name.
    mapped = httpx.ReadTimeout(str(httpcore.ReadTimeout()))
    local_timeout = RuntimeError(f"Streaming request failed to http://127.0.0.1:11434/v1/chat/completions: {mapped}")
    local_timeout.__cause__ = mapped
    payload = chat_error_payload(local_timeout, provider_id="custom")
    assert payload["error_code"] == "NETWORK_TIMEOUT"
    assert any(hint in payload["error"] for hint in ("本机模型", "响应太慢", "仍在加载"))
    for wrong in ("代理", "API Key", "模型名称"):
        assert wrong not in payload["error"]

    # A remote timeout keeps the proxy hint.
    remote_timeout = RuntimeError(f"Streaming request failed to https://api.openai.com/v1/chat/completions: {mapped}")
    remote_timeout.__cause__ = mapped
    payload = chat_error_payload(remote_timeout, provider_id="openai")
    assert payload["error_code"] == "NETWORK_TIMEOUT"
    assert "代理" in payload["error"]


@pytest.mark.parametrize(
    ("err", "expect_in_msg"),
    [
        (ConnectionResetError(10054, "远程主机强迫关闭了一个现有的连接。"), "10054"),
        (ConnectionResetError("Connection reset by peer"), "Connection reset"),
        (ConnectionAbortedError(10053, "你的主机中的软件中止了一个已建立的连接。"), "10053"),
        (ConnectionAbortedError("Software caused connection abort"), "connection abort"),
        (httpx.RemoteProtocolError("peer closed connection without sending complete message body"), "peer closed connection"),
        (httpx.ReadError("connection reset by peer"), "ReadError"),
        (httpx.WriteError("write failed"), "WriteError"),
        (BrokenPipeError("Broken pipe"), "BrokenPipeError"),
        (http.client.RemoteDisconnected("Remote end closed connection without response"), "Remote end closed connection"),
        (http.client.IncompleteRead(b"partial_stream_data", 256), "IncompleteRead"),
        ("ConnectionResetError: [WinError 10054] 远程主机强迫关闭了一个现有的连接。", "10054"),
        ("httpx.RemoteProtocolError: peer closed connection without sending complete message body", "RemoteProtocolError"),
    ],
)
def test_connection_reset_and_transport_interruption_diagnosis(err, expect_in_msg):
    result = diagnose_llm_error(err)
    assert (result.error_code, result.status_code) == ("CONNECTION_RESET", 502)
    assert _RESET in result.message
    assert _CHECK_SETTINGS not in result.guidance
    assert _NO_CHANGE in result.guidance and "重新发送重试" in result.guidance
    assert expect_in_msg.lower() in (result.raw_error or "").lower()

    payload = chat_error_payload(err, provider_id="openai")
    assert (payload["error_code"], payload["status_code"]) == ("CONNECTION_RESET", 502)
    assert _RESET in payload["error"] and _NO_CHANGE in payload["error"]
    assert _CHECK_SETTINGS not in payload["error"]

    diag_dict = format_provider_error("openai", 502, err)
    assert (diag_dict["error_code"], diag_dict["status_code"]) == ("CONNECTION_RESET", 502)
    assert _RESET in diag_dict["error"]


@pytest.mark.parametrize(
    "cause",
    [
        ConnectionResetError(10054, "远程主机强迫关闭了一个现有的连接。"),
        httpx.RemoteProtocolError("peer closed connection without sending complete message body"),
        httpx.ReadError("read error during stream"),
        http.client.RemoteDisconnected("Remote end closed connection without response"),
    ],
)
def test_streaming_runtime_error_wrapping_connection_reset(cause):
    streaming_err = RuntimeError(f"Streaming request failed to https://api.openai.com/v1/chat/completions: {cause}")
    streaming_err.__cause__ = cause
    result = diagnose_llm_error(streaming_err)
    assert (result.error_code, result.status_code) == ("CONNECTION_RESET", 502)
    assert _CHECK_SETTINGS not in result.guidance and _NO_CHANGE in result.guidance

    payload = chat_error_payload(streaming_err, provider_id="openai")
    assert (payload["error_code"], payload["status_code"]) == ("CONNECTION_RESET", 502)
    assert _RESET in payload["error"] and _CHECK_SETTINGS not in payload["error"]


@pytest.mark.parametrize(
    ("err", "provider_id", "status_code"),
    [
        ("400 prompt is too long: 210054 tokens > 200000 maximum", None, None),
        (RuntimeError('Anthropic API error (400): {"type":"error","error":{"type":"invalid_request_error",'
                      '"message":"prompt is too long: 210054 tokens > 200000 maximum"}}'), "anthropic", None),
        (RuntimeError('API returned status 400: {"error":{"message":"prompt is too long: 10053 tokens > 8192 maximum"}}'), "openai", None),
        (RuntimeError('API returned status 400: {"error":{"message":"Invalid field threaderror or on_readerror"}}'), "openai", None),
        ('{"error":{"message":"Upstream validation error 10054: ReadError policy invalid"}}', "openai", 400),
    ],
)
def test_provider_400_with_10054_or_readerror_substring_not_connection_reset(err, provider_id, status_code):
    expected_code = "CONTEXT_LENGTH_EXCEEDED" if "prompt is too long" in str(err) else "PROVIDER_ERROR"
    result = diagnose_llm_error(err, provider_id=provider_id, status_code=status_code)
    assert result.error_code == expected_code
    assert _NO_CHANGE not in result.guidance
    if status_code is not None:
        diag_dict = format_provider_error(provider_id, status_code, err)
        assert diag_dict["error_code"] == expected_code
        assert _NO_CHANGE not in diag_dict["diagnostic"]
    else:
        payload = chat_error_payload(err, provider_id=provider_id, api_key_configured=True)
        assert payload["error_code"] == expected_code
        assert _NO_CHANGE not in payload["error"]


def test_provider_401_and_404_with_10054_substrings_preserve_specific_diagnosis():
    openai_401 = ValueError(
        'Authentication error (401): {"error":{"message":"Incorrect API key provided",'
        '"code":"invalid_api_key"},"request_id":"req_10054"}'
    )
    res_401 = diagnose_llm_error(openai_401, provider_id="openai")
    assert (res_401.error_code, res_401.status_code) == ("OPENAI_AUTH_FAILED", 401)
    assert _NO_CHANGE not in res_401.guidance
    payload_401 = chat_error_payload(openai_401, provider_id="openai", api_key_configured=True)
    assert payload_401["error_code"] == "OPENAI_AUTH_FAILED"
    assert _NO_CHANGE not in payload_401["error"]
    fmt_401 = format_provider_error("openai", 401, '{"error":{"message":"Incorrect API key provided"},"request_id":"10054"}')
    assert (fmt_401["error_code"], fmt_401["status_code"]) == ("OPENAI_AUTH_FAILED", 401)

    anthropic_401 = ValueError(
        'Anthropic auth failed (401): {"type":"error","error":{"type":"authentication_error",'
        '"message":"invalid x-api-key"},"request_id":"req_10053"}'
    )
    assert diagnose_llm_error(anthropic_401, provider_id="anthropic").error_code == "ANTHROPIC_AUTH_FAILED"

    for err, provider_id, code in (
        (RuntimeError('API returned status 404: {"error":{"message":"The model `gpt-4o-unknown` does not exist",'
                      '"code":"model_not_found"},"request_id":"req_100549"}'), "openai", "MODEL_NOT_FOUND"),
        (RuntimeError('API returned status 404: {"error":"Not Found","request_id":"req_100549"}'), "custom", "ENDPOINT_NOT_FOUND"),
    ):
        res = diagnose_llm_error(err, provider_id=provider_id)
        assert (res.error_code, res.status_code) == (code, 404)
        assert _NO_CHANGE not in res.guidance


@pytest.mark.parametrize(
    "err",
    [
        "[WinError 10054] 远程主机强迫关闭了一个现有的连接。",
        "[WinError 10053] 你的主机中的软件中止了一个已建立的连接。",
        "[Errno 10054] Connection reset by peer",
        "[Errno 10053] Software caused connection abort",
        "wsarecv: os error 10054",
        "ReadError: ",
        httpx.ReadError(""),
        httpx.RemoteProtocolError("Server disconnected without sending a response."),
    ],
)
def test_502_wrapped_and_contextual_errno_transport_resets_remain_connection_reset(err):
    result = diagnose_llm_error(err, status_code=502)
    assert (result.error_code, result.status_code) == ("CONNECTION_RESET", 502)
    assert _NO_CHANGE in result.guidance
    diag_dict = format_provider_error("openai", 502, err)
    assert (diag_dict["error_code"], diag_dict["status_code"]) == ("CONNECTION_RESET", 502)


class TestAdapterRegistryAndFactory:
    def test_get_provider_preset_valid_and_invalid(self):
        from galgame2voice.adapters.registry import get_provider_preset

        deepseek = get_provider_preset("deepseek")
        assert deepseek is not None and deepseek["id"] == "deepseek"
        assert "deepseek" in deepseek["default_chat_model"]
        assert get_provider_preset("unknown_provider_xyz") is None

    def test_get_llm_adapter_by_dict_and_model(self):
        from galgame2voice.adapters.llm import GLMLLMAdapter, MoonshotLLMAdapter
        from galgame2voice.adapters.registry import get_llm_adapter
        from galgame2voice.database.models import ProviderInDB

        adapter = get_llm_adapter({
            "provider_type": "glm", "api_key": "glm-token-123",
            "api_base_url": "https://open.bigmodel.cn/api/paas/v4", "custom_headers": {"X-Test": "1"},
        })
        assert isinstance(adapter, GLMLLMAdapter)
        assert adapter.api_key == "glm-token-123"
        assert adapter.extra_config["custom_headers"]["X-Test"] == "1"

        adapter2 = get_llm_adapter(ProviderInDB(
            id="moonshot", name="Moonshot", api_base_url="https://api.moonshot.cn/v1", api_key="sk-moonshot-key", chat_model="moonshot-v1-8k",
        ))
        assert isinstance(adapter2, MoonshotLLMAdapter)
        assert adapter2.api_key == "sk-moonshot-key"


class TestErrorDiagnosticsEngine:
    """format_provider_error and diagnose_llm_error give the right Chinese guidance."""

    def test_gemini_403_region_restriction(self):
        diag = format_provider_error("gemini", 403, "User location is not supported for the API use.")
        assert diag["error_code"] == "GEMINI_REGION_RESTRICTED"
        assert "地区访问受限" in diag["error"]
        assert "代理" in diag["diagnostic"]

    def test_xai_400_and_401_auth_failure(self):
        for status, body in ((400, "Incorrect API key provided."), (401, "Unauthorized")):
            diag = format_provider_error("xai", status, body)
            assert diag["error_code"] == "XAI_AUTH_FAILED"
            assert "console.x.ai" in diag["diagnostic"]

    def test_xai_429_quota_exceeded(self):
        diag = format_provider_error("xai", 429, "Rate limit exceeded. Not enough credits.")
        assert diag["error_code"] == "XAI_QUOTA_EXCEEDED"
        assert "积分" in diag["diagnostic"] or "Credits" in diag["diagnostic"]

    def test_openai_401_and_429_quota(self):
        diag401 = format_provider_error("openai", 401, "Incorrect API key provided")
        assert diag401["error_code"] == "OPENAI_AUTH_FAILED"
        assert "platform.openai.com" in diag401["diagnostic"]

        diag429 = format_provider_error("openai", 429, "You exceeded your current quota, please check your plan and billing details.")
        assert diag429["error_code"] == "OPENAI_QUOTA_EXCEEDED"
        assert "额度已耗尽" in diag429["error"]
        assert "充值" in diag429["diagnostic"] or "billing" in diag429["diagnostic"]

    def test_network_timeout_and_connection_refused(self):
        diag_timeout = diagnose_llm_error(exc_or_msg=httpx.ConnectTimeout("Connection timed out"), status_code=408)
        assert diag_timeout.error_code == "NETWORK_TIMEOUT"
        assert "超时" in diag_timeout.message

        diag_refused = diagnose_llm_error(exc_or_msg=httpx.ConnectError("[WinError 10061] No connection could be made"), status_code=502)
        assert diag_refused.error_code == "CONNECTION_REFUSED"
        assert "被拒绝" in diag_refused.message
        assert any(term in diag_refused.guidance for term in ("端口", "接口地址", "反向代理"))
        assert "Base URL" not in diag_refused.guidance

    def test_http_402_insufficient_balance(self):
        """A 402 Insufficient Balance is a balance problem and blames neither the API key nor the address."""
        diag = diagnose_llm_error('RuntimeError: Streaming endpoint returned HTTP 402: {"error": {"message": "Insufficient Balance"}}', provider_id="deepseek")
        assert diag.error_code == "QUOTA_EXCEEDED"
        assert "余额" in diag.message or "余额" in diag.guidance
        for wrong in ("接口地址", "Base URL", "API 密钥", "API Key"):
            assert wrong not in diag.guidance

        diag_moonshot = format_provider_error("moonshot", 402, '{"error": {"message": "Insufficient Balance"}}')
        assert diag_moonshot["error_code"] == "QUOTA_EXCEEDED"
        assert "余额" in diag_moonshot["error"] or "余额" in diag_moonshot["diagnostic"]
        assert "接口地址" not in diag_moonshot["diagnostic"] and "Base URL" not in diag_moonshot["diagnostic"]

        payload = chat_error_payload(RuntimeError('API returned status 402: {"message": "余额不足"}'), provider_id="siliconflow")
        assert payload["error_code"] == "QUOTA_EXCEEDED"
        assert "余额" in payload["error"]

        req = httpx.Request("POST", "https://api.deepseek.com/chat/completions")
        exc = httpx.HTTPStatusError("Client error '402' for url 'https://api.deepseek.com/chat/completions'",
                                    request=req, response=httpx.Response(402, request=req))
        diag_exc = diagnose_llm_error(exc, provider_id="deepseek")
        assert (diag_exc.error_code, diag_exc.status_code) == ("QUOTA_EXCEEDED", 402)
        assert "余额" in diag_exc.message or "余额" in diag_exc.guidance

    def test_http_400_context_length_exceeded(self):
        diag = diagnose_llm_error(
            "RuntimeError: API returned status 400: This model's maximum context length is 32768 tokens. "
            "However, your messages resulted in 35000 tokens.", provider_id="openai")
        assert diag.error_code == "CONTEXT_LENGTH_EXCEEDED"
        assert "上下文" in diag.guidance
        for provider_id, body in (("xai", "This model's maximum context length is 32768 tokens"),
                                  ("gemini", "INVALID_ARGUMENT: This model's maximum context length is 32768 tokens")):
            diag = format_provider_error(provider_id, 400, body)
            assert diag["error_code"] == "CONTEXT_LENGTH_EXCEEDED"
            assert "上下文" in diag["diagnostic"]

    def test_xai_and_gemini_generic_400_not_misdiagnosed_as_key_invalid(self):
        """A generic 400 is not a key failure, while real key errors still are."""
        diag_xai_param = format_provider_error("xai", 400, '{"error": {"message": "temperature must be between 0 and 2"}}')
        assert diag_xai_param["error_code"] != "XAI_AUTH_FAILED"
        assert "身份验证失败" not in diag_xai_param["error"]
        diag_gemini_param = format_provider_error("gemini", 400, '{"error": {"message": "INVALID_ARGUMENT: temperature must be between 0 and 2"}}')
        assert diag_gemini_param["error_code"] != "GEMINI_KEY_INVALID"
        assert "密钥验证失败" not in diag_gemini_param["diagnostic"]
        assert format_provider_error("xai", 400, '{"code":"invalid-argument","error":"Incorrect API key provided."}')["error_code"] == "XAI_AUTH_FAILED"
        assert format_provider_error("gemini", 400, "API key not valid. Please pass a valid API key.")["error_code"] == "GEMINI_KEY_INVALID"

    def test_cloudflare_524_and_nginx_502_html_sanitized_and_diagnosed(self):
        """Cloudflare 524 and Nginx 502 HTML pages leak no HTML tags and do not blame the API key."""
        cf_524_html = (
            "<!DOCTYPE html>\n<html>\n<head><title>524 A timeout occurred</title></head>\n"
            "<body>\n<h1>Error 524</h1>\n<p>A timeout occurred</p>\n</body>\n</html>"
        )
        nginx_502_html = (
            "<!DOCTYPE html>\n<html>\n<head><title>502 Bad Gateway</title></head>\n"
            "<body>\n<center><h1>502 Bad Gateway</h1></center>\n<hr><center>nginx/1.24.0</center>\n</body>\n</html>"
        )
        for diag, code, status, word in (
            (diagnose_llm_error(cf_524_html, provider_id="deepseek"), "NETWORK_TIMEOUT", 524, "超时"),
            (diagnose_llm_error(nginx_502_html, status_code=502, provider_id="openai"), "BAD_GATEWAY", 502, "网关"),
        ):
            assert (diag.error_code, diag.status_code) == (code, status)
            assert word in diag.message
            assert "<html>" not in diag.message and "<title>" not in diag.message
            assert "<!DOCTYPE" not in diag.raw_error and "<html>" not in diag.raw_error
            assert "API Key" not in diag.guidance

        payload = chat_error_payload(RuntimeError(f"API returned status 502: {nginx_502_html}"), provider_id="custom")
        assert (payload["error_code"], payload["status_code"]) == ("BAD_GATEWAY", 502)
        assert "<html>" not in payload["error"] and "<title>" not in payload["error"]

    def test_http_402_and_429_with_api_key_substring_not_auth_failure(self):
        """A 402 or 429 that mentions 'API key' is not an auth failure."""
        assert format_provider_error("openai", 402, "API key has insufficient balance")["error_code"] == "QUOTA_EXCEEDED"
        assert format_provider_error("xai", 402, "API key has insufficient balance")["error_code"] == "QUOTA_EXCEEDED"
        assert format_provider_error("xai", 429, "Rate limit exceeded for API key")["error_code"] == "XAI_QUOTA_EXCEEDED"

    def test_gemini_and_xai_field_key_or_author_not_misdiagnosed_as_auth_failure(self):
        """Bare words like 'key' in a JSON/schema error or 'author' do not mean an auth failure."""
        diag_gemini = format_provider_error("gemini", 400, 'Invalid JSON: missing key "contents"')
        assert diag_gemini["error_code"] != "GEMINI_KEY_INVALID"
        assert "密钥验证失败" not in diag_gemini["diagnostic"]
        diag_xai_key = format_provider_error("xai", 400, 'Unknown key "temperature"')
        assert diag_xai_key["error_code"] != "XAI_AUTH_FAILED"
        assert "身份验证失败" not in diag_xai_key["error"]
        assert format_provider_error("xai", 400, "Invalid author parameter")["error_code"] != "XAI_AUTH_FAILED"

    def test_html_sanitizer_edge_cases(self):
        assert _clean_html_text("<html><head><title></title></head><body><h1>502 Bad Gateway</h1></body></html>") == "502 Bad Gateway"
        assert _clean_html_text(
            '<html><head><script>var x = "<title>fake</title>";</script><title>Real 524 Timeout</title></head><body>body</body></html>'
        ) == "Real 524 Timeout"
        assert _clean_html_text("<title>504 Gateway Time-out &mdash; &quot;Server Error&quot;</title>") == '504 Gateway Time-out — "Server Error"'
        # Non-HTML text with angle bracket placeholders is not stripped.
        for text in ("Invalid value for <model_name>: custom", "File <string>, line 1, in <module>"):
            assert _clean_html_text(text) == text

    def test_extract_status_code_prioritizes_explicit_status_over_token_or_ms_count(self):
        """A high-confidence status 502 is not hijacked by '400 ms' in the message."""
        assert _extract_status_code(None, "RuntimeError: API returned status 502: request took 400 ms") == 502
        assert _extract_status_code(None, "httpx.HTTPStatusError: Client error '402' for url 'https://api.deepseek.com'") == 402
        assert _extract_status_code(None, "status_code=400 message: bad request") == 400
        assert _extract_status_code(None, "Server error: [524] Gateway timeout") == 524

    def test_context_window_and_chinese_variants(self):
        assert format_provider_error("custom", 400, "The model's context window is 4096 tokens, but your request has 5000 tokens")["error_code"] == "CONTEXT_LENGTH_EXCEEDED"
        assert format_provider_error("deepseek", 400, "超出模型上下文限制")["error_code"] == "CONTEXT_LENGTH_EXCEEDED"


@pytest.mark.parametrize("detail", [
    "407 Proxy Authentication Required",
    "403 Forbidden",
    "502 Bad Gateway",
    "Unable to connect to proxy",
])
def test_proxy_error_diagnoses_as_proxy_network_failure_not_api_key_or_account(detail):
    result = diagnose_llm_error(httpx.ProxyError(detail), provider_id="openai")
    assert result.error_code == "NETWORK_CONNECTION_FAILED"
    assert "代理" in result.message
    assert "代理" in result.guidance
    assert "API 密钥" not in result.guidance
    assert "无权访问" not in result.guidance


def test_connect_error_guidance_mentions_stale_system_proxy_without_claiming_restart():
    result = diagnose_llm_error(httpx.ConnectError("All connection attempts failed"), provider_id="openai")
    assert result.error_code == "NETWORK_CONNECTION_FAILED"
    assert "系统代理" in result.guidance and "接口地址" in result.guidance
    assert "启动时已配置" not in result.guidance


def test_status_named_only_in_error_text_keeps_endpoint_and_gateway_hints():
    """A 404 or 524 named in the error text still drives the hint when the resolved status differs."""
    payload = format_provider_error(
        provider_id="custom", status_code=500, raw_error="upstream returned (404) Not Found"
    )
    assert payload["error_code"] == "ENDPOINT_NOT_FOUND"
    assert payload["status_code"] == 404

    payload = format_provider_error(
        provider_id="custom", status_code=504, raw_error="proxy timeout: origin returned error 524 after waiting"
    )
    assert payload["error_code"] == "NETWORK_TIMEOUT"
    assert payload["status_code"] == 524
    assert payload["error"] == "网关连接超时"
