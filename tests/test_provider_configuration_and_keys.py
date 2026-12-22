"""Provider settings API: saving, key masking and cleaning, activation, seeds, migrations and the SSRF guard."""

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.adapters.base import ChatMessage, TestResult as ProbeResult
from galgame2voice.adapters.llm import openai_adapter
from galgame2voice.adapters.registry import PROVIDER_PRESETS
from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.crud_modules import providers as providers_crud
from galgame2voice.database.migrations import CURRENT_SCHEMA_VERSION, init_schema_and_seeds
from galgame2voice.database.models import ProviderUpdate, SettingsUpdate
from galgame2voice.database.session import get_db, get_schema_version, init_db
from galgame2voice.main import create_app
from galgame2voice.routers import providers as providers_router
from galgame2voice.security import url_guard
from galgame2voice.security.crypto import decrypt_secret as real_decrypt, is_encrypted_secret
from galgame2voice.services.chat_service import ChatService
from galgame2voice.utils.logger import setup_logger

CANONICAL_PROVIDERS = ["gemini", "openai", "anthropic", "deepseek", "xai", "siliconflow", "custom"]


@pytest.fixture(autouse=True)
def mock_dns_resolution(monkeypatch):
    """Public hosts resolve instantly; private and loopback addresses still go through the real guard."""
    orig_resolve_host = url_guard._resolve_host

    def fast_resolve_host(host: str, port: int):
        norm = host.lower().strip()
        if norm in ("127.0.0.1", "localhost", "169.254.169.254", "::1") or norm.startswith(
            ("10.", "192.168.", "172.16.", "169.254.")
        ):
            return orig_resolve_host(host, port)
        return True, ""

    fast_resolve_host.cache_clear = getattr(orig_resolve_host, "cache_clear", url_guard.clear_dns_cache)
    monkeypatch.setattr(url_guard, "_resolve_host", fast_resolve_host)


@pytest.fixture
async def app_client(isolate_test_database):
    await init_db(isolate_test_database)
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as client:
        yield client


async def _stored(provider_id, db_path=None):
    async with get_db(db_path) as conn:
        return await crud.get_provider_raw(conn, provider_id)


def _mock_upstream(monkeypatch, matchers):
    """Route external httpx get/post through matchers (url substring -> Response or callable); the app stays real."""
    orig = {"get": httpx.AsyncClient.get, "post": httpx.AsyncClient.post}
    defaults = {
        "get": {"object": "list", "data": [{"id": "mock-model-1"}, {"id": "mock-model-2"}]},
        "post": {"id": "mock-chat-123", "object": "chat.completion",
                 "choices": [{"message": {"role": "assistant", "content": "mock response"}}]},
    }

    def make(name):
        async def send(self_client, url, *args, **kwargs):
            url_str = str(url)
            if not url_str.startswith(("http://", "https://")) or url_str.startswith("http://127.0.0.1:8080"):
                return await orig[name](self_client, url, *args, **kwargs)
            method = name.upper()
            for pattern, resp in matchers.items():
                if pattern in url_str:
                    return resp(method, url_str, kwargs, self_client) if callable(resp) else resp
            return httpx.Response(200, json=defaults[name], request=httpx.Request(method, url_str))
        return send

    for name in orig:
        monkeypatch.setattr(httpx.AsyncClient, name, make(name))


def _auth_recorder(seen, models=("gpt-4o",)):
    def check_auth(method, url, kwargs, _client):
        seen.append(httpx.Headers(kwargs.get("headers", {})).get("Authorization"))
        return httpx.Response(200, json={"data": [{"id": m} for m in models]}, request=httpx.Request(method, url))
    return check_auth


# --- Saving provider parameters ---------------------------------------------------------------------------------

async def test_update_and_persist_canonical_and_alias_providers(app_client):
    test_cases = [
        ("gemini", "Google Gemini Test", "https://generativelanguage.googleapis.com/v1beta/openai", "AIzaSyTestKeyGemini1234567890abcdef123", "gemini-2.5-pro", ""),
        ("openai", "OpenAI Test", "https://api.openai.com/v1", "sk-openai-live-secret-test-key-998877", "gpt-4o", "whisper-1"),
        ("anthropic", "Anthropic Claude Test", "https://api.anthropic.com/v1", "sk-ant-api03-claude-test-key-123456789", "claude-sonnet-4-20250514", ""),
        ("deepseek", "DeepSeek Test", "https://api.deepseek.com", "sk-deepseek-live-test-key-1122334455", "deepseek-reasoner", ""),
        ("xai", "xAI (Grok) Test", "https://api.x.ai/v1", "xai-test-secret-key-1234567890abcdef", "grok-3", ""),
        ("siliconflow", "SiliconFlow Test", "https://api.siliconflow.cn/v1", "sk-siliconflow-test-key-1234567890abc", "deepseek-ai/DeepSeek-V3", "FunAudioLLM/SenseVoiceSmall"),
        ("custom", "Custom Proxy Test", "https://my-custom-proxy.internal.corp/v1", "sk-custom-secret-key-998877665544", "qwen3-72b", ""),
        ("google_gemini", "Google Gemini Alias", "https://generativelanguage.googleapis.com/v1beta/openai", "AIzaSyDispatchAliasGeminiKey123456", "gemini-2.5-flash", None),
        ("anthropic_claude", "Anthropic Claude Alias", "https://api.anthropic.com/v1", "sk-ant-dispatch-alias-claude-key", "claude-haiku-4-20250414", None),
        ("__custom__", "Custom Model Alias", "https://llm-gateway.example.com/v1", "sk-custom-alias-secret-key-12345", "deepseek-r1:latest", None),
    ]
    for pid, name, base_url, api_key, chat_model, stt_model in test_cases:
        p_data = {"id": pid, "name": name, "api_base_url": base_url, "api_key": api_key, "chat_model": chat_model}
        if stt_model is not None:
            p_data["stt_model"] = stt_model
        resp = await app_client.post("/api/providers", json=p_data)
        assert resp.status_code in (200, 201), f"Failed for {pid}: {resp.text}"
        data = resp.json()
        assert data.get("status") in ("success", "created")
        p_resp = data["provider"]
        assert (p_resp["id"], p_resp["chat_model"]) == (pid, chat_model)
        assert "****" in p_resp["api_key"]
        assert api_key not in json.dumps(data)
        raw = await _stored(pid)
        assert raw is not None, pid
        assert (raw.api_key, raw.chat_model, raw.api_base_url) == (api_key, chat_model, base_url)


