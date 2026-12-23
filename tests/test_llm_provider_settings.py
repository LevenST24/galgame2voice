"""Provider settings as the page saves them: keys kept and masked, tested, activated, moved, cleared, migrated."""

import asyncio
import json
from pathlib import Path
import sqlite3
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from galgame2voice.adapters.llm import ollama_native
from galgame2voice.database import crud
from galgame2voice.database.crud_modules import providers as providers_crud
from galgame2voice.database.models import ProviderUpdate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.security.crypto import is_encrypted_secret
from galgame2voice.utils.log_masking import (
    DATABASE_BUSY_MESSAGE, DISK_FULL_MESSAGE, NO_WRITE_PERMISSION_MESSAGE, READ_ONLY_MESSAGE,
)
from tests.llm_support import PAGE, RELAY, REPLY, app, chat, only, save_active, slept, sse, upstream

KEY = "sk-real-secret-key-998877"
MASKED = "sk-****8877"
MODELS = httpx.Response(200, json={"data": [{"id": "model-a"}, {"id": "model-b"}]})


async def _save(app, provider_id, **fields):
    response = await app.post("/api/providers", json={"id": provider_id, **fields})
    assert response.status_code == 200, response.text
    return response.json()["provider"]


async def _stored(provider_id):
    async with get_db() as conn:
        return await crud.get_provider_raw(conn, provider_id)


async def _test(app, provider_id, **fields):
    response = await app.post("/api/providers/test", json={"id": provider_id, **fields})
    return response.status_code, response.json()


async def _active_ids():
    async with get_db() as conn:
        return [row[0] for row in await conn.execute_fetchall("SELECT id FROM providers WHERE is_active = 1")]


# --- Saving and masking -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("provider", ["gemini", "openai", "anthropic", "custom", "my_relay"])
async def test_a_saved_key_is_kept_and_only_shown_masked(app, provider):
    headers = {"Authorization": f"Bearer {KEY}", "X-Org": "org-1"}
    fields = {"name": "我的模型", "chat_model": " m-1\u200b", "stt_model": "stt", "custom_headers": headers}
    created = await _save(app, provider, api_key=KEY, api_base_url=f" {RELAY}", **fields, is_active=True)
    assert (created["api_key"], created["name"], created["chat_model"]) == (MASKED, "我的模型", "m-1")
    for path in ("/api/providers", f"/api/providers/{provider}", "/api/config", "/api/system/status"):
        response = await app.get(path)
        assert response.status_code == 200 and KEY not in response.text, path

    # The page sends back what it shows: the masks must not replace the secrets.
    shown = (await app.get(f"/api/providers/{provider}")).json()["provider"]
    assert "****" in shown["custom_headers"]["Authorization"] and shown["custom_headers"]["X-Org"] == "org-1"
    shown["custom_headers"]["X-Org"] = "org-2"
    await _save(app, provider, api_key=shown["api_key"], custom_headers=shown["custom_headers"])
    await _save(app, provider, api_key="", model="m-2")
    row = await _stored(provider)
    assert (row.api_key, row.chat_model, row.api_base_url, row.stt_model) == (KEY, "m-2", RELAY, "stt")
    assert row.custom_headers == {**headers, "X-Org": "org-2"}

    assert (await _save(app, provider, api_key="sk-new-key-12345678"))["api_key"] == "sk-****5678"
    cleared = await app.delete(f"/api/providers/{provider}/api_key")
    assert cleared.json()["provider"]["api_key"] == ""
    row = await _stored(provider)
    assert (row.api_key, row.chat_model) == ("", "m-2")
    assert (await app.delete(f"/api/providers/{provider}")).json()["status"] == "deleted"
    assert await _stored(provider) is None


@pytest.mark.parametrize("pasted", [
    f"bearer {KEY}", f"“Bearer {KEY}”", f"'{KEY}'", "\u200bsk-real-\u200dsecret -key-\n998877\ufeff",
])
async def test_what_was_pasted_along_with_a_key_is_dropped(app, upstream, pasted):
    upstream.answer(MODELS)
    status, result = await _test(app, "openai", api_key=pasted)
    assert (status, result["success"], result["models"]) == (200, True, ["model-a", "model-b"])
    assert upstream.requests[0].headers["Authorization"] == f"Bearer {KEY}"
    assert (await _stored("openai")).api_key == "", "a test saves nothing"
    for provider in ("deepseek", "brand_new"):
        await _save(app, provider, api_key=pasted)
        assert (await _stored(provider)).api_key == KEY


