"""Connections to providers: silent or missing local services, system proxies, shared clients, early opening."""

import asyncio
import contextlib
import os
import socket
import urllib.request

import httpx
import pytest

from galgame2voice.adapters import base
from galgame2voice.adapters.llm import connection_prewarm
from galgame2voice.adapters.registry import get_llm_adapter
from galgame2voice.utils import http_client
from galgame2voice.utils.error_diagnostics import chat_error_payload, diagnose_llm_error
from tests.llm_support import HI, REPLY, app, chat, only, save_active, slept, sse

KINDS = pytest.mark.parametrize("kind", ["openai", "anthropic"])
REMOTE = "https://relay.example.com/v1"


@pytest.fixture(autouse=True)
def proxies(monkeypatch):
    """No proxy at first; call it to set the variables, as a proxy tool or the shell would."""
    for name in [name for name in os.environ if name.lower().endswith("_proxy")]:
        monkeypatch.delenv(name, raising=False)
    # Without the variables urllib falls back to the Windows or macOS system proxy.
    for name in ("getproxies_registry", "getproxies_macosx_sysconf"):
        monkeypatch.setattr(urllib.request, name, lambda: {}, raising=False)

    def use(**values):
        for name, value in values.items():
            monkeypatch.setenv(name, value)
    return use


def _closed_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def _read(kind, base_url, **kwargs):
    adapter = get_llm_adapter("siliconflow" if kind == "openai" else kind, "sk-synthetic", base_url, **kwargs)
    return "".join([token async for token in adapter.stream_chat(HI, model="m")])


@pytest.fixture
async def serve():
    """Starts a real local server. ``answer(head)`` gives the bytes to send, or None to stay silent."""
    opened = []

    async def start(answer):
        seen, writers = [], []

        async def handle(reader, writer):
            writers.append(writer)
            opened.append(writer)
            with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
                while True:
                    head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
                    await reader.readexactly(int(head.partition("content-length: ")[2].partition("\r\n")[0] or 0))
                    seen.append(head)
                    writer.write(answer(head) or b"")

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        opened.append(server)
        return f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}", seen, writers
    yield start
    for each in opened:
        each.close()


def _http(body, content_type="text/event-stream", status="200 OK"):
    head = f"HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nContent-Length: {len(body)}\r\n\r\n"
    return head.encode() + body


# --- Local services ------------------------------------------------------------------------------------------------

@KINDS
@pytest.mark.parametrize("start", [None, b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                                         b"Transfer-Encoding: chunked\r\n\r\n"], ids=["silent", "headers only"])
async def test_a_model_that_is_still_loading_is_asked_once(monkeypatch, slept, serve, kind, start):
    monkeypatch.setattr(base, "STREAM_READ_TIMEOUT_S", 0.3)
    url, seen, _ = await serve(lambda head: start)
    with pytest.raises(RuntimeError) as caught:
        await asyncio.wait_for(_read(kind, url, allow_private=True), 20)
    assert (len(seen), slept) == (1, [])
    payload = chat_error_payload(caught.value, provider_id=kind)
    assert payload["error_code"] == "NETWORK_TIMEOUT" and "本机模型响应超时" in payload["error"]


@KINDS
@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
async def test_a_local_service_that_is_not_running_is_told_at_once(slept, kind, host):
    with pytest.raises(RuntimeError) as caught:
        await _read(kind, f"http://{host}:{_closed_port()}/v1", allow_private=True)
    payload = chat_error_payload(caught.value, provider_id="custom")
    assert (payload["error_code"], slept) == ("CONNECTION_REFUSED", [])
    assert "本机模型服务未启动" in payload["summary_zh"] and "Ollama" in payload["action_zh"]


def test_a_refusal_on_both_addresses_of_localhost_names_the_local_service():
    class Both(Exception):  # Windows tries IPv6 and IPv4 and gives an exception group.
        exceptions = (ConnectionRefusedError("积极拒绝"), ConnectionRefusedError("积极拒绝"))

    error = httpx.ConnectError("All failed", request=httpx.Request("GET", "http://localhost:11434/v1"))
    error.__cause__ = Both()
    assert diagnose_llm_error(error).message == "本机模型服务未启动"
    assert base.should_retry_network_error(error, "http://localhost:11434/v1") is False


def test_local_and_lan_addresses():
    local = ["http://mac.local:1/v1", "http://10.0.0.5:8000/v1", "http://[::1]:8000/v1", "http://[::ffff:127.0.0.1]"]
    remote = ["", "https://api.openai.com/v1", "https://198.18.0.1/v1", "http://[fc00::1]/v1"]
    assert [url for url in local + remote if http_client.is_local_or_lan_url(url)] == local


# --- Proxies -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
async def test_a_closed_proxy_program_is_named_in_the_hint(proxies, slept, host):
    """Clash or v2rayN was closed while the system proxy still points at its port."""
    port = _closed_port()
    # An unsupported entry is ignored, so it must not be the one that gets named.
    proxies(HTTPS_PROXY="socks4://127.0.0.1:9", ALL_PROXY=f"http://{host}:{port}")
    with pytest.raises(RuntimeError) as caught:
        await _read("openai", REMOTE)
    result = await get_llm_adapter("custom", "k", REMOTE).test_connection()
    assert (result.success, result.error, slept) == (False, "代理连接失败", [])
    for hint in (chat_error_payload(caught.value)["action_zh"], result.diagnostic):
        assert f"系统代理（或代理环境变量）指向 {host}:{port}" in hint


