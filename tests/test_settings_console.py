"""Web management console routes, key masking, provider/voice/config APIs and log masking."""

import asyncio
import logging
import random
import time
from unittest.mock import AsyncMock, patch
import pytest
import httpx
from httpx import AsyncClient, ASGITransport

from galgame2voice.main import create_app
from galgame2voice.database.session import get_db, init_db
from galgame2voice.database import crud
from galgame2voice.database.crud import mask_api_key, is_masked_key
from galgame2voice.routers.health import GptSovitsTelemetry
from galgame2voice.security import url_guard
from galgame2voice.services.voice_manager import VoiceManager, set_voice_manager
from galgame2voice.utils.logger import MaskingFilter, MaskingFormatter, sanitize_error_detail

BASE = "http://127.0.0.1:8080"


def _client(app=None, **kwargs):
    return AsyncClient(transport=ASGITransport(app=app or create_app()), base_url=kwargs.pop("base_url", BASE), **kwargs)


@pytest.fixture
async def client():
    async with _client() as c:
        yield c


ADVERSARIAL_QUERY = (
    "token=%27%20OR%201=1--&script=%3Cscript%3Ealert(1)%3C/script%3E"
    "&name=%E5%A5%88%E9%A1%BB%E3%81%8D%E3%81%AE%E3%81%93"
)


@pytest.mark.parametrize(
    ("path", "location"),
    [
        ("/console", "/?settings=1"),
        ("/settings", "/?settings=1"),
        ("/console?token=sec123&lang=zh", "/?settings=1&token=sec123&lang=zh"),
        (f"/console?{ADVERSARIAL_QUERY}", f"/?settings=1&{ADVERSARIAL_QUERY}"),
        (f"/settings?{ADVERSARIAL_QUERY}", f"/?settings=1&{ADVERSARIAL_QUERY}"),
    ],
)
async def test_console_and_settings_redirect_keeping_query(path, location):
    async with _client(base_url="http://test", follow_redirects=False) as c:
        resp = await c.get(path)
    assert resp.status_code == 307
    assert resp.headers["location"] == location


async def test_follow_redirect_delivers_200_html():
    async with _client(base_url="http://test", follow_redirects=True) as c:
        resp = await c.get("/console?tab=voice&profile=1")
    assert resp.status_code == 200
    assert "text/html" in resp.headers.get("content-type", "")
    assert "Gal2Voice" in resp.text or "galgame2voice" in resp.text


@pytest.mark.parametrize(
    ("raw", "masked"),
    [
        (None, ""), ("", ""), ("12345", "********"), ("sk-1234567890abcdef", "sk-****cdef"),
        ("1234567890:ABCdefGhI", "123****fGhI"), ("   ", ""), ("1", "********"), ("1234", "********"),
        ("12345678", "********"), ("sk-", "********"), ("sk-1234", "********"),
        ("sk-123456", "sk-****3456"), ("abcdefghi", "abc****fghi"), ("0123456789", "012****6789"),
    ],
)
def test_mask_api_key(raw, masked):
    assert mask_api_key(raw) == masked


def test_mask_api_key_special_characters_and_is_masked_key():
    masked_sp = mask_api_key("sk-!@#$%^&*()_+=-~`{}[]")
    assert masked_sp.startswith("sk-****")
    assert masked_sp.endswith("[]")
    masked_uni = mask_api_key("sk-秘密のキーTokyoJapan2026")
    assert masked_uni.startswith("sk-****")
    assert masked_uni.endswith("2026")
    assert "****" in mask_api_key("key_🔑🔒🛡️_secret_token_1234")
    for value, expected in [
        ("sk-****cdef", True), ("123****GhI", True), ("sk-plain-secret-key-123", False), (None, False),
        ("", False), ("********", True), ("****", True), ("Bearer secret_token", False),
    ]:
        assert is_masked_key(value) is expected


async def test_provider_delete_endpoint(client):
    await client.post("/api/providers", json={
        "id": "prov_to_delete", "name": "Delete Me", "api_base_url": "https://api.example.com", "chat_model": "test",
    })
    del_resp = await client.delete("/api/providers/prov_to_delete")
    assert del_resp.status_code == 200
    assert del_resp.json()["status"] == "deleted"
    assert (await client.get("/api/providers/prov_to_delete")).status_code == 404


