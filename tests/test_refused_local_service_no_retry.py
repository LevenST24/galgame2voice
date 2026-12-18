"""Nothing listening on this machine: say so on the first attempt instead of retrying for ~16 seconds."""

import httpx
import pytest

from galgame2voice.adapters import base
from galgame2voice.adapters.base import ChatMessage, should_retry_network_error
from galgame2voice.adapters.llm import anthropic_adapter, openai_adapter
from galgame2voice.utils.error_diagnostics import chat_error_payload
from galgame2voice.utils.http_client import close_shared_async_clients
from tests.test_dead_system_proxy_diagnostics import _closed_local_port

pytest_plugins = ["tests.test_dead_system_proxy_diagnostics"]

MESSAGES = [ChatMessage(role="user", content="你好")]


def _adapter(kind, base_url):
    if kind == "openai":
        return openai_adapter.OpenAICompatibleLLMAdapter(api_key="sk-synthetic", base_url=base_url + "/v1", allow_private=True)
    return anthropic_adapter.AnthropicAdapter(api_key="sk-ant-synthetic", base_url=base_url, allow_private=True)


async def _attempts_until_error(monkeypatch, kind, base_url):
    retries = []

    async def no_wait(log, message, *args, delay):
        retries.append(message % (*args, delay))

    monkeypatch.setattr(base, "_sleep_before_retry", no_wait)
    try:
        with pytest.raises(RuntimeError) as caught:
            async for _ in _adapter(kind, base_url).stream_chat(MESSAGES, model="m", max_retries=3, base_delay=0.01):
                pass
    finally:
        await close_shared_async_clients()
    return 1 + len(retries), caught.value


def _refused(url):
    """The chain httpx raises for a refused connection: ConnectError caused by ConnectionRefusedError."""
    request = httpx.Request("POST", url)
    try:
        try:
            raise ConnectionRefusedError(10061, "No connection could be made because the target machine actively refused it")
        except ConnectionRefusedError as refused:
            raise httpx.ConnectError("All connection attempts failed", request=request) from refused
    except httpx.ConnectError as exc:
        return exc


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
async def test_local_model_service_that_is_not_running_fails_on_the_first_attempt(no_ambient_proxy, monkeypatch, kind, host):
    attempts, error = await _attempts_until_error(monkeypatch, kind, f"http://{host}:{_closed_local_port()}")

    assert attempts == 1
    payload = chat_error_payload(error, provider_id="custom" if kind == "openai" else "anthropic")
    assert payload["error_code"] == "CONNECTION_REFUSED"


async def test_dead_local_system_proxy_fails_on_the_first_attempt(dead_proxy, monkeypatch):
    attempts, error = await _attempts_until_error(monkeypatch, "openai", "https://relay.example.com")

    assert attempts == 1
    assert f"127.0.0.1:{dead_proxy}" in chat_error_payload(error, provider_id="custom")["action_zh"]


def test_only_a_refusal_on_this_machine_or_the_lan_skips_the_retry(no_ambient_proxy):
    local = "http://127.0.0.1:11434/v1/chat/completions"
    lan = "http://192.168.1.20:11434/v1/chat/completions"
    remote = "https://api.example.com/v1/chat/completions"

    assert should_retry_network_error(_refused(local), local) is False
    assert should_retry_network_error(_refused(lan), lan) is False
    # A remote service that refuses may be restarting behind its load balancer.
    assert should_retry_network_error(_refused(remote), remote) is True
    # A local connect timeout is not a refusal: the machine may just be busy loading a model.
    assert should_retry_network_error(httpx.ConnectTimeout("timed out"), local) is True
    assert should_retry_network_error(httpx.ReadTimeout("timed out"), remote) is False