async def test_partial_update_preserves_other_fields_and_new_raw_key_overwrites(app_client):
    await app_client.post("/api/providers", json={
        "id": "deepseek", "api_base_url": "https://api.deepseek.com", "api_key": "sk-initial-raw-secret-key-12345",
        "chat_model": "deepseek-chat", "stt_model": "initial-stt",
    })
    assert (await app_client.post("/api/providers", json={"id": "deepseek", "chat_model": "deepseek-reasoner"})).status_code == 200
    raw = await _stored("deepseek")
    assert (raw.chat_model, raw.api_key, raw.api_base_url, raw.stt_model) == (
        "deepseek-reasoner", "sk-initial-raw-secret-key-12345", "https://api.deepseek.com", "initial-stt"
    )

    await app_client.post("/api/providers", json={"id": "deepseek", "api_key": "sk-new-fresh-secret-key-222222"})
    assert (await _stored("deepseek")).api_key == "sk-new-fresh-secret-key-222222"


async def test_custom_headers_submission_and_persistence(app_client):
    headers_payload = {"X-Organization-Id": "org-998877", "X-Custom-Routing": "region-asia", "Authorization": "Bearer token-secret-9999"}
    assert (await app_client.post("/api/providers", json={"id": "xai", "custom_headers": headers_payload})).status_code == 200
    get_resp = await app_client.get("/api/providers/xai")
    assert get_resp.status_code == 200
    headers = get_resp.json()["provider"]["custom_headers"]
    assert headers["X-Organization-Id"] == "org-998877"
    assert "****" in headers["Authorization"]
    assert (await _stored("xai")).custom_headers["Authorization"] == "Bearer token-secret-9999"


@pytest.mark.parametrize("payload", [{"chat_model": "grok-3"}, {"id": "a" * 65}])
async def test_invalid_provider_parameters_validation_errors(app_client, payload):
    assert (await app_client.post("/api/providers", json=payload)).status_code == 422


async def test_masked_header_roundtrip_preserves_secret(app_client, isolate_test_database):
    async with aiosqlite.connect(isolate_test_database) as conn:
        await conn.execute(
            "INSERT OR REPLACE INTO providers (id, name, api_base_url, api_key, chat_model, is_active, custom_headers) "
            "VALUES ('p2', 'P2', 'https://api.deepseek.com', '', 'm', 0, "
            "'{\"X-Auth-Token\": \"real-secret-value-777\", \"X-Note\": \"hello\"}');"
        )
        await conn.commit()
    # The UI echoes back the masked header and edits a plain one.
    resp = await app_client.post("/api/providers", json={"id": "p2", "custom_headers": {"X-Auth-Token": "real****-777", "X-Note": "changed"}})
    assert resp.status_code == 200
    async with aiosqlite.connect(isolate_test_database) as conn:
        stored = json.loads((await (await conn.execute("SELECT custom_headers FROM providers WHERE id = 'p2';")).fetchone())[0])
    assert (stored["X-Auth-Token"], stored["X-Note"]) == ("real-secret-value-777", "changed")


# --- Key masking, cleaning, retention and removal ---------------------------------------------------------------

async def test_api_key_masked_in_all_provider_get_endpoints(app_client):
    raw_key = "xai-super-secret-production-key-998877"
    await app_client.post("/api/providers", json={"id": "xai", "api_key": raw_key})
    single = await app_client.get("/api/providers/xai")
    listing = await app_client.get("/api/providers")
    for resp in (single, listing):
        assert resp.status_code == 200
        assert raw_key not in resp.text
    assert single.json()["provider"]["api_key"] == f"xai****{raw_key[-4:]}"
    assert next(p for p in listing.json()["providers"] if p["id"] == "xai")["api_key"] == f"xai****{raw_key[-4:]}"