async def test_voice_profiles_crud(client):
    create_resp = await client.post("/api/voice/profiles", json={
        "name": "ConsoleTestCharacter",
        "description": "Character for Console UI Test",
        "gpt_weights_path": "weights/char.ckpt",
        "sovits_weights_path": "weights/char.pth",
        "refer_audio_path": "audio/ref.ogg",
        "refer_text": "テストテキストです。",
        "refer_language": "ja",
    })
    assert create_resp.status_code == 201
    profile_id = create_resp.json()["id"]
    update_resp = await client.put(f"/api/voice/profiles/{profile_id}", json={
        "description": "Updated character description", "prompt_lang": "zh",
    })
    assert update_resp.status_code == 200
    assert update_resp.json()["profile"]["description"] == "Updated character description"
    list_resp = await client.get("/api/voice/profiles")
    assert list_resp.status_code == 200
    assert any(p["name"] == "ConsoleTestCharacter" for p in list_resp.json()["profiles"])
    assert (await client.delete(f"/api/voice/profiles/{profile_id}")).status_code == 200


async def test_inference_parameters_persistence(client):
    knobs = {
        "text_split_method": "cut5", "speed_factor": 1.15, "temperature": 0.85, "top_k": 20, "top_p": 0.95,
        "fragment_interval": 0.25, "seed": 42, "batch_size": 2, "max_history_messages": 15,
        "audio_retention_minutes": 45,
    }
    post_resp = await client.post("/api/config", json={"settings": {**knobs, "gpt_sovits_url": "http://127.0.0.1:9880"}})
    assert post_resp.status_code == 200
    get_resp = await client.get("/api/config")
    assert get_resp.status_code == 200
    s = get_resp.json()["settings"]
    for key, value in knobs.items():
        assert s[key] == value


async def test_system_status_diagnostics_and_hardware_telemetry(client):
    resp = await client.get("/api/system/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] in ("healthy", "degraded")
    assert data["app"]["name"] == "galgame2voice"
    assert data["database"]["wal_mode"] is True
    assert "gpt_sovits" in data
    assert "storage" in data
    hw = data["hardware"]
    assert isinstance(hw["gpu_available"], bool)
    assert isinstance(hw["gpu_name"], str)
    assert isinstance(hw["fp32_forced"], bool)
    assert hw["system_memory_gb"] is None or isinstance(hw["system_memory_gb"], (int, float))
    assert hw["system_memory_avail_gb"] is None or isinstance(hw["system_memory_avail_gb"], (int, float))


def test_masking_filter_telegram_token():
    sanitized = MaskingFilter.sanitize("Initialized bot with token 123456789:ABCDefgh-1234567890abcdefghijklmn")
    assert "ABCDefgh-1234567890abcdefghijklmn" not in sanitized
    assert "[MASKED_TELEGRAM_TOKEN]" in sanitized


def test_masking_filter_json_key_value():
    sanitized = MaskingFilter.sanitize('Config payload: {"api_key": "sk-real-secret-12345678", "password": "superpassword123"}')
    assert "sk-real-secret-12345678" not in sanitized
    assert "superpassword123" not in sanitized
    assert '"api_key": "****"' in sanitized or '"api_key": "****"' in sanitized.lower()


@pytest.mark.parametrize(
    ("raw", "secrets", "needles"),
    [
        ("GET /v1/models?api_key=sk-1234567890&token=secrettoken123 HTTP/1.1",
         ("sk-1234567890", "secrettoken123"), ("api_key=[MASKED]", "token=[MASKED]")),
        ("Requesting URL: https://api.provider.com/v1/chat?key=mysecretkey123&user=test", ("mysecretkey123",), ("key=[MASKED]",)),
        ("Requesting URL: https://api.provider.com/v1/chat?secret=shhhhhhh12345&mode=fast", ("shhhhhhh12345",), ("secret=[MASKED]",)),
        ("Requesting URL: https://api.provider.com/v1/chat?password=mypassword999&auth=1", ("mypassword999",), ("password=[MASKED]",)),
    ],
)
def test_masking_filter_url_query(raw, secrets, needles):
    sanitized = MaskingFilter.sanitize(raw)
    for secret in secrets:
        assert secret not in sanitized
    for needle in needles:
        assert needle in sanitized


SECRET_CORPUS = {
    "openai_std": "sk-1234567890abcdefghijklmnopqrstuvwxyzAB",
    "openai_long": "sk-proj-1234567890abcdefghijklmnopqrstuvwxyz1234567890",
    "google_gemini": "AIzaSyD_abcdefghijklmnopqrstuvwxyz12345",
    "huggingface": "hf_abcdefghijklmnopqrstuvwxyz12345678",
    "bearer_token": "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.e30.t-IDcSemACt8x4iTMCda8Yhe3iZaWbvV5XKSTbuAn0M",
    "tg_url": "https://api.telegram.org/bot1234567890:AAH_abcdefghijklmnopqrstuvwxyz12345/getMe",
    "tg_token_standalone": "1234567890:AAH_abcdefghijklmnopqrstuvwxyz12345",
    "url_query_key": "https://api.example.com/v1?api_key=secret_query_key_99999&user=alice",
    "url_query_token": "https://api.example.com/v1?token=secret_query_token_88888&user=bob",
    "json_api_key": '"api_key": "sec_json_api_key_77777"',
    "json_password": '"password": "MySuperSecretPassword123!"',
    "unquoted_token": "Console token: sec_unquoted_token_66666",
    "unquoted_api_key": "api_key=sec_unquoted_key_55555",
    "unquoted_secret": "client_secret: sec_client_secret_44444",
    "unquoted_auth_token": "auth_token: sec_auth_token_33333",
}


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("token: 987654321_secret_token", "987654321_secret_token"),
        ("api_key = abcdef12345678_sec", "abcdef12345678_sec"),
        ("console_token: sec_console_token_9999", "sec_console_token_9999"),
        ("auth_token: bearer_xyz_99887766", "bearer_xyz_99887766"),
        ("client_secret: clnt_sec_1122334455", "clnt_sec_1122334455"),
        ("Config: {api_key: secret_key_in_braces, user: alice}", "secret_key_in_braces"),
        ("Status: password=my_plain_pass_123; role=admin", "my_plain_pass_123"),
    ],
)
def test_masking_filter_unquoted_token_edge_cases(text, secret):
    assert secret not in MaskingFilter.sanitize(text)


