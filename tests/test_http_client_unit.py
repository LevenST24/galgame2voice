"""Unit tests for galgame2voice.utils.http_client."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from galgame2voice.utils import http_client


def test_normalize_env_proxy():
    assert http_client._normalize_env_proxy("socks://127.0.0.1:1080") == "socks5://127.0.0.1:1080"
    assert http_client._normalize_env_proxy("SOCKS://127.0.0.1:1080") == "socks5://127.0.0.1:1080"
    assert http_client._normalize_env_proxy("http://127.0.0.1:8080") == "http://127.0.0.1:8080"


def test_build_with_fallback_invalid_url():
    calls: list[dict] = []

    def flaky_factory(**kwargs):
        calls.append(kwargs)
        if kwargs.get("trust_env", True):
            raise httpx.InvalidURL("Invalid port: ':1]'")
        return "ok-client"

    assert http_client._build_with_fallback(flaky_factory, {"timeout": 5}) == "ok-client"
    assert calls == [{"timeout": 5}, {"timeout": 5, "trust_env": False}]

    # When trust_env=False is already set, InvalidURL is re-raised
    def always_invalid(**kwargs):
        raise httpx.InvalidURL("bad url")

    with pytest.raises(httpx.InvalidURL):
        http_client._build_with_fallback(always_invalid, {"trust_env": False})


def test_build_with_fallback_value_error(monkeypatch):
    # Non-proxy ValueError is re-raised immediately
    def non_proxy_err(**kwargs):
        raise ValueError("bad timeout")

    with pytest.raises(ValueError, match="bad timeout"):
        http_client._build_with_fallback(non_proxy_err, {})

    # Proxy ValueError retries with safe mounts, and drops mounts if InvalidURL occurs
    monkeypatch.setattr(
        http_client,
        "_safe_env_mounts",
        lambda kw: {"http://": "mock-mount"},
    )
    seen: list[dict] = []

    def proxy_err_factory(**kwargs):
        seen.append(dict(kwargs))
        if "mounts" in kwargs:
            raise httpx.InvalidURL("bad mount")
        if kwargs.get("trust_env", True):
            raise ValueError("Unknown scheme for proxy URL")
        return "recovered"

    assert http_client._build_with_fallback(proxy_err_factory, {}) == "recovered"
    assert seen == [
        {},
        {"trust_env": False, "mounts": {"http://": "mock-mount"}},
        {"trust_env": False},
    ]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("", False),
        ("http://localhost:8000/v1", True),
        ("http://api.localhost/v1", True),
        ("http://printer.local/status", True),
        ("http://127.0.0.1:11434", True),
        ("http://10.0.0.5:8080", True),
        ("http://172.16.0.1:8080", True),
        ("http://192.168.1.10:8080", True),
        ("http://169.254.1.1:8080", True),
        ("http://[::1]:8080", True),
        ("http://[fe80::1]:8080", True),
        ("http://[fd00::1]:8080", True),
        ("http://[::ffff:127.0.0.1]:8080", True),
        ("https://8.8.8.8/dns-query", False),
        ("https://example.com/api", False),
    ],
)
def test_is_local_or_lan_url(url: str, expected: bool):
    assert http_client.is_local_or_lan_url(url) is expected


def test_environment_proxy_for(monkeypatch):
    monkeypatch.setattr(
        httpx._utils,
        "get_environment_proxies",
        lambda: {
            "http://": "socks://127.0.0.1:1080",
            "https://": "bad://[invalid",
            "all://localhost": None,
        },
    )
    assert http_client.environment_proxy_for("http://example.com") == "socks5://127.0.0.1:1080"
    assert http_client.environment_proxy_for("http://localhost:8000") is None
    assert http_client.environment_proxy_for("https://example.com") is None


def test_shared_async_client_lifecycle_and_proxy_rotation(monkeypatch):
    proxy_state = [("http", "http://127.0.0.1:8080")]
    monkeypatch.setattr(http_client, "_current_proxy_key", lambda: tuple(proxy_state))

    created: list[httpx.AsyncClient] = []

    def fake_factory(**kwargs):
        client = httpx.AsyncClient(**kwargs)
        created.append(client)
        return client

    async def run():
        c1 = http_client.get_shared_async_client(factory=fake_factory)
        c2 = http_client.get_shared_async_client(factory=fake_factory)
        assert c1 is c2
        assert len(created) == 1

        # Changing proxy key rotates the client
        proxy_state[0] = ("http", "http://127.0.0.1:9090")
        c3 = http_client.get_shared_async_client(factory=fake_factory)
        assert c3 is not c1
        assert len(created) == 2

        await http_client.close_shared_async_clients()
        assert c1.is_closed
        assert c3.is_closed

    asyncio.run(run())


def test_proxy_environment_is_usable(monkeypatch):
    class GoodClient:
        def close(self):
            pass

    monkeypatch.setattr(httpx, "Client", GoodClient)
    assert http_client.proxy_environment_is_usable() is True

    def bad_client():
        raise httpx.InvalidURL("broken")

    monkeypatch.setattr(httpx, "Client", bad_client)
    assert http_client.proxy_environment_is_usable() is False