async def test_active_provider_masks_custom_headers(app_client, isolate_test_database):
    async with aiosqlite.connect(isolate_test_database) as conn:
        # The real migrations seed an active default provider; /api/config returns the first active row.
        await conn.execute("UPDATE providers SET is_active = 0;")
        await conn.execute(
            "INSERT OR REPLACE INTO providers (id, name, api_base_url, api_key, chat_model, is_active, custom_headers) "
            "VALUES ('p1', 'P1', 'https://api.deepseek.com', 'sk-live-secret-998877', 'm', 1, "
            "'{\"X-Auth-Token\": \"super-secret-value-123456\", \"X-Trace-Id\": \"trace-abc\"}');"
        )
        await conn.commit()
    resp = await app_client.get("/api/config")
    assert resp.status_code == 200
    active = resp.json()["active_provider"]
    assert active["api_key"].startswith("sk-****")
    assert "****" in active["custom_headers"]["X-Auth-Token"]
    assert "super-secret-value" not in resp.text
    assert active["custom_headers"]["X-Trace-Id"] == "trace-abc"


async def test_error_responses_contain_no_raw_api_key(app_client):
    raw_secret = "sk-do-not-leak-this-secret-key-776655"
    resp = await app_client.post("/api/providers/test", json={"id": "openai", "api_key": raw_secret, "base_url": "http://10.254.1.1/v1"})
    assert resp.status_code == 400
    assert raw_secret not in resp.text


async def test_provider_test_echoed_keys_masked_in_logs_and_plain_logs_preserved(app_client, tmp_path, capsys, monkeypatch):
    """Echoed xAI, Zhipu GLM, and 'Incorrect API key provided:' keys are masked in logs while plain text stays intact."""
    xai_key, relay_key = "xai-live-secret-key-9876543210abcdef", "relay_custom_secret_998877"
    glm_id, glm_sec = "a1b2c3d4e5f60123456789abcdef0123", "GlmSecret987654"
    plain_log = "Invalid API key for grok-4.7; Incorrect API key provided. Model check complete."
    root = logging.getLogger()
    saved_level, saved_handlers, logs_dir = root.level, root.handlers[:], tmp_path / "logs"
    _mock_upstream(monkeypatch, {
        "api.x.ai": httpx.Response(400, json={"code": "invalid-argument", "error": f"Rejected {xai_key}"}, request=httpx.Request("GET", "https://api.x.ai/v1/models")),
        "open.bigmodel.cn": httpx.Response(401, json={"error": {"message": f"Unauthorized {glm_id}.{glm_sec}"}}, request=httpx.Request("GET", "https://open.bigmodel.cn/api/paas/v4/models")),
        "relay.example.com": httpx.Response(401, json={"error": {"message": f"Incorrect API key provided: {relay_key}. Check account."}}, request=httpx.Request("GET", "https://relay.example.com/v1/models")),
    })
    try:
        setup_logger(log_level="INFO", logs_dir=logs_dir, log_to_file=True).info(plain_log)
        await app_client.post("/api/providers/test", json={"id": "xai", "api_key": xai_key})
        await app_client.post("/api/providers/test", json={"id": "glm", "api_key": f"{glm_id}.{glm_sec}"})
        await app_client.post("/api/providers/test", json={"id": "custom", "api_key": relay_key, "base_url": "https://relay.example.com/v1"})
    finally:
        for h in root.handlers[:]:
            root.removeHandler(h)
            if h not in saved_handlers:
                h.close()
        for h in saved_handlers:
            root.addHandler(h)
        root.setLevel(saved_level)
    for output in (capsys.readouterr().out, (logs_dir / "galgame2voice.log").read_text(encoding="utf-8")):
        for expected in (plain_log, "Rejected xai-****[MASKED]", "Unauthorized ****[MASKED]", "Incorrect API key provided: ****. Check account."):
            assert expected in output
        for secret in (xai_key, "9876543210abcdef", glm_id, glm_sec, relay_key):
            assert secret not in output


async def test_in_flight_test_with_explicit_credentials_does_not_persist(app_client, monkeypatch):
    _mock_upstream(monkeypatch, {"api.openai.com": httpx.Response(200, json={"data": [{"id": "gpt-4o"}]}, request=httpx.Request("GET", "https://api.openai.com/v1/models"))})
    resp = await app_client.post("/api/providers/test", json={"id": "openai", "api_key": "sk-in-flight-unsaved-test-key-9999", "chat_model": "gpt-4o"})
    assert resp.status_code == 200
    assert resp.json()["success"] is True
    assert "gpt-4o" in resp.json()["models"]
    assert (await _stored("openai")).api_key != "sk-in-flight-unsaved-test-key-9999"


async def test_in_flight_test_with_stored_key_when_masked_or_omitted(app_client, monkeypatch):
    stored_key = "sk-live-stored-openai-key-554433"
    await app_client.post("/api/providers", json={"id": "openai", "api_key": stored_key, "api_base_url": "https://api.openai.com/v1"})
    seen = []
    _mock_upstream(monkeypatch, {"api.openai.com": _auth_recorder(seen)})
    resp = await app_client.post("/api/providers/test", json={"id": "openai", "api_key": "sk-****4433"})
    assert resp.status_code == 200
    assert resp.json()["success"] is True
    assert seen[-1] == f"Bearer {stored_key}"


