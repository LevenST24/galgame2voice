"""Clash / v2rayN closed while the system proxy still points at its port: say to turn the proxy off."""

import socket
import urllib.request

import pytest

from galgame2voice.adapters.base import ChatMessage
from galgame2voice.adapters.llm.openai_adapter import OpenAICompatibleLLMAdapter
from galgame2voice.utils.http_client import close_shared_async_clients

pytest_plugins = ["tests.test_stream_reply_lines"]

_PROXY_VARS = (
    "NO_PROXY", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
    "all_proxy", "http_proxy", "https_proxy",
)


def _closed_local_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def no_ambient_proxy(monkeypatch):
    for name in _PROXY_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(urllib.request, "getproxies_registry", lambda: {}, raising=False)
    monkeypatch.setattr(urllib.request, "getproxies_macosx_sysconf", lambda: {}, raising=False)

    async def allow(*args, **kwargs):
        return None

    import galgame2voice.security.url_guard as url_guard
    monkeypatch.setattr(url_guard, "assert_llm_url_safe", allow)


@pytest.fixture
def dead_proxy(no_ambient_proxy, monkeypatch):
    port = _closed_local_port()
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{port}")
    return port


async def _chat_error(coordinator_factory, base_url):
    coordinator, _, _ = coordinator_factory()
    coordinator.adapter = OpenAICompatibleLLMAdapter(api_key="k", base_url=base_url, max_retries=0)
    coordinator.messages = [ChatMessage(role="user", content="问题")]
    stream = coordinator.stream()
    events = []
    try:
        async for event in stream:
            events.append(event)
    finally:
        await stream.aclose()
        await close_shared_async_clients()
    errors = [e["data"] for e in events if e.get("event") == "error"]
    assert errors, events
    return errors[0]


async def test_chat_through_dead_system_proxy_says_to_turn_the_proxy_off(dead_proxy, coordinator_factory):
    error = await _chat_error(coordinator_factory, "https://relay.example.com/v1")
    assert error["error_code"] != "CONNECTION_REFUSED"
    assert "系统代理" in error["action_zh"]
    assert f"127.0.0.1:{dead_proxy}" in error["action_zh"]


async def test_connection_test_through_dead_system_proxy_says_to_turn_the_proxy_off(dead_proxy):
    adapter = OpenAICompatibleLLMAdapter(api_key="k", base_url="https://relay.example.com/v1")
    result = await adapter.test_connection(model="m")
    assert result.success is False
    assert result.error_code != "CONNECTION_REFUSED"
    assert "系统代理" in result.diagnostic


async def test_refused_local_model_without_proxy_keeps_the_refused_diagnosis(no_ambient_proxy, coordinator_factory):
    error = await _chat_error(coordinator_factory, f"http://127.0.0.1:{_closed_local_port()}/v1")
    assert error["error_code"] == "CONNECTION_REFUSED"
    assert "系统代理" not in error["action_zh"]


async def test_dead_localhost_system_proxy_still_names_the_proxy(no_ambient_proxy, monkeypatch):
    port = _closed_local_port()
    monkeypatch.setenv("HTTPS_PROXY", f"http://localhost:{port}")
    monkeypatch.setenv("HTTP_PROXY", f"http://localhost:{port}")
    adapter = OpenAICompatibleLLMAdapter(api_key="k", base_url="https://relay.example.com/v1")
    result = await adapter.test_connection(model="m")
    assert result.success is False
    assert result.error == "代理连接失败"
    assert f"localhost:{port}" in result.diagnostic


async def test_unsupported_socks4_proxy_does_not_shadow_active_dead_proxy(no_ambient_proxy, monkeypatch):
    from galgame2voice.utils.http_client import environment_proxy_for

    ignored_port = _closed_local_port()
    active_dead_port = _closed_local_port()
    monkeypatch.setenv("HTTPS_PROXY", f"socks4://127.0.0.1:{ignored_port}")
    assert environment_proxy_for("https://relay.example.com/v1/models") is None

    monkeypatch.setenv("ALL_PROXY", f"http://127.0.0.1:{active_dead_port}")
    adapter = OpenAICompatibleLLMAdapter(api_key="k", base_url="https://relay.example.com/v1")
    result = await adapter.test_connection(model="m")
    assert result.success is False
    assert result.error == "代理连接失败"
    assert f"127.0.0.1:{active_dead_port}" in result.diagnostic
    assert f"127.0.0.1:{ignored_port}" not in result.diagnostic


def test_ipv6_dead_proxy_formats_host_with_brackets(no_ambient_proxy, monkeypatch):
    import httpx
    from galgame2voice.utils.error_diagnostics import diagnose_llm_error

    monkeypatch.setenv("HTTPS_PROXY", "http://[::1]:7890")
    exc = httpx.ConnectError(
        "Connection refused",
        request=httpx.Request("GET", "https://relay.example.com/v1/models"),
    )
    diag = diagnose_llm_error(exc)
    assert diag.message == "代理连接失败"
    assert "[::1]:7890" in diag.guidance