def test_masking_filter_dict_args():
    record = logging.LogRecord(
        name="test", level=logging.INFO, pathname=__file__, lineno=1, msg="Config loaded",
        args={"key": SECRET_CORPUS["google_gemini"], "val": "normal"}, exc_info=None,
    )
    assert MaskingFilter().filter(record) is True
    assert SECRET_CORPUS["google_gemini"] not in str(record.args)


def test_sanitize_error_detail_null_and_diverse_types():
    assert sanitize_error_detail(None) == ""
    assert sanitize_error_detail("") == ""
    assert sanitize_error_detail(12345) == "12345"

    class CustomObj:
        def __str__(self):
            return f"CustomObj with api_key={SECRET_CORPUS['openai_std']}"

    sanitized = sanitize_error_detail(CustomObj())
    assert SECRET_CORPUS["openai_std"] not in sanitized
    assert "api_key=****" in sanitized


def test_masking_formatter_nested_exception_chain():
    keys_list = list(SECRET_CORPUS.values())

    def recursive_raise(depth: int):
        if depth >= len(keys_list):
            raise ValueError(f"Deepest exception: {keys_list[-1]}")
        try:
            recursive_raise(depth + 1)
        except Exception as inner:
            raise RuntimeError(f"Level {depth} failed: {keys_list[depth]}") from inner

    try:
        recursive_raise(0)
    except Exception as exc:
        captured_exc = exc
    formatter = MaskingFormatter(fmt="%(asctime)s [%(levelname)s]: %(message)s")
    record = logging.LogRecord(
        name="test.deep_exc", level=logging.ERROR, pathname=__file__, lineno=100,
        msg="Exception caught in pipeline", args=(),
        exc_info=(type(captured_exc), captured_exc, captured_exc.__traceback__),
    )
    for output in (formatter.format(record), formatter.formatException(record.exc_info)):
        for name, raw_secret in SECRET_CORPUS.items():
            if name == "bearer_token":
                assert raw_secret.split()[1] not in output
            elif name in ("json_api_key", "json_password"):
                assert raw_secret.split(":")[1].replace('"', "").strip() not in output
            elif name.startswith("unquoted_"):
                val = raw_secret.split(":")[1].strip() if ":" in raw_secret else raw_secret.split("=")[1].strip()
                assert val not in output
            elif name == "tg_url":
                assert "1234567890:AAH_abcdefghijklmnopqrstuvwxyz12345" not in output
            else:
                assert raw_secret not in output, f"Secret {name} leaked in formatted traceback!"