@pytest.mark.parametrize(
    ("raw_key", "expected_key"),
    [
        ("bearer sk-clean-key-123456", "sk-clean-key-123456"),
        ('"Bearer sk-clean-key-123456"', "sk-clean-key-123456"),
        ("'sk-clean-key-123456'", "sk-clean-key-123456"),
        ("“sk-clean-key-123456”", "sk-clean-key-123456"),
        ("‘sk-clean-key-123456’", "sk-clean-key-123456"),
        ("\u200bsk-clean\u200c-key-\u200d123456\ufeff", "sk-clean-key-123456"),
        ("sk-clean -key-\n123\t456", "sk-clean-key-123456"),
        ("sk-normal_Key.123-456", "sk-normal_Key.123-456"),
    ],
)
async def test_pasted_dirty_api_key_cleaned_on_test_and_save(app_client, monkeypatch, raw_key, expected_key):
    """A key pasted with a Bearer prefix, quotes, zero-width characters or whitespace is tested and saved clean."""
    seen = []
    _mock_upstream(monkeypatch, {"api.openai.com": _auth_recorder(seen, ("gpt-6-luna",))})
    test_resp = await app_client.post("/api/providers/test", json={"id": "openai", "api_key": raw_key})
    assert test_resp.status_code == 200 and test_resp.json()["success"] is True
    assert seen[-1] == f"Bearer {expected_key}"
    for pid in ("deepseek", "new_clean_target"):
        assert (await app_client.post("/api/providers", json={"id": pid, "api_key": raw_key})).status_code == 200
        assert (await _stored(pid)).api_key == expected_key


async def test_all_canonical_providers_support_key_retention(app_client):
    for pid in CANONICAL_PROVIDERS:
        secret = f"secret-token-for-{pid}-9876543210"
        resp = await app_client.post("/api/providers", json={"id": pid, "api_key": secret, "chat_model": "test-model-v1"})
        assert resp.status_code == 200, pid
        masked = resp.json()["provider"]["api_key"]
        assert "****" in masked
        resp2 = await app_client.post("/api/providers", json={"id": pid, "api_key": masked, "chat_model": "test-model-v2"})
        assert resp2.status_code == 200
        assert resp2.json()["provider"]["chat_model"] == "test-model-v2"
        raw = await _stored(pid)
        assert raw is not None and raw.api_key == secret, pid


async def test_clearing_removes_the_key_and_keeps_the_other_settings(app_client):
    saved = await app_client.post("/api/providers", json={
        "id": "deepseek", "api_base_url": "https://api.deepseek.com/v1",
        "api_key": "sk-deepseek-secret-123456", "chat_model": "deepseek-chat",
    })
    assert saved.status_code == 200
    # Saving an empty key keeps the old one, so it cannot be used to remove it.
    await app_client.put("/api/providers/deepseek", json={"api_key": ""})
    assert (await _stored("deepseek")).api_key == "sk-deepseek-secret-123456"

    cleared = await app_client.delete("/api/providers/deepseek/api_key")
    assert cleared.status_code == 200
    assert cleared.json()["provider"]["api_key"] == ""
    row = await _stored("deepseek")
    assert (row.api_key, row.chat_model, row.api_base_url) == ("", "deepseek-chat", "https://api.deepseek.com/v1")

    assert (await app_client.delete("/api/providers/no-such-provider/api_key")).status_code == 404


# --- The key follows the address it was saved for, and private endpoints ---------------------------------------

async def test_moving_custom_to_a_keyless_address_drops_the_old_key(app_client, monkeypatch):
    await app_client.post("/api/config", json={"settings": {"allow_private_llm_endpoints": True}})
    saved = await app_client.post("/api/providers", json={
        "id": "custom", "api_base_url": "https://relay.example.com", "api_key": "sk-relay-secret-123456",
    })
    assert saved.status_code == 200
    sent = []

    def upstream(method, url, kwargs, client):
        sent.append((url, dict(kwargs.get("headers") or client.headers)))
        return httpx.Response(200, json={"data": [{"id": "qwen3:latest"}], "choices": [{"message": {"content": "ok"}}]},
                              request=httpx.Request(method, url))

    _mock_upstream(monkeypatch, {"": upstream})

    # Fixing only the path on the same origin keeps and sends the stored key.
    tested_path = await app_client.post("/api/providers/test", json={
        "id": "custom", "api_base_url": "https://relay.example.com/v1", "chat_model": "qwen3",
    })
    assert tested_path.status_code == 200
    assert any("sk-relay-secret-123456" in str(headers) for _, headers in sent)
    assert (await app_client.put("/api/providers/custom", json={"api_base_url": "https://relay.example.com/v1"})).status_code == 200
    assert (await _stored("custom")).api_key == "sk-relay-secret-123456"
    sent.clear()

    # Testing the new keyless address works instead of asking for the relay's key.
    tested = await app_client.post("/api/providers/test", json={
        "id": "custom", "api_base_url": "http://127.0.0.1:11434/v1", "chat_model": "qwen3",
    })
    assert tested.json().get("diagnostic_code") != "CREDENTIAL_HOST_MISMATCH"
    assert sent and all("sk-relay-secret-123456" not in str(headers) for _, headers in sent)

    # Saving the new address without a key does not carry the relay's key over.
    assert (await app_client.put("/api/providers/custom", json={"api_base_url": "http://127.0.0.1:11434/v1"})).status_code == 200
    assert (await _stored("custom")).api_key == ""

    # Changing port on the same host also drops the old key.
    await app_client.post("/api/providers", json={
        "id": "custom", "api_base_url": "http://127.0.0.1:11434/v1", "api_key": "sk-local-secret-999999",
    })
    assert (await app_client.put("/api/providers/custom", json={"api_base_url": "http://127.0.0.1:8000/v1"})).status_code == 200
    assert (await _stored("custom")).api_key == ""