@pytest.mark.parametrize(("fields", "detail", "code"), [
    ({"api_key": "密钥：sk-deepseek-12345"}, "中文或无效字符", "AUTH_INVALID_KEY"),
    ({"api_base_url": "https：//api.deepseek.com"}, "接口地址里有中文标点「：」", "INVALID_BASE_URL"),
    ({"api_base_url": "ftp://api.example.com/v1"}, "http", "INVALID_BASE_URL"),
    ({"api_base_url": "http://192.168.0.100/v1"}, "允许连接本机或局域网的模型服务", "PRIVATE_ENDPOINT_BLOCKED"),
    ({"api_base_url": "http://169.254.169.254/latest/meta-data/"}, "", "PRIVATE_ENDPOINT_BLOCKED"),
])
async def test_an_unusable_key_or_address_is_refused_with_the_reason(app, upstream, fields, detail, code):
    fields = {"api_key": KEY, **fields}
    for provider in ("deepseek", "brand_new"):
        saved = await app.post("/api/providers", json={"id": provider, **fields})
        assert saved.status_code == 400 and detail in saved.json()["detail"]
    assert (await _stored("deepseek")).api_key == "" and await _stored("brand_new") is None
    status, result = await _test(app, "deepseek", **fields)
    assert (status, result["diagnostic_code"], result["success"]) == (400, code, False)
    assert detail in result["detail"] and "设置中心 → 对话模型" in result["action_zh"]
    assert KEY not in json.dumps(result) and upstream.requests == []


async def test_bad_ids_and_values_are_refused(app):
    for body in ({"chat_model": "m"}, {"id": "a" * 65}, {"id": " "}, {"id": "new", "reasoning_effort": "max"},
                 {"id": "openai", "reasoning_effort": "read-only file system"}):
        assert (await app.post("/api/providers", json=body)).status_code == 422, body
    for path in ("no_such", "a" * 65):
        assert (await app.get(f"/api/providers/{path}")).status_code == 404
        assert (await app.delete(f"/api/providers/{path}")).status_code == 404
        assert (await app.delete(f"/api/providers/{path}/api_key")).status_code == 404
    assert (await app.post("/api/providers/no_such/activate")).status_code == 404
    assert (await app.post(f"/api/providers/{'a' * 65}/activate")).status_code == 422


async def test_thinking_effort_is_saved_cleared_and_defaults_to_the_preset(app):
    assert (await _save(app, "openai", reasoning_effort="medium"))["reasoning_effort"] == "medium"
    assert (await _save(app, "openai", name="OpenAI 2"))["reasoning_effort"] == "medium"
    assert (await _save(app, "openai", reasoning_effort=None))["reasoning_effort"] is None
    for fields, effort in (({}, "low"), ({"reasoning_effort": None}, None)):
        await app.delete("/api/providers/gemini")
        assert (await app.get("/api/providers/gemini")).json()["provider"]["reasoning_effort"] == "low"
        assert (await _save(app, "gemini", **fields))["reasoning_effort"] == effort


async def test_the_page_gets_every_built_in_provider_with_its_defaults(app):
    await app.delete("/api/providers/moonshot")
    data = (await app.get("/api/providers")).json()
    contract = Path(__file__).parent / "contracts/provider_presets_v1.json"
    assert data["presets"] == json.loads(contract.read_text(encoding="utf-8"))["presets"]
    assert [p["id"] for p in data["builtin_presets"] if not p["requires_api_key"]] == ["custom"]
    assert {p["id"] for p in data["presets"]} <= {p["id"] for p in data["providers"]}
    moonshot = next(p for p in data["providers"] if p["id"] == "moonshot")
    assert (moonshot["chat_model"], moonshot["is_active"], moonshot["api_key"]) == ("kimi-k3.1-pro", False, "")


# --- The key follows the address it was saved for -----------------------------------------------------------------