def test_api_key_masking_filter_sanitizes_all_sensitive_tokens():
    filter_instance = MaskingFilter()
    samples = [
        ("Connecting with key sk-proj-1234567890abcdef1234567890 to API", "sk-pro****7890"),
        ("Authorization: Bearer mySecretToken1234567890xyz", "Bearer [MASKED_TOKEN]"),
        ("Bot initialized with token 1234567890:ABCDefgh-123456789012345678901234567890", "1234567890:[MASKED_TELEGRAM_TOKEN]"),
        ('{"api_key": "super_secret_key_value_999"}', '{"api_key": "****"}'),
        ("https://api.provider.com/v1/chat?api_key=secretKey123456", "https://api.provider.com/v1/chat?api_key=[MASKED]"),
    ]
    for raw, expected_substr in samples:
        sanitized = filter_instance.sanitize(raw)
        assert expected_substr in sanitized
        assert "1234567890abcdef1234567890" not in sanitized
        assert "super_secret_key_value_999" not in sanitized
        assert "secretKey123456" not in sanitized
    record = logging.LogRecord(
        name="test_logger", level=logging.INFO, pathname=__file__, lineno=10,
        msg="Sending request with key: %s and header %s",
        args=("sk-proj-9876543210abcdef9876543210", "Bearer secretToken12345678"), exc_info=None,
    )
    filter_instance.filter(record)
    assert "9876543210abcdef" not in str(record.args)
    assert "secretToken12345678" not in str(record.args)


CANONICAL_PROVIDERS = ["gemini", "openai", "anthropic", "deepseek", "xai", "siliconflow", "custom"]


@pytest.fixture
def mock_dns_resolution(monkeypatch):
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
async def app_client(isolate_test_database, mock_dns_resolution):
    await init_db(isolate_test_database)
    async with _client() as c:
        yield c


def make_http_mocks(matchers: dict):
    """Patches httpx.AsyncClient get/post with URL-pattern matchers."""
    originals = {"GET": httpx.AsyncClient.get, "POST": httpx.AsyncClient.post}
    defaults = {
        "GET": {"data": [{"id": "default-mock-model"}]},
        "POST": {"choices": [{"message": {"role": "assistant", "content": "pong"}}]},
    }

    def make(method):
        async def mocked(self_client, url, *args, **kwargs):
            url_str = str(url)
            if (not url_str.startswith(("http://", "https://"))) or url_str.startswith(BASE):
                return await originals[method](self_client, url, *args, **kwargs)
            for pattern, resp in matchers.items():
                if pattern in url_str:
                    return resp(method, url_str, kwargs) if callable(resp) else resp
            return httpx.Response(200, json=defaults[method], request=httpx.Request(method, url_str))
        return mocked

    return patch.object(httpx.AsyncClient, "get", make("GET")), patch.object(httpx.AsyncClient, "post", make("POST"))


async def test_no_get_endpoint_leaks_plaintext_keys(app_client):
    secrets = {pid: f"high-entropy-secret-{pid}-Z7x9Q2wE4rT6yU8i" for pid in CANONICAL_PROVIDERS}
    for pid, secret in secrets.items():
        await app_client.post("/api/providers", json={
            "id": pid, "api_key": secret, "custom_headers": {"Authorization": f"Bearer {secret}"},
        })
    paths = ["/api/providers"] + [f"/api/providers/{pid}" for pid in secrets]
    for path in paths:
        resp = await app_client.get(path)
        assert resp.status_code == 200
        for secret in secrets.values():
            assert secret not in resp.text, f"Plaintext secret leaked in GET {path}!"
    await app_client.post("/api/providers/xai/activate")
    for path in ("/api/config", "/api/system/status"):
        resp = await app_client.get(path)
        assert resp.status_code == 200
        for secret in secrets.values():
            assert secret not in resp.text, f"Plaintext secret leaked in GET {path}!"