async def test_the_key_is_kept_when_the_address_stays_or_a_new_key_comes_with_it(app_client):
    await app_client.post("/api/providers", json={
        "id": "openai", "api_base_url": "https://api.openai.com/v1", "api_key": "sk-openai-secret-123456",
    })
    await app_client.put("/api/providers/openai", json={"api_base_url": "https://api.openai.com/v2", "chat_model": "gpt-x"})
    assert (await _stored("openai")).api_key == "sk-openai-secret-123456"

    await app_client.put("/api/providers/openai", json={
        "api_base_url": "https://relay.example.com/v1", "api_key": "sk-relay-secret-654321",
    })
    assert (await _stored("openai")).api_key == "sk-relay-secret-654321"

    # Official providers reject origin changes without a new key instead of clearing the saved one.
    for payload in (
        {"api_base_url": "https://api.openai.com/v1", "is_active": True},
        {"api_base_url": "https://api.openai.com/v1", "api_key": "sk-****4321"},
    ):
        resp = await app_client.put("/api/providers/openai", json=payload)
        assert resp.status_code == 400
        assert "重新填入完整密钥" in resp.json()["detail"]
        stored = await _stored("openai")
        assert (stored.api_key, stored.api_base_url, stored.is_active) == (
            "sk-relay-secret-654321", "https://relay.example.com/v1", False
        )


async def test_base_url_customization_and_official_reset(app_client):
    await app_client.post("/api/config", json={"settings": {"allow_private_llm_endpoints": True}})
    presets_resp = await app_client.get("/api/providers")
    assert presets_resp.status_code == 200
    presets = {p["id"]: p for p in presets_resp.json()["presets"]}
    for pid in CANONICAL_PROVIDERS:
        official_url = presets[pid]["default_base_url"]
        assert official_url, pid
        custom_url = "http://127.0.0.1:8000/v1" if pid == "custom" else f"https://my-custom-proxy.internal.corp/{pid}/v1"
        for url in (custom_url, official_url):
            resp = await app_client.post("/api/providers", json={"id": pid, "api_base_url": url})
            assert resp.status_code == 200, f"{pid}: {resp.text}"
            assert resp.json()["provider"]["api_base_url"] == url
        get_resp = await app_client.get(f"/api/providers/{pid}")
        assert get_resp.status_code == 200
        assert get_resp.json()["provider"]["api_base_url"] == official_url


async def test_ssrf_guard_on_stored_key_private_loopback_and_upsert(app_client, isolate_test_database):
    async with aiosqlite.connect(isolate_test_database) as conn:
        await conn.execute(
            "INSERT OR REPLACE INTO providers (id, name, api_base_url, api_key, chat_model, is_active, custom_headers) "
            "VALUES ('deepseek', 'DeepSeek', 'https://api.deepseek.com', 'sk-live-stored-secret-key-9988', 'deepseek-chat', 1, '{}');"
        )
        await conn.commit()
    # No explicit api_key, so the stored key would be used: the metadata address must be rejected.
    resp = await app_client.post("/api/providers/test", json={"id": "deepseek", "base_url": "http://169.254.169.254/latest/meta-data/"})
    assert resp.status_code == 400

    resp = await app_client.post("/api/providers", json={
        "id": "evil_provider", "name": "Evil", "api_base_url": "http://192.168.0.100/v1", "api_key": "sk-key-1234567890", "chat_model": "m",
    })
    assert resp.status_code == 400

    await app_client.post("/api/config", json={"allow_private_llm_endpoints": True})
    resp = await app_client.post("/api/providers/test", json={"id": "custom", "api_key": "dummy", "base_url": "http://127.0.0.1:59998/v1"})
    # The guard passes; the request itself fails to connect to the dead port.
    assert resp.status_code == 200
    assert resp.json()["success"] is False


