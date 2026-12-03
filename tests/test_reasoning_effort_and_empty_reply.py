"""reasoning_effort storage, API and per-provider payloads, and how empty, cancelled or filtered replies end."""

import asyncio
from contextlib import asynccontextmanager
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import httpx
from httpx import ASGITransport, AsyncClient, Response
from pydantic import ValidationError
import pytest

from galgame2voice.adapters.base import configured_reasoning_effort, validate_stream_completion
from galgame2voice.adapters.llm import MoonshotLLMAdapter, OpenAILLMAdapter
from galgame2voice.adapters.llm.anthropic_adapter import AnthropicAdapter
from galgame2voice.adapters.llm.gemini_adapter import GeminiLLMAdapter
from galgame2voice.adapters.llm.openai_adapter import OpenAICompatibleLLMAdapter
from galgame2voice.adapters.registry import get_llm_adapter
from galgame2voice.database import crud
from galgame2voice.database.migrations import CURRENT_SCHEMA_VERSION, _add_column_if_missing, run_schema_migrations
from galgame2voice.database.models import MessageCreate, ProviderCreate, ProviderUpdate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.services.chat_pipelines.llm_pipeline import LlmStreamPipeline
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator
from galgame2voice.utils.error_diagnostics import (
    CONTENT_FILTER_FINISH_REASONS,
    EMPTY_REPLY_CONTENT_FILTERED,
    EMPTY_REPLY_DEFAULT,
    EMPTY_REPLY_STOPPED_ON_LENGTH,
    STREAM_TRUNCATED_CONTENT_FILTERED,
    STREAM_TRUNCATED_ON_LENGTH,
    EmptyReplyError,
    StreamIncompleteError,
    StreamTruncatedError,
    chat_error_payload,
    diagnose_llm_error,
)
from tests.test_stream_reply_lines import coordinator_factory as coordinator_factory

MSGS = [{"role": "user", "content": "hi"}]


async def _run_coordinator_case(db_file, session_id, prompt, stream_chat, *, last_finish_reason=None, cancel_event=None):
    await init_db(db_file)
    async with get_db(str(db_file)) as conn:
        user_msg = await crud.add_message(conn, MessageCreate(session_id=session_id, role="user", content_chinese=prompt))
    adapter_kwargs = {"stream_chat": stream_chat, "api_key": "synthetic"}
    if last_finish_reason is not None:
        adapter_kwargs["last_finish_reason"] = last_finish_reason
    coordinator = StreamCoordinator(
        adapter=SimpleNamespace(**adapter_kwargs), messages=[], model_name="test", actual_provider_id="custom",
        session_id=session_id, prompt=prompt, user_msg=user_msg, db_path=str(db_file), cancel_event=cancel_event,
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "gentle"})),
        tts_service=None, concat_wav_fn=lambda *args: True,
    )
    return [e async for e in coordinator]