async def test_malformed_and_adversarial_provider_ids(app_client):
    assert (await app_client.post("/api/providers", json={"id": ""})).status_code in (400, 422)
    assert (await app_client.post("/api/providers", json={"id": "a" * 65})).status_code in (400, 422)
    sqli_id = "openai' OR '1'='1"
    r3 = await app_client.post("/api/providers", json={"id": sqli_id, "chat_model": "test"})
    assert r3.status_code in (200, 422)
    if r3.status_code == 200:
        assert (await app_client.get(f"/api/providers/{sqli_id}")).status_code in (200, 404)


async def test_concurrent_provider_switching_burst_on_seeded_providers(app_client):
    for pid in CANONICAL_PROVIDERS:
        assert (await app_client.post(f"/api/providers/{pid}/activate")).status_code == 200

    async def activate_worker(provider_id: str):
        res = await app_client.post(f"/api/providers/{provider_id}/activate")
        return res.status_code, res.json()

    results = await asyncio.gather(*(activate_worker(random.choice(CANONICAL_PROVIDERS)) for _ in range(20)))
    for status_code, data in results:
        assert status_code == 200
        assert data["status"] == "success"
    list_resp = await app_client.get("/api/providers")
    assert list_resp.status_code == 200
    assert len([p for p in list_resp.json()["providers"] if p.get("is_active")]) == 1


async def test_concurrent_activation_of_unseeded_provider_has_no_insert_race(app_client):
    """Ten concurrent activations of a provider not yet in SQLite must all succeed (no UNIQUE-constraint 500)."""
    async def activate_unseeded(provider_id: str):
        try:
            return (await app_client.post(f"/api/providers/{provider_id}/activate")).status_code
        except Exception:
            return 500

    codes = await asyncio.gather(*[activate_unseeded("siliconflow") for _ in range(10)])
    assert all(c == 200 for c in codes) and not any(c == 500 for c in codes)


async def test_valid_parameters_mock_success_and_latency(app_client):
    mock_models = httpx.Response(
        200, json={"data": [{"id": "grok-3"}, {"id": "grok-3-mini"}]},
        request=httpx.Request("GET", "https://api.x.ai/v1/models"),
    )
    p_get, p_post = make_http_mocks({"api.x.ai": mock_models})
    with p_get, p_post:
        t0 = time.perf_counter()
        resp = await app_client.post("/api/providers/test", json={
            "id": "xai", "api_key": "xai-valid-emp-test-key-123", "chat_model": "grok-3",
        })
        elapsed = time.perf_counter() - t0
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    assert isinstance(data["latency_ms"], (int, float))
    assert data["latency_ms"] >= 0
    assert "grok-3" in data.get("models", [])
    assert elapsed < 3.0, f"Execution took {elapsed}s, expected < 3.0s"


async def test_concurrent_connectivity_tests_no_stall(app_client):
    mock_resp = httpx.Response(
        200, json={"data": [{"id": "grok-3"}, {"id": "llama-3.3-70b-versatile"}]},
        request=httpx.Request("GET", "https://api.openai.com/v1/models"),
    )
    p_get, p_post = make_http_mocks({"models": mock_resp})
    with p_get, p_post:
        t0 = time.perf_counter()

        async def probe(idx: int):
            provider = "xai" if idx % 2 == 0 else "deepseek"
            return await app_client.post("/api/providers/test", json={
                "id": provider, "api_key": f"{provider}-concurrent-key-{idx}",
            })

        responses = await asyncio.gather(*[probe(i) for i in range(10)])
        elapsed = time.perf_counter() - t0
    assert len(responses) == 10
    for r in responses:
        assert r.status_code == 200
    assert elapsed < 20.0, f"10 concurrent requests took {elapsed:.2f}s, expected < 20.0s"


# The request-rate limiter is disabled in the concurrency tests below on purpose:
# they stress database concurrency, and the admin-mutation budget is verified in
# tests/test_rate_limit.py.