@pytest.mark.parametrize("mode", ["stream", "models"])
async def test_saved_private_permission_reaches_real_chat_adapter_and_can_be_revoked(app_client, isolate_test_database, monkeypatch, mode):
    assert (await app_client.post("/api/config", json={"allow_private_llm_endpoints": True})).status_code == 200
    configured = await app_client.post("/api/providers", json={
        "id": "custom", "name": "Local acceptance model", "api_base_url": "http://127.0.0.1:11434/v1",
        "chat_model": "local-fixture", "is_active": True,
    })
    assert configured.status_code == 200
    outbound = []

    def upstream(request):
        if request.url.path == "/api/version":  # The chat path asks whether this is Ollama.
            return httpx.Response(404)
        outbound.append(request)
        if mode == "models":
            return httpx.Response(200, json={"data": [{"id": "local reply"}]})
        data = 'data: {"choices":[{"delta":{"content":"local reply"}}]}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, text=data, headers={"Content-Type": "text/event-stream"})

    monkeypatch.setattr(openai_adapter, "create_async_client", lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    service = ChatService(db_path=isolate_test_database)
    messages = [ChatMessage(role="user", content="Local model acceptance")]

    async def complete(adapter, model):
        if mode == "models":
            return (await adapter.list_models())[0]
        return "".join([chunk async for chunk in adapter.stream_chat(messages, model=model)])

    try:
        adapter, model, _ = await service._get_active_llm_adapter(provider_id="custom")
        assert await complete(adapter, model) == "local reply"
        assert len(outbound) == 1
        # Reuse the service, just as the web chat path does after a setting change.
        assert (await app_client.post("/api/config", json={"allow_private_llm_endpoints": False})).status_code == 200
        adapter, model, _ = await service._get_active_llm_adapter(provider_id="custom")
        with pytest.raises(PermissionError, match="阻止"):
            await complete(adapter, model)
        assert len(outbound) == 1, "revoking permission must block the next outbound request"
    finally:
        await service.aclose()


# --- Activation and settings ------------------------------------------------------------------------------------

async def _active_ids(db_path=None):
    async with get_db(db_path) as conn:
        return [row[0] for row in await (await conn.execute("SELECT id FROM providers WHERE is_active = 1;")).fetchall()]


async def test_activate_provider_sets_is_active_flag_exclusively_and_syncs_config(app_client):
    resp = await app_client.post("/api/providers/deepseek/activate")
    assert resp.status_code == 200
    assert resp.json()["status"] == "success"
    assert await _active_ids() == ["deepseek"]

    assert (await app_client.post("/api/providers/xai/activate")).status_code == 200
    assert await _active_ids() == ["xai"]
    resp = await app_client.get("/api/config")
    assert resp.status_code == 200
    assert (resp.json()["active_provider"]["id"], resp.json()["settings"]["active_provider_id"]) == ("xai", "xai")

    assert (await app_client.post("/api/providers/completely_fictional_provider_123/activate")).status_code == 404


async def test_activate_synthesized_preset_creates_db_record(app_client, isolate_test_database):
    async with get_db(isolate_test_database) as conn:
        await conn.execute("DELETE FROM providers WHERE id = 'moonshot';")
        await conn.commit()
    assert (await app_client.post("/api/providers/moonshot/activate")).status_code == 200
    raw = await _stored("moonshot")
    assert raw is not None and raw.is_active is True
    assert (await app_client.get("/api/config")).json()["active_provider"]["id"] == "moonshot"


async def test_config_post_active_provider_id_syncs_providers_table(app_client):
    assert (await app_client.post("/api/config", json={"settings": {"active_provider_id": "gemini"}})).status_code == 200
    assert (await _active_ids())[:1] == ["gemini"]


async def test_stt_engine_persistence_sensevoice_and_whisper(app_client):
    assert (await app_client.get("/api/config")).json()["settings"]["stt_engine"] == "browser"
    for body, expected in (({"stt_engine": "sensevoice"}, "sensevoice"), ({"settings": {"stt_engine": "whisper"}}, "whisper")):
        assert (await app_client.post("/api/config", json=body)).status_code == 200
        assert (await app_client.get("/api/config")).json()["settings"]["stt_engine"] == expected
    async with get_db() as conn:
        assert (await crud.get_settings(conn)).stt_engine == "whisper"


async def test_update_settings_active_provider_unseeded_preset(tmp_path):
    db_path = tmp_path / "settings_prov.db"
    await init_db(db_path)
    async with get_db(db_path) as conn:
        await conn.execute("DELETE FROM providers WHERE id = 'siliconflow';")
        await conn.commit()
        # Activating an unseeded preset creates it, whatever the case of its id.
        updated_settings = await crud.update_settings(conn, SettingsUpdate(active_provider_id="SiliconFlow"))
        active_raw = await crud.get_active_provider_raw(conn)
        assert active_raw is not None
        assert (active_raw.id, active_raw.is_active) == ("siliconflow", 1)
        assert updated_settings.active_provider_id == "siliconflow"


# --- Seeds and migrations -----------------------------------------------------------------------------------------

@pytest.fixture
def isolated_fresh_db_path(tmp_path, monkeypatch):
    """An empty database path with no prebuilt tables, used by the app too."""
    db_path = tmp_path / "data" / "fresh.db"
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    monkeypatch.delenv("DATA_DIR_NAME", raising=False)
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(db_path))
    monkeypatch.setenv("GALGAME_DB_PATH", str(db_path))
    get_settings.cache_clear()
    try:
        yield db_path
    finally:
        get_settings.cache_clear()


async def test_fresh_db_seeds_presets_and_deepseek_as_sole_active_provider(isolated_fresh_db_path):
    db_path = isolated_fresh_db_path
    assert not db_path.exists()
    await init_db(db_path)
    async with get_db(db_path) as conn:
        provider_map = {p.id: p for p in await crud.list_providers(conn, mask=False)}
        for preset_id, preset in PROVIDER_PRESETS.items():
            assert provider_map[preset_id].chat_model == preset["default_chat_model"], preset_id
        active = await crud.get_active_provider_raw(conn)
        assert active is not None and active.id == "deepseek"
        assert (await crud.get_settings_raw(conn)).active_provider_id == "deepseek"
    assert await _active_ids(db_path) == ["deepseek"]

    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as client:
        resp = await client.get("/api/config")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["settings"]["active_provider_id"] == "deepseek"
    assert payload["active_provider"] is not None and payload["active_provider"]["id"] == "deepseek"


async def test_reinit_db_preserves_existing_active_provider_selection(isolated_fresh_db_path):
    db_path = isolated_fresh_db_path
    await init_db(db_path)
    async with get_db(db_path) as conn:
        assert await crud.set_active_provider(conn, "gemini") is True
    await init_db(db_path)
    async with get_db(db_path) as conn:
        active = await crud.get_active_provider_raw(conn)
        assert active is not None and active.id == "gemini"
        assert (await crud.get_settings_raw(conn)).active_provider_id == "gemini"
        assert await get_schema_version(conn) == 7
    assert await _active_ids(db_path) == ["gemini"]
    assert CURRENT_SCHEMA_VERSION == 7