async def test_local_services_are_reached_past_a_dead_proxy(proxies, serve):
    proxies(**dict.fromkeys(("HTTP_PROXY", "ALL_PROXY"), f"http://127.0.0.1:{_closed_port()}"))
    models = _http(b'{"data":[{"id":"local-m"}],"content":[{"type":"text","text":"ok"}]}', "application/json")
    url, _, _ = await serve(
        lambda head: _http(sse("openai", "ok").content) if "/chat/completions" in head else models)
    adapter = get_llm_adapter("custom", "k", f"{url}/v1", allow_private=True)
    assert (await adapter.test_connection()).models == ["local-m"] == await adapter.list_models()
    assert "".join([token async for token in adapter.stream_chat(HI, model="local-m")]) == "ok"
    assert (await get_llm_adapter("anthropic", "k", url, allow_private=True).test_connection()).success is True


def _proxy_of(client, url="https://api.openai.com/v1"):
    proxy = getattr(client._transport_for_url(httpx.URL(url))._pool, "_proxy_url", None)
    return proxy and (proxy.scheme, proxy.port)


async def test_odd_proxy_settings_do_not_break_every_request(proxies):
    good = "http://127.0.0.1:10808"
    # httpx refuses to build any client while NO_PROXY holds a bracketed IPv6 address.
    proxies(HTTPS_PROXY=good, NO_PROXY="localhost,[::1]")
    assert http_client.proxy_environment_is_usable() is False
    async with http_client.create_async_client(timeout=10.0) as client:
        assert client.trust_env is False and client.timeout.connect == 10.0
    proxies(NO_PROXY="example.com")
    assert http_client.proxy_environment_is_usable() is True
    async with http_client.create_async_client() as client:
        assert client.trust_env is True and _proxy_of(client) == (b"http", 10808)
    # ALL_PROXY=socks://… is what some proxy tools write; the usable entries keep working.
    proxies(ALL_PROXY="socks://127.0.0.1:1080", HTTP_PROXY="ftp://127.0.0.1:1")
    async with http_client.create_async_client(limits=httpx.Limits(max_connections=5)) as client:
        assert _proxy_of(client) == (b"http", 10808)
        assert _proxy_of(client, "https://a.example.com") is None
    assert http_client.environment_proxy_for("ws://x.org") == "socks5://127.0.0.1:1080"
    assert http_client.environment_proxy_for("https://a.example.com") is None
    proxies(NO_PROXY="[::1]")
    async with http_client.create_async_client() as client:
        assert client.trust_env is False


# --- Shared clients ------------------------------------------------------------------------------------------------

async def test_one_client_serves_all_turns_until_the_proxy_changes(monkeypatch, proxies, serve):
    url, _, writers = await serve(lambda head: b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nhi")
    first = http_client.get_shared_async_client()
    assert http_client.get_shared_async_client() is first
    async with first.stream("GET", url) as reply:
        system_proxy = {"https": "http://127.0.0.1:7890"}
        monkeypatch.setattr(urllib.request, "getproxies_registry", lambda: system_proxy, raising=False)
        assert http_client.get_shared_async_client() is not first
        proxies(HTTPS_PROXY="http://127.0.0.1:7891")
        second = http_client.get_shared_async_client()
        assert _proxy_of(second) == (b"http", 7891)
        await asyncio.sleep(0.05)
        assert not first.is_closed, "a reply still being read keeps its connection"
        writers[0].write(b"!!")
        assert await reply.aread() == b"hi!!"
    for _ in range(100):
        if first.is_closed:
            break
        await asyncio.sleep(0.05)
    assert first.is_closed and not second.is_closed
    proxies(HTTPS_PROXY="http://127.0.0.1:7892")
    third = http_client.get_shared_async_client()
    await http_client.close_shared_async_clients()
    assert second.is_closed and third.is_closed


@KINDS
async def test_the_message_uses_the_connection_opened_while_typing(app, monkeypatch, serve, kind):
    monkeypatch.setattr(connection_prewarm, "is_local_or_lan_url", lambda url: False)
    url, seen, connections = await serve(
        lambda head: _http(b"", status="404 Not Found") if head.startswith("head ") else _http(sse(kind, REPLY).content))

    async def typing():
        response = await app.post("/api/chat/prepare")
        assert (response.status_code, response.json()) == (200, {"status": "ok"})
        await asyncio.gather(*connection_prewarm._tasks)

    await app.post("/api/config", json={"allow_private_llm_endpoints": True})
    await save_active(app, "siliconflow" if kind == "openai" else kind, url)
    await typing()
    assert len(seen) == 1 and seen[0].startswith("head / http/1.1")
    assert "secret" not in seen[0], "the key is not sent before there is a message"
    assert only(await chat(app), "done")[0]["chinese"] == "你好呀"
    assert (len(seen), len(connections)) == (2, 1)
    # A dead address is the message's problem to report. Nothing is opened for a local service or without a key.
    await save_active(app, "siliconflow", f"http://127.0.0.1:{_closed_port()}/v1")
    await typing()
    await save_active(app, "siliconflow", url)
    monkeypatch.setattr(connection_prewarm, "is_local_or_lan_url", http_client.is_local_or_lan_url)
    await typing()
    await app.post("/api/providers/gemini/activate")
    await typing()
    assert len(seen) == 2