@asynccontextmanager
async def _mock_probe_client():
    probed = []

    def handler(req):
        probed.append(json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        yield client, probed


async def _probe(adapter, client, model, provider_id):
    await adapter._probe_chat_fallback(client, model, {}, provider_id, time.perf_counter())


async def _no_tokens(*args, **kwargs):
    if False:
        yield ""


async def test_migration_adds_reasoning_effort_column_idempotently(tmp_path):
    """The reasoning_effort column is added idempotently without bumping user_version."""
    async def columns(conn):
        return [row[1] for row in await (await conn.execute("PRAGMA table_info(providers);")).fetchall()]

    async with aiosqlite.connect(tmp_path / "test_migration.db") as conn:
        conn.row_factory = aiosqlite.Row
        await conn.execute("CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT);")
        for _ in range(2):
            await _add_column_if_missing(conn, "providers", "reasoning_effort", "TEXT DEFAULT NULL")
            await conn.commit()
            assert "reasoning_effort" in await columns(conn)
        await conn.execute("INSERT INTO providers (id, name) VALUES ('p1', 'Provider 1');")
        await conn.commit()
        assert (await (await conn.execute("SELECT reasoning_effort FROM providers WHERE id = 'p1';")).fetchone())[0] is None

    async with aiosqlite.connect(tmp_path / "fresh_migration.db") as conn:
        conn.row_factory = aiosqlite.Row
        await run_schema_migrations(conn)
        assert "reasoning_effort" in await columns(conn)
        await run_schema_migrations(conn)
        assert CURRENT_SCHEMA_VERSION == 7
        assert (await (await conn.execute("PRAGMA user_version")).fetchone())[0] == 7
        # Upgrade an installed v7 database without changing its version or rows.
        await conn.execute("ALTER TABLE providers DROP COLUMN reasoning_effort")
        await conn.execute("INSERT INTO providers (id, name, api_base_url, chat_model) VALUES ('legacy', 'Existing', 'https://example.com', 'test')")
        await run_schema_migrations(conn)
        await run_schema_migrations(conn)
        assert (await (await conn.execute("SELECT reasoning_effort FROM providers WHERE id='legacy'")).fetchone())[0] is None
        assert (await (await conn.execute("PRAGMA user_version")).fetchone())[0] == 7


def test_provider_model_validation():
    def create(value):
        return ProviderCreate(id="p", name="P", api_base_url="https://api.test.com/v1", chat_model="gpt-4o", reasoning_effort=value)

    for valid_val in (None, "none", "low", "medium", "high"):
        assert create(valid_val).reasoning_effort == valid_val
    for invalid_val in ("minimal", "extreme", "LOW", "max", 123):
        with pytest.raises(ValidationError):
            create(invalid_val)
    assert ProviderUpdate(reasoning_effort="high").reasoning_effort == "high"
    with pytest.raises(ValidationError):
        ProviderUpdate(reasoning_effort="unsupported")


async def test_provider_crud_operations(tmp_path):
    """CRUD keeps reasoning_effort when it is omitted and clears it on an explicit None."""
    db_file = tmp_path / "crud.db"
    await init_db(db_file)
    async with get_db(str(db_file)) as conn:
        created = await crud.create_provider(conn, ProviderCreate(
            id="prov_test", name="Prov Test", provider_type="openai", api_base_url="https://api.test.com/v1",
            api_key="sk-secret123", chat_model="gpt-4o", reasoning_effort="low",
        ))
        assert created.reasoning_effort == "low"
        assert (await crud.get_provider(conn, "prov_test")).reasoning_effort == "low"
        renamed = await crud.update_provider(conn, "prov_test", ProviderUpdate(name="Prov Renamed"))
        assert (renamed.name, renamed.reasoning_effort) == ("Prov Renamed", "low")
        assert (await crud.update_provider(conn, "prov_test", ProviderUpdate(reasoning_effort=None))).reasoning_effort is None
        assert (await crud.get_provider_raw(conn, "prov_test")).reasoning_effort is None
        assert (await crud.update_provider(conn, "prov_test", ProviderUpdate(reasoning_effort="high"))).reasoning_effort == "high"


async def test_provider_api_endpoints():
    """The provider API round-trips reasoning_effort and answers 422 for invalid values."""
    def payload(provider_id="api_test_p", name="API Test", api_key="sk-12345678", **extra):
        return {"id": provider_id, "name": name, "api_base_url": "https://api.test.com/v1", "api_key": api_key, "chat_model": "test-model", **extra}

    async def effort_after(resp):
        assert resp.status_code == 200
        return resp.json()["provider"]["reasoning_effort"]

    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as client:
        assert await effort_after(await client.post("/api/providers", json=payload(reasoning_effort="medium"))) == "medium"
        assert await effort_after(await client.get("/api/providers/api_test_p")) == "medium"
        list_resp = await client.get("/api/providers")
        assert list_resp.status_code == 200
        assert next(x for x in list_resp.json()["providers"] if x["id"] == "api_test_p")["reasoning_effort"] == "medium"
        renamed = payload(name="API Test Renamed", api_key="sk-****5678")
        assert await effort_after(await client.post("/api/providers", json=renamed)) == "medium"
        assert await effort_after(await client.post("/api/providers", json={**renamed, "reasoning_effort": None})) is None

        assert (await client.post("/api/providers", json=payload("bad_p", "Bad Provider", reasoning_effort="minimal"))).status_code == 422
        assert (await client.put("/api/providers/api_test_p", json={"reasoning_effort": "minimal"})).status_code == 422
        assert (await client.get("/api/providers/api_test_p")).json()["provider"]["reasoning_effort"] is None

        # An explicit null on a new Gemini overrides the preset's low default.
        assert await effort_after(await client.post("/api/providers", json={"id": "gemini", "reasoning_effort": None})) is None


async def test_llm_pipeline_and_coordinator_forward_reasoning_effort():
    captured_kwargs = {}

    async def mock_stream_chat(*args, **kwargs):
        captured_kwargs.update(kwargs)
        yield "token"

    adapter = SimpleNamespace(stream_chat=mock_stream_chat, api_key="synthetic", reasoning_effort="low")
    pipe = LlmStreamPipeline(adapter=adapter, messages=[], model_name="test", reasoning_effort="low")
    assert [t async for t in pipe.stream_tokens()] == ["token"]
    assert captured_kwargs.get("reasoning_effort") == "low"

    # The coordinator takes reasoning_effort from the adapter when none is passed.
    coord = StreamCoordinator(
        tts_service=None, db_path="", metrics_collector=None, affection_service=None, adapter=adapter,
        messages=[], model_name="test", actual_provider_id="custom", session_id="sess_re", prompt="hello",
    )
    assert coord.reasoning_effort == "low"


async def test_streaming_cancellation_stays_cancelled(tmp_path):
    """A user cancel before any content ends with done truncated: True, not an empty_reply error."""
    cancel_event = asyncio.Event()

    async def cancel_tokens(*args, **kwargs):
        cancel_event.set()
        if False:
            yield ""

    events = await _run_coordinator_case(tmp_path / "stream_cancel.db", "cancel_sess", "取消测试", cancel_tokens, cancel_event=cancel_event)
    assert events[-1]["event"] == "done"
    assert events[-1]["data"]["truncated"] is True
    assert not any(e["event"] == "error" for e in events)


def test_diagnose_llm_error_unsupported_parameter():
    """HTTP 400 parameter errors are PARAMETER_NOT_SUPPORTED, not an API key failure."""
    res_gemini = diagnose_llm_error("Thinking level MINIMAL is not supported for this model", status_code=400, provider_id="gemini")
    assert res_gemini.error_code == "PARAMETER_NOT_SUPPORTED"
    assert "思考强度" in res_gemini.guidance
    assert "API Key" not in res_gemini.message
    res_openai = diagnose_llm_error("Invalid parameter: 'reasoning_effort'", status_code=400, provider_id="openai")
    assert res_openai.error_code == "PARAMETER_NOT_SUPPORTED"
    assert "思考强度" in res_openai.guidance
    # Anthropic rejects unknown top-level fields.
    assert diagnose_llm_error("reasoning_effort: Extra inputs are not permitted", status_code=400, provider_id="anthropic").error_code == "PARAMETER_NOT_SUPPORTED"
    # A genuine API key error on Gemini is still a key error.
    assert diagnose_llm_error("API key not valid. Please pass a valid API key.", status_code=400, provider_id="gemini").error_code == "GEMINI_KEY_INVALID"


def _assert_effort(payload, effort):
    assert payload.get("reasoning_effort") == effort
    assert ("reasoning_effort" in payload) == (effort is not None)


@pytest.mark.parametrize("effort", [None, "none", "low", "medium", "high"])
async def test_all_request_builders_forward_only_configured_effort(effort):
    captured = []

    async def tokens(*args, **kwargs):
        captured.append(kwargs)
        yield "content"

    adapter = SimpleNamespace(reasoning_effort=effort, stream_chat=tokens)
    pipeline = LlmStreamPipeline(adapter=adapter, messages=[], model_name="test", reasoning_effort=effort)
    assert [token async for token in pipeline.stream_tokens()] == ["content"]
    for kwargs in captured:
        if effort is None:
            assert "reasoning_effort" not in kwargs
        else:
            assert kwargs["reasoning_effort"] == effort

    # Qwen forwards the configured effort unchanged; Gemini and xAI translate "none" (see their own tests).
    configured = get_llm_adapter(ProviderCreate(id="qwen", name="Qwen", reasoning_effort=effort,
                                               api_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1", chat_model="test"))
    _assert_effort(configured._build_payload([], "test"), effort)


@pytest.mark.parametrize("effort", [None, "low"])
def test_native_adapter_forwards_only_configured_effort(effort):
    adapter = AnthropicAdapter(api_key="synthetic", reasoning_effort=effort)
    payload = adapter._prepare_anthropic_payload([])
    assert "reasoning_effort" not in payload
    assert payload.get("output_config") == ({"effort": effort} if effort else None)
    assert "output_config" not in adapter._prepare_anthropic_payload([], reasoning_effort=None)


@pytest.mark.parametrize(("raw", "expected"), [
    ("", EMPTY_REPLY_DEFAULT),
    ('{"chinese":"  ","japanese":""}', EMPTY_REPLY_DEFAULT),
    ('{"lines":[]}', EMPTY_REPLY_DEFAULT),
    ('{"lines":[{"zh":"未完成', EMPTY_REPLY_STOPPED_ON_LENGTH),
])
async def test_empty_parsed_stream_uses_shared_coordinator_fake(coordinator_factory, raw, expected):
    async def tokens(*args, **kwargs):
        yield raw

    coordinator, _, database = coordinator_factory(tokens=tokens)
    events = [event async for event in coordinator]
    assert events[-1] == {"event": "error", "data": chat_error_payload(EmptyReplyError(expected))}
    assert not any(event["event"] == "done" for event in events)
    coordinator.metrics_collector.record_chat_turn.assert_not_awaited()
    coordinator.affection_service.handle_turn_affection.assert_not_awaited()
    async with get_db(database) as conn:
        assert await crud.get_recent_messages(conn, "lines") == []


@pytest.mark.parametrize("effort", [None, "low"])
async def test_real_adapter_stream_retains_length_finish_without_text(coordinator_factory, effort):
    frame = {"choices": [{"delta": {}, "finish_reason": "length"}]}
    response = SimpleNamespace(status_code=200, text=f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n")
    client = SimpleNamespace(post=AsyncMock(return_value=response))
    adapter = GeminiLLMAdapter(api_key="synthetic", reasoning_effort=effort)
    coordinator, _, database = coordinator_factory()
    coordinator.adapter = adapter
    # Exercise the real adapter's HTTP payload and SSE decoding with no live network.
    original = adapter.stream_chat

    async def stream(*args, **kwargs):
        async for token in original(*args, **kwargs, client_override=client):
            yield token

    adapter.stream_chat = stream
    events = [event async for event in coordinator]
    assert (events[-1]["data"]["error"], events[-1]["data"]["kind"]) == (EMPTY_REPLY_STOPPED_ON_LENGTH, "empty_reply")
    _assert_effort(client.post.call_args.kwargs["json"], effort)
    async with get_db(database) as conn:
        assert await crud.get_recent_messages(conn, "lines") == []


@pytest.mark.parametrize(("text", "status", "provider"), [
    ("API key not valid for reasoning model", 400, "gemini"),
    ("model thinking-model not found", 404, "openai"),
    ("reasoning_effort unsupported: quota exceeded", 429, "openai"),
    ("invalid parameter: temperature", 400, "custom"),
    ("unknown field: unrelated", 400, "custom"),
    ("upstream says 没有返回任何内容 while server failed", 500, "custom"),
])
def test_diagnostics_do_not_reclassify_unrelated_errors(text, status, provider):
    assert diagnose_llm_error(text, status_code=status, provider_id=provider).error_code not in ("PARAMETER_NOT_SUPPORTED", "empty_reply")


@pytest.mark.parametrize("effort", [None, "low"])
async def test_connectivity_probe_forwards_effort(effort):
    client = SimpleNamespace(post=AsyncMock(return_value=Response(200, json={"choices": [{"message": {"content": "ok"}}]})))
    await _probe(GeminiLLMAdapter(api_key="synthetic", reasoning_effort=effort), client, "test", "gemini")
    _assert_effort(client.post.call_args.kwargs["json"], effort)


def test_configured_reasoning_effort_forwards_only_known_levels():
    """Mocks and unknown values must never reach a request as reasoning_effort."""
    for source in (MagicMock(), SimpleNamespace(reasoning_effort="minimal"), SimpleNamespace()):
        assert configured_reasoning_effort(source) is None
    for level in ("none", "low", "medium", "high"):
        assert configured_reasoning_effort(SimpleNamespace(reasoning_effort=level)) == level


@pytest.mark.parametrize(("finish_reason", "on_length"), [
    *[(reason, False) for reason in dict.fromkeys([*CONTENT_FILTER_FINISH_REASONS, "sensitive"])],
    ("length", True), ("MAX_TOKENS", True), ("max_tokens", True),
])
def test_validate_stream_completion_truncation(finish_reason, on_length):
    with pytest.raises(StreamTruncatedError) as exc_info:
        validate_stream_completion(yielded_any=True, saw_terminal=True, finish_reason=finish_reason)
    assert exc_info.value.stopped_on_length is on_length
    if on_length:
        assert str(exc_info.value) == STREAM_TRUNCATED_ON_LENGTH
        assert STREAM_TRUNCATED_ON_LENGTH == "模型输出达到最大长度限制，回复未能完整生成。建议调大「最大生成长度」或降低「思考强度」。"
    else:
        assert STREAM_TRUNCATED_CONTENT_FILTERED in str(exc_info.value)


@pytest.mark.parametrize("finish_reason", ["insufficient_system_resource", "network_error"])
def test_validate_stream_completion_interrupted_finish_reasons(finish_reason):
    with pytest.raises(StreamIncompleteError):
        validate_stream_completion(yielded_any=True, saw_terminal=True, finish_reason=finish_reason)


def test_validate_stream_completion_edge_cases():
    # An empty stream with a content filter does not raise here; the empty reply is handled downstream.
    for cf_reason in CONTENT_FILTER_FINISH_REASONS:
        validate_stream_completion(yielded_any=False, saw_terminal=True, finish_reason=cf_reason)
        validate_stream_completion(yielded_any=False, saw_terminal=False, finish_reason=cf_reason)
    validate_stream_completion(yielded_any=True, saw_terminal=True, finish_reason="unknown_clean_stop")
    with pytest.raises(StreamIncompleteError):
        validate_stream_completion(yielded_any=True, saw_terminal=False, finish_reason=None)


@pytest.mark.parametrize("finish_reason", ["content_filter", "SAFETY"])
async def test_streaming_content_filter_emits_error_and_truncated_done(tmp_path, finish_reason):
    async def cf_stream(*args, **kwargs):
        yield '{"lines": [{"zh": "你好呀", "ja": "こんにちは"}], "unclosed": "'
        validate_stream_completion(yielded_any=True, saw_terminal=False, finish_reason=finish_reason)

    events = await _run_coordinator_case(tmp_path / f"stream_cf_{finish_reason}.db", "cf_sess", "触发过滤", cf_stream,
                                         last_finish_reason=finish_reason)
    error_events = [e for e in events if e.get("event") == "error"]
    done_events = [e for e in events if e.get("event") == "done"]
    assert len(error_events) == 1
    err_data = error_events[0]["data"]
    assert STREAM_TRUNCATED_CONTENT_FILTERED in err_data["error"]
    assert (err_data.get("error_code"), err_data.get("diagnostic")) == ("stream_truncated_content_filtered", STREAM_TRUNCATED_CONTENT_FILTERED)
    assert len(done_events) == 1 and done_events[0]["data"]["truncated"] is True


@pytest.mark.parametrize("finish_reason", ["content_filter", "SAFETY"])
async def test_streaming_empty_reply_content_filtered(tmp_path, finish_reason):
    db_file = tmp_path / f"stream_empty_cf_{finish_reason}.db"
    events = await _run_coordinator_case(db_file, "empty_cf", "违规问题", _no_tokens, last_finish_reason=finish_reason)
    assert events[-1]["event"] == "error"
    assert (events[-1]["data"]["kind"], events[-1]["data"]["error"]) == ("empty_reply", EMPTY_REPLY_CONTENT_FILTERED)
    async with get_db(str(db_file)) as conn:
        assert len(await crud.get_recent_messages(conn, "empty_cf")) == 0


async def test_deepseek_payload_and_probe_translate_reasoning_effort():
    deepseek = get_llm_adapter("deepseek", api_key="sk-test")
    off_payload = deepseek._build_payload(MSGS, model="deepseek-flash", extra={"reasoning_effort": "none"})
    assert off_payload.get("thinking") == {"type": "disabled"} and "reasoning_effort" not in off_payload
    low_payload = deepseek._build_payload(MSGS, model="deepseek-flash", extra={"reasoning_effort": "low"})
    assert low_payload.get("reasoning_effort") == "low" and "thinking" not in low_payload
    openai_off = OpenAICompatibleLLMAdapter(api_key="sk-test", base_url="https://api.openai.com/v1")._build_payload(
        MSGS, model="gpt-4o", extra={"reasoning_effort": "none"})
    assert openai_off.get("reasoning_effort") == "none" and "thinking" not in openai_off

    async with _mock_probe_client() as (client, sent):
        await _probe(get_llm_adapter("deepseek", api_key="sk-test", reasoning_effort="none"), client, "deepseek-flash", "deepseek")
        await _probe(get_llm_adapter("deepseek", api_key="sk-test", reasoning_effort="low"), client, "deepseek-flash", "deepseek")
        await _probe(OpenAICompatibleLLMAdapter(api_key="sk-test", reasoning_effort="none"), client, "gpt-4o", "openai")
    assert sent[0].get("thinking") == {"type": "disabled"} and "reasoning_effort" not in sent[0]
    assert sent[1].get("reasoning_effort") == "low" and "thinking" not in sent[1]
    assert sent[2].get("reasoning_effort") == "none" and "thinking" not in sent[2]


async def test_openai_gpt6_payload_and_probe_rules():
    oa = get_llm_adapter("openai", api_key="sk-test")
    assert isinstance(oa, OpenAILLMAdapter)
    extra = {"top_p": 1.0, "max_tokens": 1024, "logprobs": True, "top_logprobs": 2}

    luna_none = oa._build_payload(MSGS, "gpt-6-luna", temperature=0.7, extra={**extra, "reasoning_effort": "none"})
    assert (luna_none["temperature"], luna_none["top_p"], luna_none["reasoning_effort"]) == (0.7, 1.0, "none")
    assert luna_none["max_completion_tokens"] == 1024 and "max_tokens" not in luna_none
    luna_low = oa._build_payload(MSGS, "gpt-6-luna", temperature=0.7, extra={**extra, "reasoning_effort": "low"})
    for dropped in ("temperature", "top_p", "logprobs", "top_logprobs", "max_tokens"):
        assert dropped not in luna_low
    assert luna_low["max_completion_tokens"] == 1024
    luna_default = oa._build_payload(MSGS, "gpt-6-luna", temperature=0.7, extra=extra)
    assert "temperature" not in luna_default and "top_p" not in luna_default
    sol_none = oa._build_payload(MSGS, "gpt-6.1-sol", temperature=0.7, extra={**extra, "reasoning_effort": "none"})
    assert sol_none["reasoning_effort"] == "low" and "temperature" not in sol_none
    gpt4o = oa._build_payload(MSGS, "gpt-4o", temperature=0.7, extra=extra)
    assert gpt4o["temperature"] == 0.7 and gpt4o["max_completion_tokens"] == 1024 and "max_tokens" not in gpt4o

    custom = get_llm_adapter("custom", api_key="sk-test")
    custom_payload = custom._build_payload(MSGS, "gpt-6-luna", temperature=0.7, extra={"max_tokens": 1024})
    assert custom_payload["max_tokens"] == 1024 and "max_completion_tokens" not in custom_payload
    assert custom_payload["temperature"] == 0.7

    async with _mock_probe_client() as (client, probed):
        await _probe(oa, client, "gpt-6.1-sol", "openai")
        await _probe(custom, client, "qwen3:latest", "custom")
    assert probed[0].get("max_completion_tokens") == 1 and "max_tokens" not in probed[0]
    assert probed[1].get("max_tokens") == 1 and "max_completion_tokens" not in probed[1]


def test_xai_and_gemini_payload_reasoning_rules():
    xai = get_llm_adapter("xai", api_key="xai-test")
    penalties = {"frequency_penalty": 0.5, "presence_penalty": 0.5, "stop": ["。"]}
    r_payload = xai._build_payload(MSGS, model="grok-4.7", extra={**penalties, "reasoning_effort": "none"})
    assert r_payload.get("reasoning_effort") == "low"
    for forbidden in penalties:
        assert forbidden not in r_payload
    assert xai._build_payload(MSGS, model="grok-4.7", extra={"reasoning_effort": "high"})["reasoning_effort"] == "high"
    nr_payload = xai._build_payload(MSGS, model="grok-4.20-0309-non-reasoning", extra={**penalties, "reasoning_effort": "high"})
    assert (nr_payload["frequency_penalty"], nr_payload["presence_penalty"], nr_payload["stop"]) == (0.5, 0.5, ["。"])
    assert "reasoning_effort" not in nr_payload

    gemini = get_llm_adapter("gemini", api_key="gm-test")
    assert gemini._build_payload(MSGS, model="gemini-3.8-flash", extra={"reasoning_effort": "none"}).get("reasoning_effort") == "minimal"
    assert gemini._build_payload(MSGS, model="gemini-3.8-flash", extra={"reasoning_effort": "low"}).get("reasoning_effort") == "low"


async def test_moonshot_k3_payload_and_probe_rules():
    kimi = get_llm_adapter("moonshot", api_key="sk-test", reasoning_effort="none")
    assert isinstance(kimi, MoonshotLLMAdapter)
    extra = {"top_p": 1.0, "frequency_penalty": 0.5, "presence_penalty": 0.5, "max_tokens": 1024}

    p_none = kimi._build_payload(MSGS, "kimi-k3.1-pro", temperature=0.7, extra={**extra, "reasoning_effort": "none"})
    for dropped in ("temperature", "top_p", "frequency_penalty", "presence_penalty", "max_tokens"):
        assert dropped not in p_none
    assert (p_none["max_completion_tokens"], p_none["reasoning_effort"]) == (1024, "low")
    assert kimi._build_payload(MSGS, "kimi-k3.1-pro", temperature=0.7, extra={**extra, "reasoning_effort": "medium"})["reasoning_effort"] == "high"
    assert "reasoning_effort" not in kimi._build_payload(MSGS, "kimi-k3.1-pro", temperature=0.7, extra={**extra, "reasoning_effort": None})

    p_k26 = kimi._build_payload(MSGS, "kimi-k2.6", temperature=0.7, extra={**extra, "reasoning_effort": "none"})
    assert (p_k26["temperature"], p_k26["top_p"], p_k26["max_tokens"]) == (0.7, 1.0, 1024)
    assert (p_k26["frequency_penalty"], p_k26["presence_penalty"], p_k26["reasoning_effort"]) == (0.5, 0.5, "none")
    assert "max_completion_tokens" not in p_k26

    async with _mock_probe_client() as (client, probed):
        await _probe(kimi, client, "kimi-k3.1-pro", "moonshot")
    assert (probed[0].get("max_completion_tokens"), probed[0].get("reasoning_effort")) == (1, "low")
    assert "max_tokens" not in probed[0]


def test_glm_payload_reasoning_and_temperature_rules():
    glm = get_llm_adapter("glm", api_key="sk-test")
    p_47 = glm._build_payload(MSGS, "glm-4.7-flash", temperature=1.5, extra={"reasoning_effort": "none"})
    assert p_47.get("thinking") == {"type": "disabled"}
    assert "reasoning_effort" not in p_47
    assert p_47["temperature"] == 1.0

    p_53_none = glm._build_payload(MSGS, "glm-5.3", temperature=0.7, extra={"reasoning_effort": "none"})
    p_53_med = glm._build_payload(MSGS, "glm-5.3", temperature=0.7, extra={"reasoning_effort": "medium"})
    assert (p_53_none.get("reasoning_effort"), p_53_med.get("reasoning_effort")) == ("low", "high")
    assert "thinking" not in p_53_none and "thinking" not in p_53_med
    assert p_53_none["temperature"] == 0.7

    p_52 = glm._build_payload(MSGS, "glm-5.2", extra={"reasoning_effort": "none"})
    assert p_52.get("reasoning_effort") == "none" and "thinking" not in p_52
    p_4l = glm._build_payload(MSGS, "glm-4-long", extra={"reasoning_effort": "low"})
    assert "reasoning_effort" not in p_4l and "thinking" not in p_4l