async def test_legacy_db_seed_healing_and_user_customization_preserved(tmp_path):
    """Old DB missing siliconflow/moonshot is seeded; saved chat models stay untouched across restarts."""
    db_path = tmp_path / "legacy.db"
    await init_db(db_path)
    saved_models = {
        "gemini": "gemini-3.7-flash", "openai": "gpt-5.6-sol", "deepseek": "deepseek-v4-pro",
        "anthropic": "claude-5-sonnet-latest", "glm": "glm-5.3", "qwen": "qwen3.8-max", "custom": "deepseek-v4:latest",
    }
    async with get_db(db_path) as conn:
        await conn.execute("DELETE FROM providers WHERE id IN ('siliconflow', 'moonshot');")
        for pid, model in saved_models.items():
            await conn.execute("UPDATE providers SET chat_model = ? WHERE id = ?;", (model, pid))
        await conn.commit()
        for _ in range(2):
            await init_schema_and_seeds(conn)
        provs = {p.id: p for p in await crud.list_providers(conn, mask=False)}
    for pid in ("siliconflow", "moonshot"):
        assert provs[pid].is_active == 0
        assert provs[pid].chat_model == PROVIDER_PRESETS[pid]["default_chat_model"]
    for pid, model in saved_models.items():
        assert provs[pid].chat_model == model


@pytest.mark.parametrize(
    ("provider_id", "old_model", "old_effort", "expected_model", "expected_effort"),
    [
        ("anthropic", "claude-sonnet-4-20250514", None, "claude-sonnet-5-5", "none"),
        ("anthropic", "claude-haiku-4-20250414", None, "claude-haiku-5-5", "none"),
        ("anthropic", "claude-opus-4-20250514", None, "claude-opus-5-5", "none"),
        ("deepseek", "deepseek-chat", None, "deepseek-flash", "none"),
        ("deepseek", "deepseek-reasoner", "low", "deepseek-flash", "low"),
        ("deepseek", "my-proxy-model", "high", "my-proxy-model", "high"),
        ("xai", "grok-3", None, "grok-4.7", "low"),
        ("xai", "grok-3-mini", "high", "grok-4.7", "high"),
        ("gemini", "gemini-2.5-flash", "high", "gemini-3.8-flash", "high"),
        ("openai", "gpt-4o", None, "gpt-6-luna", "none"),
        ("openai", "gpt-4o-mini", None, "gpt-6-luna", "none"),
        ("openai", "gpt-4-turbo", None, "gpt-6-luna", "none"),
        ("openai", "gpt-3.5-turbo", None, "gpt-6-luna", "none"),
        ("openai", "o3-mini", "high", "gpt-6.1-sol", "high"),
        ("moonshot", "moonshot-v1-32k", None, "kimi-k3.1-pro", "low"),
        ("glm", "glm-4-plus", None, "glm-4.7-flash", "none"),
    ],
)
async def test_retired_models_migrate_keeping_key_and_custom_models(
    tmp_path, provider_id, old_model, old_effort, expected_model, expected_effort
):
    """A saved retired model becomes its current model on the next start; the stored key and the active
    flag stay as they were, a saved effort survives unless the migration sets one, and a model name that is
    not retired is left alone."""
    db_path = tmp_path / "migrate.db"
    sql = "SELECT api_key, is_active FROM providers WHERE id = ?;"
    await init_db(db_path)
    async with get_db(db_path) as conn:
        upd = ProviderUpdate(api_key="sk-saved-1234", chat_model=old_model, reasoning_effort=old_effort)
        await crud.update_provider(conn, provider_id, upd)
        row_before = tuple(await (await conn.execute(sql, (provider_id,))).fetchone())
    await init_db(db_path)
    async with get_db(db_path) as conn:
        row_after = tuple(await (await conn.execute(sql, (provider_id,))).fetchone())
        raw = await crud.get_provider_raw(conn, provider_id)
    assert row_after == row_before
    assert raw.api_key == "sk-saved-1234"
    assert (raw.chat_model, raw.reasoning_effort) == (expected_model, expected_effort)


async def test_retired_models_skip_custom_relay_base_url(tmp_path):
    """Only rows whose api_base_url is empty or the official host are rewritten; relays keep their model and effort."""
    db_path = tmp_path / "relay_migrate.db"
    await init_db(db_path)
    cases = [
        ("openai", "https://relay.example.com/v1", "gpt-4o", "high", "gpt-4o", "high"),
        ("gemini", "https://relay.example.com:abc/v1", "gemini-2.5-flash", "low", "gemini-2.5-flash", "low"),
        ("deepseek", "https://api.deepseek.com/v1", "deepseek-chat", None, "deepseek-flash", "none"),
        ("xai", "HTTPS://API.X.AI/", "grok-3", None, "grok-4.7", "low"),
        ("anthropic", "", "claude-sonnet-4-20250514", None, "claude-sonnet-5-5", "none"),
    ]
    async with get_db(db_path) as conn:
        for pid, base_url, model, effort, _, _ in cases:
            await crud.update_provider(conn, pid, ProviderUpdate(api_base_url=base_url, chat_model=model, reasoning_effort=effort))
    await init_db(db_path)
    async with get_db(db_path) as conn:
        for pid, _, _, _, exp_model, exp_effort in cases:
            raw = await crud.get_provider_raw(conn, pid)
            assert (raw.chat_model, raw.reasoning_effort) == (exp_model, exp_effort)


