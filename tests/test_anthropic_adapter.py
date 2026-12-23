"""AnthropicAdapter: /v1/messages payload rules, reasoning_effort mapping, base URL forms and empty-key fast-fail."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from galgame2voice.adapters.base import ChatMessage, MissingApiKeyError
from galgame2voice.adapters.llm.anthropic_adapter import AnthropicAdapter
from galgame2voice.utils.error_diagnostics import chat_error_payload

_SAMPLING = ("temperature", "top_p", "frequency_penalty", "presence_penalty")


def _client(json_body=None, text='{"content": [{"type": "text", "text": "Hi"}]}'):
    resp = MagicMock(status_code=200, text=text)
    resp.json.return_value = json_body if json_body is not None else {"content": [{"type": "text", "text": "Hi"}]}
    return AsyncMock(post=AsyncMock(return_value=resp))


@pytest.mark.parametrize(("messages", "expected_system", "expected"), [
    pytest.param([("user", "First question"), ("user", "Second question immediately after")], None,
                 [("user", "First question\n\nSecond question immediately after")], id="consecutive_user_merged"),
    pytest.param([("user", "Hello"), ("assistant", "Part 1"), ("assistant", "Part 2")], None,
                 [("user", "Hello"), ("assistant", "Part 1\n\nPart 2")], id="consecutive_assistant_merged"),
    pytest.param([("user", "   ")], None, [("user", "...")], id="empty_content_sanitized"),
    pytest.param([("assistant", "Welcome!")], None, [("user", "Hello"), ("assistant", "Welcome!")], id="leading_assistant_gets_greeting"),
    pytest.param([("system", "You are a helpful galgame narrator."), ("user", "Hello")], "You are a helpful galgame narrator.",
                 [("user", "Hello")], id="system_prompt_to_top_level"),
])
def test_payload_messages_follow_anthropic_rules(messages, expected_system, expected):
    payload = AnthropicAdapter(api_key="sk-ant-test")._prepare_anthropic_payload([ChatMessage(role=r, content=c) for r, c in messages])
    assert [(m["role"], m["content"]) for m in payload["messages"]] == expected
    if expected_system is not None:
        assert payload["system"] == expected_system


@pytest.mark.parametrize("stream", [False, True])
async def test_request_payload_omits_temperature_top_p_and_penalties(stream):
    client = _client(text=(
        'event: content_block_delta\n'
        'data: {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hi"}}\n\n'
        'event: message_delta\n'
        'data: {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}\n\n'
        'event: message_stop\n'
        'data: {"type": "message_stop"}\n\n'
    ) if stream else '{"content": [{"type": "text", "text": "Hi"}]}')
    adapter = AnthropicAdapter(api_key="sk-ant-test")
    kwargs = dict(temperature=0.7, top_p=1.0, frequency_penalty=0.0, presence_penalty=0.0, client_override=client)
    messages = [ChatMessage(role="user", content="Hello")]
    if stream:
        assert [chunk async for chunk in adapter.stream_chat(messages, **kwargs)] == ["Hi"]
    else:
        assert (await adapter.chat(messages, **kwargs)).content == "Hi"
    sent_payload = client.post.call_args.kwargs["json"]
    for key in _SAMPLING:
        assert key not in sent_payload


async def test_top_p_without_temperature_is_omitted_too():
    adapter = AnthropicAdapter(api_key="sk-ant-test")
    messages = [ChatMessage(role="user", content="Hello")]
    payload = adapter._prepare_anthropic_payload(messages, temperature=None, top_p=0.9)
    assert "temperature" not in payload and "top_p" not in payload
    client = _client()
    await adapter.chat(messages, top_p=0.85, client_override=client)
    sent_payload = client.post.call_args.kwargs["json"]
    assert "temperature" not in sent_payload and "top_p" not in sent_payload


async def test_claude_5_5_payload_omits_sampling_and_maps_reasoning_effort():
    adapter = AnthropicAdapter(api_key="sk-ant-test", reasoning_effort="high")
    msgs = [ChatMessage(role="user", content="Hello")]
    sonnet = adapter._prepare_anthropic_payload(
        msgs, model="claude-sonnet-5-5", temperature=0.7, top_p=1.0, top_k=5,
        frequency_penalty=0, presence_penalty=0, reasoning_effort="none",
    )
    for key in (*_SAMPLING, "top_k", "reasoning_effort"):
        assert key not in sonnet
    assert (sonnet["thinking"], sonnet["output_config"]) == ({"type": "between_tools"}, {"effort": "low"})

    haiku = adapter._prepare_anthropic_payload(msgs, model="claude-haiku-5-5", reasoning_effort="none")
    assert (haiku["thinking"], haiku["output_config"]) == ({"type": "disabled"}, {"effort": "low"})
    opus = adapter._prepare_anthropic_payload(msgs, model="claude-opus-5-5", reasoning_effort="none")
    assert "thinking" not in opus and opus["output_config"] == {"effort": "low"}
    medium = adapter._prepare_anthropic_payload(msgs, model="claude-sonnet-5-5", reasoning_effort="medium")
    assert medium["output_config"] == {"effort": "medium"} and "thinking" not in medium
    unset = adapter._prepare_anthropic_payload(msgs, model="claude-sonnet-5-5", reasoning_effort=None)
    assert "output_config" not in unset and "thinking" not in unset

    adapter.client_override = _client({"content": [{"type": "thinking", "thinking": "."}], "stop_reason": "max_tokens"}, text="{}")
    probe = await adapter.test_connection(model="claude-opus-5-5")
    sent = adapter.client_override.post.call_args.kwargs["json"]
    assert probe.success is True
    assert (sent["max_tokens"], sent["output_config"]) == (64, {"effort": "low"})


async def test_connection_lists_a_tested_model_outside_the_sample_list():
    """A model that just answered the probe must be in the returned list, or the UI calls it missing."""
    adapter = AnthropicAdapter(api_key="sk-ant-test")
    adapter.client_override = _client({"content": [{"type": "text", "text": "Hi"}], "stop_reason": "end_turn"}, text="{}")
    probe = await adapter.test_connection(model="claude-3-5-haiku-20241022")
    assert probe.success is True
    assert probe.models[0] == "claude-3-5-haiku-20241022"
    assert "claude-sonnet-5-5" in probe.models
    assert (await adapter.test_connection(model="claude-sonnet-5-5")).models == await adapter.list_models()


@pytest.mark.parametrize(("base_url", "expected"), [
    # The form Anthropic-compatible services publish for the official SDK, without /v1.
    ("https://api.deepseek.com/anthropic", "https://api.deepseek.com/anthropic/v1/messages"),
    ("https://api.anthropic.com", "https://api.anthropic.com/v1/messages"),
    ("https://api.anthropic.com/", "https://api.anthropic.com/v1/messages"),
    # Forms that already worked stay the same.
    ("https://api.anthropic.com/v1", "https://api.anthropic.com/v1/messages"),
    ("https://api.anthropic.com/v1/", "https://api.anthropic.com/v1/messages"),
    ("https://proxy.example.com/v1/messages", "https://proxy.example.com/v1/messages"),
])
async def test_chat_posts_to_v1_messages(base_url, expected):
    client = _client({"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn"})
    await AnthropicAdapter(api_key="sk-ant-test", base_url=base_url).chat(
        messages=[ChatMessage(role="user", content="Hi")], client_override=client, max_retries=0,
    )
    assert client.post.call_args.args[0] == expected


@pytest.mark.parametrize("empty_key", ["", "   ", None])
async def test_empty_api_key_fails_fast_without_network_request(empty_key, monkeypatch):
    """chat(), stream_chat() and test_connection() with an empty key fail before any network or DNS call."""
    network_calls = []

    def _fail_network(*args, **kwargs):
        network_calls.append(args)
        raise AssertionError("Network call attempted with missing API key")

    monkeypatch.setattr("galgame2voice.adapters.llm.anthropic_adapter.create_async_client", _fail_network)
    monkeypatch.setattr("galgame2voice.security.url_guard.assert_llm_url_safe", _fail_network)
    adapter = AnthropicAdapter(api_key=empty_key)
    messages = [ChatMessage(role="user", content="Hi")]
    is_configured = bool(str(empty_key or "").strip())

    with pytest.raises(MissingApiKeyError) as chat_exc:
        await adapter.chat(messages=messages, model="claude-3-5-sonnet-20241022")
    with pytest.raises(MissingApiKeyError) as stream_exc:
        async for _ in adapter.stream_chat(messages=messages, model="claude-3-5-sonnet-20241022"):
            pass
    for exc_info in (chat_exc, stream_exc):
        assert "api key is not configured" in str(exc_info.value).lower()
        payload = chat_error_payload(exc_info.value, provider_id="anthropic", api_key_configured=is_configured)
        assert payload["error_code"] == "API_KEY_MISSING"
        assert "Anthropic Claude" in payload["error"]
    payload = chat_error_payload(chat_exc.value, provider_id="anthropic", api_key_configured=is_configured)
    assert "请到「设置中心 → 对话模型」填写 API 密钥，点「保存并启用此模型」后再试" in payload["error"]
    payload_default = chat_error_payload(chat_exc.value, provider_id="anthropic")
    assert payload_default["error_code"] == "API_KEY_MISSING"
    assert "Anthropic Claude" in payload_default["error"]

    res = await adapter.test_connection(model="claude-3-5-sonnet-20241022")
    assert (res.success, res.message, res.latency_ms) == (False, "Authentication failed: Invalid API key", None)
    assert network_calls == []


@pytest.mark.parametrize(("model", "stable", "marked"), [
    ("claude-sonnet-5-5", 4, True), ("anthropic/claude-opus-4.8", 4, True),
    ("deepseek-chat", 4, False), ("claude-sonnet-5-5", 0, False),
])
def test_only_claude_gets_the_unchanging_start_marked_for_its_cache(model, stable, marked):
    system = ChatMessage(role="system", content="固定人设\n\n【记忆】喜欢猫", stable_chars=stable)
    payload = AnthropicAdapter(api_key="sk-ant-test")._prepare_anthropic_payload(
        [system, ChatMessage(role="user", content="Hi")], model=model
    )
    assert payload["system"] == ([
        {"type": "text", "text": "固定人设", "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": "\n\n【记忆】喜欢猫"},
    ] if marked else system.content)
    assert "stable_chars" not in system.model_dump(), "other adapters never send it"


def test_a_prompt_that_never_changes_is_one_marked_block():
    payload = AnthropicAdapter(api_key="sk-ant-test")._prepare_anthropic_payload(
        [ChatMessage(role="system", content="固定人设", stable_chars=4), ChatMessage(role="user", content="Hi")],
        model="claude-sonnet-5-5",
    )
    assert payload["system"] == [{"type": "text", "text": "固定人设", "cache_control": {"type": "ephemeral"}}]