async def test_an_official_key_is_never_sent_to_a_new_address(app, upstream):
    official = "https://api.openai.com/v1"
    await _save(app, "openai", api_base_url=official, api_key=KEY)
    upstream.answer(MODELS)
    for fields in ({}, {"api_key": MASKED}, {"api_key": MASKED, "base_url": "https://api.openai.com/v2"}):
        assert (await _test(app, "openai", **fields))[1]["success"] is True
        assert upstream.requests[-1].headers["Authorization"] == f"Bearer {KEY}"
    sent = len(upstream.requests)
    for key in ({}, {"api_key": MASKED}):
        status, result = await _test(app, "openai", base_url=RELAY, **key)
        assert (status, result["diagnostic_code"]) == (400, "CREDENTIAL_HOST_MISMATCH")
        moved = await app.put("/api/providers/openai", json={"api_base_url": RELAY, **key})
        assert moved.status_code == 400 and "重新填入完整密钥" in moved.json()["detail"]
    assert len(upstream.requests) == sent
    assert ((await _stored("openai")).api_base_url, (await _stored("openai")).api_key) == (official, KEY)
    await _save(app, "openai", api_base_url=RELAY, api_key="sk-relay-key-123456")
    assert (await _stored("openai")).api_key == "sk-relay-key-123456"


async def test_a_custom_address_without_a_key_drops_the_old_one(app, upstream):
    await app.post("/api/config", json={"allow_private_llm_endpoints": True})
    await _save(app, "custom", api_base_url="https://relay.example.com", api_key=KEY)
    upstream.answer(MODELS)
    # Only the path differs: the same service, so the key goes along.
    await _test(app, "custom", api_base_url=RELAY)
    assert upstream.requests[-1].headers["Authorization"] == f"Bearer {KEY}"
    await _save(app, "custom", api_base_url=RELAY)
    assert (await _stored("custom")).api_key == KEY
    for local in ("http://127.0.0.1:11434/v1", "http://127.0.0.1:8000/v1"):
        assert (await _test(app, "custom", api_base_url=local))[1]["success"] is True
        assert KEY not in str(upstream.requests[-1].headers.raw)
        await _save(app, "custom", api_base_url=local)
        assert (await _stored("custom")).api_key == ""
        await _save(app, "custom", api_key=KEY)


async def test_local_services_answer_only_while_they_are_allowed(app, upstream):
    upstream.answer(lambda request: httpx.Response(404) if request.method == "GET" else sse("openai", REPLY))
    for allowed in (True, False, True):
        await app.post("/api/config", json={"allow_private_llm_endpoints": True})
        await save_active(app, "custom", "http://127.0.0.1:11434/v1", chat_model="local")
        await app.post("/api/config", json={"allow_private_llm_endpoints": allowed})
        ollama_native.forget_probed_servers()
        upstream.requests.clear()
        events = await chat(app)
        assert [done["chinese"] for done in only(events, "done")] == ["你好呀"] * allowed
        for error in only(events, "error"):
            assert (error["error_code"], upstream.requests) == ("PRIVATE_ENDPOINT_BLOCKED", [])
            assert "允许连接本机或局域网的模型服务" in error["action_zh"] and "SSRF" not in error["error"]


async def test_a_key_that_can_no_longer_be_read_asks_for_it_again(app, upstream, monkeypatch):
    """Keys are encrypted for one Windows account; on another computer they cannot be read."""
    await _save(app, "deepseek", api_key=KEY, is_active=True)
    await _save(app, "custom", api_base_url=RELAY, api_key=KEY)
    async with get_db() as conn:
        rows = await conn.execute_fetchall("SELECT api_key FROM providers WHERE api_key != ''")
    assert len(rows) == 2 and all(is_encrypted_secret(row[0]) for row in rows)
    monkeypatch.setattr(providers_crud, "decrypt_secret", lambda value: "")
    listed = {p["id"]: p for p in (await app.get("/api/providers")).json()["providers"]}
    unreadable = [listed[name]["api_key_unreadable"] for name in ("deepseek", "custom", "openai")]
    assert unreadable == [True, True, False]
    assert (await app.get("/api/config")).json()["active_provider"]["api_key_unreadable"] is True
    status, result = await _test(app, "deepseek")
    assert (status, result["error_code"], result["summary_zh"]) == (
        400, "API_KEY_MISSING", "之前保存的 API 密钥无法读取")
    # A custom service may need no key, so its test still goes out.
    upstream.answer(MODELS)
    assert (await _test(app, "custom"))[1]["success"] is True
    assert (await _save(app, "custom", api_base_url="https://other.example.com/v1"))["api_key_unreadable"] is False