async def test_concurrent_settings_updates(monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_RATE_LIMIT_DISABLED", "1")
    app = create_app()

    async def worker(idx: int):
        async with _client(app) as c:
            resp = await c.post("/api/config", json={"settings": {
                "speed_factor": 1.0 + (idx % 10) * 0.05,
                "temperature": 0.5 + (idx % 5) * 0.1,
                "top_k": 10 + (idx % 20),
                "seed": idx,
            }})
            assert resp.status_code == 200
            assert resp.json()["status"] == "success"

    results = await asyncio.gather(*[worker(i) for i in range(50)], return_exceptions=True)
    for r in results:
        assert not isinstance(r, Exception), f"Concurrent settings update failed: {r}"
    async with get_db() as conn:
        final_settings = await crud.get_settings_raw(conn)
        assert final_settings.id == 1
        assert final_settings.top_k >= 10


async def test_concurrent_provider_activation_race(monkeypatch):
    """30 concurrent activations leave exactly one active provider, matching settings.active_provider_id."""
    monkeypatch.setenv("GALGAME2VOICE_RATE_LIMIT_DISABLED", "1")
    monkeypatch.setattr("galgame2voice.security.url_guard._resolve_host", lambda host, port: (True, ""))
    provider_ids = [f"race_prov_{i}" for i in range(5)]
    async with _client() as c:
        for pid in provider_ids:
            await c.post("/api/providers", json={
                "id": pid, "name": f"Provider {pid}", "api_base_url": "https://api.test.com/v1",
                "api_key": f"sk-secret-{pid}-12345678", "chat_model": "test-model",
            })

        async def activate_worker(worker_id: int):
            resp = await c.post(f"/api/providers/{provider_ids[worker_id % len(provider_ids)]}/activate")
            assert resp.status_code == 200

        results = await asyncio.gather(*[activate_worker(i) for i in range(30)], return_exceptions=True)
        for r in results:
            assert not isinstance(r, Exception), f"Activation race error: {r}"
        async with get_db() as conn:
            cursor = await conn.execute("SELECT id FROM providers WHERE is_active = 1;")
            active_rows = await cursor.fetchall()
            assert len(active_rows) == 1, f"Expected 1 active provider, got {len(active_rows)}"
            assert (await crud.get_settings_raw(conn)).active_provider_id == active_rows[0][0]
        for pid in provider_ids:
            await c.delete(f"/api/providers/{pid}")


async def test_concurrent_masked_form_submissions_under_load(monkeypatch):
    """40 concurrent masked/omitted-key submissions never erase the stored secret."""
    monkeypatch.setenv("GALGAME2VOICE_RATE_LIMIT_DISABLED", "1")
    target = "concurrent_mask_target"
    real_api_key = "sk-super-secret-production-key-999888777"
    async with _client() as c:
        await c.post("/api/providers", json={
            "id": target, "name": "Concurrent Mask Target", "api_base_url": "https://api.test.com/v1",
            "api_key": real_api_key, "chat_model": "model-v1",
        })

        async def submit_worker(worker_id: int):
            resp = await c.post("/api/providers", json={
                "id": target,
                "name": f"Target Updated Worker {worker_id}",
                "api_key": "sk-****8777" if worker_id % 5 != 0 else "",
                "chat_model": f"model-v{worker_id % 3}",
            })
            assert resp.status_code == 200

        results = await asyncio.gather(*[submit_worker(i) for i in range(40)], return_exceptions=True)
        for r in results:
            assert not isinstance(r, Exception), f"Worker error: {r}"
        async with get_db() as conn:
            assert (await crud.get_provider_raw(conn, target)).api_key == real_api_key
        await c.delete(f"/api/providers/{target}")


async def test_config_update_ignores_unknown_fields(client):
    resp = await client.post("/api/config", json={
        "malicious_sql_injection": "DROP TABLE settings;",
        "__proto__": {"polluted": True},
        "speed_factor": 1.05,
        "text_split_method": "cut2",
    })
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "success"
    assert data["settings"]["speed_factor"] == 1.05
    assert data["settings"]["text_split_method"] == "cut2"


async def test_provider_upsert_special_characters_and_headers(client):
    prov_id = "custom-special_123"
    resp = await client.post("/api/providers", json={
        "id": prov_id,
        "name": "特殊プロバイダー (Special Provider)",
        "api_base_url": "https://api.special.org/v1",
        "api_key": "sk-special-prov-key-9999",
        "chat_model": "special-llm-v1",
        "custom_headers": {
            "X-Custom-Header": "Value-123",
            "Authorization-Extra": "Bearer extra_token",
            "Nested-Config": {"key": "val"},
        },
    })
    assert resp.status_code == 200
    p = resp.json()["provider"]
    assert p["name"] == "特殊プロバイダー (Special Provider)"
    assert p["api_key"] == "sk-****9999"
    get_resp = await client.get(f"/api/providers/{prov_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["provider"]["custom_headers"]["X-Custom-Header"] == "Value-123"
    await client.delete(f"/api/providers/{prov_id}")


@pytest.mark.parametrize("status_code", [403, 404, 500, 502, 503])
async def test_provider_test_http_error_statuses(status_code):
    orig = {"get": httpx.AsyncClient.get, "post": httpx.AsyncClient.post}
    mock_response = httpx.Response(
        status_code=status_code,
        text=f"Simulated HTTP {status_code} Error from Upstream Provider",
        request=httpx.Request("GET", "https://api.openai.com/v1/models"),
    )

    def conditional(method):
        async def call(self_client, url, *args, **kwargs):
            if "api.openai.com" in str(url):
                return mock_response
            return await orig[method](self_client, url, *args, **kwargs)
        return call

    with patch.object(httpx.AsyncClient, "get", conditional("get")), \
         patch.object(httpx.AsyncClient, "post", conditional("post")):
        async with _client() as c:
            resp = await c.post("/api/providers/test", json={
                "id": "openai", "api_key": "sk-testkey12345678", "base_url": "https://api.openai.com/v1",
            })
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is False
    assert str(status_code) in data["message"] or "Authentication" in data["message"] or "Provider test returned" in data["message"] or "Invalid credentials" in data["message"]


async def test_system_status_timeout_and_recovery():
    app = create_app()
    for status, latency, error, overall in (
        ("unreachable", 2000.0, "ConnectTimeout", "degraded"),
        ("reachable", 12.5, None, "healthy"),
    ):
        with patch("galgame2voice.routers.health._probe_gpt_sovits", new_callable=AsyncMock) as mock_probe:
            mock_probe.return_value = GptSovitsTelemetry(
                status=status, base_url="http://127.0.0.1:9880", latency_ms=latency, error=error,
            )
            async with _client(app) as c:
                resp = await c.get("/api/system/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == overall
        assert data["gpt_sovits"]["status"] == status
        assert data["gpt_sovits"]["error"] == error


async def test_voice_profile_id_negative_or_zero_returns_422(client):
    res = await client.get("/api/voice/profiles/0")
    assert res.status_code == 422
    assert "positive integer" in res.json()["detail"]
    assert (await client.get("/api/voice/profiles/-5")).status_code == 422
    assert (await client.put("/api/voice/profiles/0", json={"name": "test"})).status_code == 422
    assert (await client.delete("/api/voice/profiles/0")).status_code == 422


@pytest.mark.parametrize(
    ("body", "status"),
    [({}, 400), ({"profile_name": "   "}, 400), ({"profile_id": -1}, 422), ({"profile_id": 9999}, 404)],
)
async def test_voice_switch_validation(client, body, status):
    assert (await client.post("/api/voice/switch", json=body)).status_code == status


@pytest.mark.parametrize("name", ["", "x" * 101])
async def test_voice_profile_create_length_bounds(client, name):
    res = await client.post("/api/voice/profiles", json={
        "name": name, "gpt_weights_path": "a.ckpt", "sovits_weights_path": "a.pth",
    })
    assert res.status_code == 422


async def test_voice_profiles_crud_and_switch_api(isolate_test_database, mock_gpt_sovits, sample_voice_profile):
    await init_db(isolate_test_database)
    set_voice_manager(VoiceManager(gpt_sovits_client_or_server=mock_gpt_sovits, db_path=isolate_test_database))
    async with _client() as c:
        post_resp = await c.post("/api/voice/profiles", json=sample_voice_profile)
        assert post_resp.status_code == 201
        data = post_resp.json()
        profile_id = data["id"]
        assert data["name"] == "Arona"
        list_resp = await c.get("/api/voice/profiles")
        assert list_resp.status_code == 200
        assert len(list_resp.json()["profiles"]) >= 1
        get_resp = await c.get(f"/api/voice/profiles/{profile_id}")
        assert get_resp.status_code == 200
        assert get_resp.json()["profile"]["name"] == "Arona"
        switch_resp = await c.post("/api/voice/switch", json={"profile_id": profile_id})
        assert switch_resp.status_code == 200
        assert switch_resp.json()["status"] == "switched"
        assert mock_gpt_sovits.current_gpt_weights == sample_voice_profile["gpt_weights_path"]
        del_resp = await c.delete(f"/api/voice/profiles/{profile_id}")
        assert del_resp.status_code == 200
        assert del_resp.json()["status"] == "deleted"