async def test_empty_chat_model_falls_back_to_preset_default_not_gpt4omini(tmp_path):
    db_path = tmp_path / "empty_model.db"
    await init_db(db_path)
    service = ChatService(db_path=db_path)
    for pid, blank, expected in [("deepseek", "", "deepseek-flash"), ("xai", "   ", "grok-4.7"), ("moonshot", "", "kimi-k3.1-pro")]:
        async with get_db(db_path) as conn:
            await conn.execute("UPDATE providers SET is_active = 0;")
            await conn.execute("UPDATE providers SET is_active = 1, chat_model = ? WHERE id = ?;", (blank, pid))
            await conn.execute("UPDATE settings SET active_provider_id = ? WHERE id = 1;", (pid,))
            await conn.commit()
        _, model_name, provider_id = await service._get_active_llm_adapter()
        assert (provider_id, model_name) == (pid, expected)

    # A custom non-preset provider with an empty chat_model falls back to the OpenAI preset default.
    async with get_db(db_path) as conn:
        await conn.execute(
            "INSERT INTO providers (id, name, api_base_url, api_key, chat_model, is_active) "
            "VALUES ('custom_unknown', 'My Unknown Provider', 'https://example.com/v1', 'key', '', 1);"
        )
        await conn.execute("UPDATE providers SET is_active = 0 WHERE id != 'custom_unknown';")
        await conn.execute("UPDATE settings SET active_provider_id = 'custom_unknown' WHERE id = 1;")
        await conn.commit()
    _, model_name, provider_id = await service._get_active_llm_adapter()
    assert (provider_id, model_name) == ("custom_unknown", "gpt-6-luna")


# --- Keys that can no longer be decrypted --------------------------------------------------------------------------

async def test_unreadable_encrypted_api_key_flagged_in_provider_responses(app_client, isolate_test_database, monkeypatch):
    await app_client.post("/api/providers", json={"id": "gemini", "api_key": "AIzaSyMovedKey12345678", "is_active": True})
    await app_client.post("/api/providers", json={"id": "openai", "api_key": "sk-readable-12345678"})
    async with get_db(isolate_test_database) as conn:
        gemini_cipher = (await (await conn.execute("SELECT api_key FROM providers WHERE id = 'gemini';")).fetchone())[0]
    assert is_encrypted_secret(gemini_cipher)
    monkeypatch.setattr(providers_crud, "decrypt_secret", lambda v: "" if v == gemini_cipher else real_decrypt(v))

    by_id = {p["id"]: p for p in (await app_client.get("/api/providers")).json()["providers"]}
    assert (by_id["gemini"]["api_key"], by_id["gemini"]["api_key_unreadable"]) == ("", True)
    assert (by_id["openai"]["api_key"], by_id["openai"]["api_key_unreadable"]) == ("sk-****5678", False)
    assert (by_id["deepseek"]["api_key"], by_id["deepseek"]["api_key_unreadable"]) == ("", False)
    assert (await app_client.get("/api/config")).json()["active_provider"]["api_key_unreadable"] is True


async def test_unreadable_api_key_test_guidance_and_custom_url_reset(app_client, isolate_test_database, monkeypatch):
    await app_client.post("/api/providers", json={"id": "deepseek", "api_key": "sk-moved-87654321"})
    await app_client.post(
        "/api/providers",
        json={"id": "custom", "api_base_url": "https://relay.example.com/v1", "api_key": "sk-moved-12345678", "is_active": True},
    )
    await app_client.post("/api/config", json={"allow_private_llm_endpoints": True})
    async with get_db(isolate_test_database) as conn:
        ciphers = {r[0] for r in await (await conn.execute("SELECT api_key FROM providers WHERE id IN ('deepseek', 'custom');")).fetchall()}
    monkeypatch.setattr(providers_crud, "decrypt_secret", lambda v: "" if v in ciphers else real_decrypt(v))

    test_resp = await app_client.post("/api/providers/test", json={"id": "deepseek"})
    assert test_resp.status_code == 400
    test_data = test_resp.json()
    assert test_data["summary_zh"] == "之前保存的 API 密钥无法读取"
    assert "设置中心 → 对话模型" in test_data["action_zh"] and "清除" not in test_data["action_zh"]

    # A custom endpoint may need no key at all (Ollama), so its test still goes out, without the unreadable key.
    sent = []
    monkeypatch.setattr(providers_router, "get_llm_adapter", lambda **kw: sent.append(kw["api_key"]) or SimpleNamespace(
        api_key=kw["api_key"], test_connection=AsyncMock(return_value=ProbeResult(success=True, message="ok"))))
    assert (await app_client.post("/api/providers/test", json={"id": "custom"})).json()["success"] is True
    assert sent == [""]

    save_resp = await app_client.post(
        "/api/providers",
        json={"id": "custom", "api_base_url": "http://127.0.0.1:11434/v1", "chat_model": "qwen3:latest", "is_active": True},
    )
    assert save_resp.status_code == 200
    assert save_resp.json()["provider"]["api_key_unreadable"] is False