# --- The connection test --------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("provider", "answers", "code"), [
    ("custom", [PAGE], "INVALID_BASE_URL"),
    ("anthropic", [PAGE], "INVALID_BASE_URL"),
    ("custom", [httpx.Response(200, json={"code": 401, "msg": "Invalid token"})], "PROVIDER_ERROR"),
    ("anthropic", [httpx.Response(401, text="invalid x-api-key")], "ANTHROPIC_AUTH_FAILED"),
    ("xai", [httpx.Response(400, json={"error": "Incorrect API key provided."})], "XAI_AUTH_FAILED"),
    ("anthropic", [httpx.ConnectError("getaddrinfo failed")], "DNS_ERROR"),
    ("custom", [httpx.Response(404, text="no list"), httpx.Response(404, text="The model `m` does not exist")],
     "MODEL_NOT_FOUND"),
])
async def test_a_failed_connection_test_says_what_is_wrong(app, upstream, provider, answers, code):
    upstream.answer(*answers)
    status, result = await _test(app, provider, api_key=KEY, base_url=RELAY, model="m")
    assert (status, result["success"], result["error_code"]) == (200, False, code)
    assert result["action_zh"] == result["diagnostic"] and result["error_title"] == result["summary_zh"]
    # A key refused for the model list is not tried on the model.
    assert result["latency_ms"] >= 0 and len(upstream.requests) == (2 if provider == "custom" else 1)
    assert provider == "xai" or upstream.sent[-1]["model"] == "m"


@pytest.mark.parametrize(("url", "model"), [
    ("https://api.moonshot.cn/v1", "kimi-k3.1-pro"), ("https://dashscope-intl.aliyuncs.com/v1", "qwen-max-latest"),
    (RELAY, "gpt-6-luna"),
])
async def test_a_working_relay_passes_even_if_its_model_list_is_a_web_page(app, upstream, url, model):
    upstream.answer(PAGE, httpx.Response(200, json={"choices": [{"message": {"content": "pong"}}]}))
    # An unlisted relay id with a known provider's address is tested with that provider's model.
    _, result = await _test(app, "my_relay", api_key=KEY, api_base_url=url)
    assert (result["success"], upstream.sent[1]["model"]) == (True, model)


async def test_claude_test_lists_the_model_that_just_answered(app, upstream):
    await _save(app, "anthropic", api_key=KEY, reasoning_effort="high")
    upstream.answer(httpx.Response(200, json={"content": [{"type": "thinking"}], "stop_reason": "max_tokens"}))
    result = (await _test(app, "anthropic", model="claude-older"))[1]
    assert result["success"] is True and result["models"][:2] == ["claude-older", "claude-sonnet-5-5"]
    assert (upstream.sent[0]["max_tokens"], upstream.sent[0]["output_config"]) == (64, {"effort": "low"})
    result = (await _test(app, "anthropic", model="claude-opus-5-5", reasoning_effort=None))[1]
    assert result["models"].count("claude-opus-5-5") == 1 and "output_config" not in upstream.sent[-1]


async def test_an_unexpected_crash_of_the_test_stays_readable(app):
    crash = AsyncMock(side_effect=RuntimeError("Unexpected adapter crash"))
    with patch("galgame2voice.adapters.llm.openai_adapter.OpenAICompatibleLLMAdapter.test_connection", crash):
        result = (await _test(app, "openai", api_key=KEY))[1]
    assert (result["message"], result["error_code"]) == ("模型服务返回异常", "PROVIDER_ERROR")
    assert "Unexpected" not in json.dumps(result)


# --- Which provider answers ---------------------------------------------------------------------------------------

async def test_one_provider_is_active_and_the_settings_follow(app):
    await app.delete("/api/providers/moonshot")
    for provider in ("deepseek", "xai", "moonshot"):
        assert (await app.post(f"/api/providers/{provider}/activate")).json()["active_provider"]["id"] == provider
        config = (await app.get("/api/config")).json()
        assert await _active_ids() == [provider] == [config["active_provider"]["id"]]
        assert config["settings"]["active_provider_id"] == provider
    await app.post("/api/config", json={"settings": {"active_provider_id": "gemini"}})
    assert await _active_ids() == ["gemini"]
    # Fast clicking, also on a provider that is not in the database yet.
    await app.delete("/api/providers/siliconflow")
    clicks = [app.post(f"/api/providers/{name}/activate") for name in ("siliconflow", "openai", "siliconflow") * 5]
    assert {response.status_code for response in await asyncio.gather(*clicks)} == {200}
    assert len(await _active_ids()) == 1


@pytest.mark.parametrize(("provider", "url", "asked"), [
    ("deepseek", "https://api.deepseek.com", "deepseek-flash"), ("my_relay", RELAY, "gpt-6-luna"),
])
async def test_an_empty_model_name_uses_the_default(app, upstream, provider, url, asked):
    await save_active(app, provider, url)
    async with get_db() as conn:
        await crud.update_provider(conn, provider, ProviderUpdate(chat_model=" "))
    upstream.answer(sse("openai", REPLY))
    await chat(app)
    assert upstream.sent[0]["model"] == asked


# --- Old databases and full disks -----------------------------------------------------------------------------------

@pytest.mark.parametrize(("provider", "url", "model", "effort", "expected"), [
    ("anthropic", "", "claude-sonnet-4-20250514", None, ("claude-sonnet-5-5", "none")),
    ("deepseek", None, "deepseek-reasoner", "low", ("deepseek-flash", "low")),
    ("deepseek", None, "my-proxy-model", "high", ("my-proxy-model", "high")),
    ("openai", None, "gpt-4o-mini", None, ("gpt-6-luna", "none")),
    ("openai", RELAY, "gpt-4o", "high", ("gpt-4o", "high")),
    ("gemini", None, "gemini-2.5-flash", "high", ("gemini-3.8-flash", "high")),
    ("xai", "HTTPS://API.X.AI/", "grok-3", None, ("grok-4.7", "low")),
])
async def test_retired_models_are_replaced_on_the_next_start(app, provider, url, model, effort, expected):
    await app.delete("/api/providers/siliconflow")
    async with get_db() as conn:
        address = {} if url is None else {"api_base_url": url}
        await crud.update_provider(conn, provider, ProviderUpdate(
            api_key=KEY, chat_model=model, reasoning_effort=effort, **address))
    for _ in range(2):
        await init_db()
    row = await _stored(provider)
    assert ((row.chat_model, row.reasoning_effort), row.api_key) == (expected, KEY)
    assert (await _stored("siliconflow")).chat_model == "deepseek-ai/DeepSeek-V3", "missing presets come back"


@pytest.mark.parametrize(("function", "error", "path", "body", "status", "detail"), [
    ("update_provider", "unable to open database file", "/api/providers", {"id": "openai", "name": "x"},
     503, NO_WRITE_PERMISSION_MESSAGE),
    ("create_provider", "database is locked", "/api/providers", {"id": "brand_new"}, 503, DATABASE_BUSY_MESSAGE),
    ("create_provider", "database is locked", "/api/providers/moonshot/activate", None, 503, DATABASE_BUSY_MESSAGE),
    ("update_settings", "database or disk is full", "/api/config", {"top_k": 5}, 507, DISK_FULL_MESSAGE),
    ("update_settings", "attempt to write a readonly database", "/api/config", {"top_k": 5}, 503, READ_ONLY_MESSAGE),
    ("upsert_session", "database is locked", "/api/chat/sessions", {"id": "s", "title": "T"},
     503, DATABASE_BUSY_MESSAGE),
    ("create_provider", "no such column: x", "/api/providers", {"id": "brand_new"}, 422, "no such column: x"),
])
async def test_a_save_that_fails_on_disk_says_so(app, function, error, path, body, status, detail):
    await app.delete("/api/providers/moonshot")
    with patch.object(crud, function, AsyncMock(side_effect=sqlite3.OperationalError(error))):
        response = await app.post(path, json=body)
    assert (response.status_code, detail in response.json()["detail"]) == (status, True), response.text
