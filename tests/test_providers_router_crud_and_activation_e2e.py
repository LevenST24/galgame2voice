"""E2E tests for /api/providers CRUD, activation switching, SSRF guards, and deletion guards."""

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.database import crud
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.security import url_guard


@pytest.fixture(autouse=True)
def mock_public_dns(monkeypatch):
    """Allow public hostnames to resolve without network while keeping private/loopback SSRF checks real."""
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


@pytest.mark.asyncio
async def test_providers_list_and_create_read_delete_e2e(app_client: AsyncClient):
    list_resp = await app_client.get("/api/providers")
    assert list_resp.status_code == 200
    body = list_resp.json()
    assert "providers" in body
    assert isinstance(body["providers"], list)
    assert len(body["providers"]) > 0

    create_payload = {
        "id": "e2e_custom_prov",
        "name": "E2E Custom Provider",
        "provider_type": "custom",
        "base_url": "https://api.example.com/v1",
        "chat_model": "gpt-4o-mini",
        "api_key": "sk-e2e-secret-key-987654",
    }
    create_resp = await app_client.post("/api/providers", json=create_payload)
    assert create_resp.status_code == 200

    get_resp = await app_client.get("/api/providers/e2e_custom_prov")
    assert get_resp.status_code == 200
    prov = get_resp.json()["provider"]
    assert prov["id"] == "e2e_custom_prov"
    assert prov["chat_model"] == "gpt-4o-mini"
    assert "sk-e2e-secret-key-987654" not in str(prov)

    del_resp = await app_client.delete("/api/providers/e2e_custom_prov")
    assert del_resp.status_code == 200
    assert (await app_client.get("/api/providers/e2e_custom_prov")).status_code == 404


@pytest.mark.asyncio
async def test_provider_activation_switches_active_flag_e2e(app_client: AsyncClient):
    await app_client.post(
        "/api/providers",
        json={
            "id": "prov_alpha",
            "name": "Alpha",
            "provider_type": "custom",
            "base_url": "https://alpha.example.com/v1",
            "chat_model": "alpha-1",
            "api_key": "sk-alpha-111111",
        },
    )
    await app_client.post(
        "/api/providers",
        json={
            "id": "prov_beta",
            "name": "Beta",
            "provider_type": "custom",
            "base_url": "https://beta.example.com/v1",
            "chat_model": "beta-1",
            "api_key": "sk-beta-222222",
        },
    )

    act_alpha = await app_client.post("/api/providers/prov_alpha/activate")
    assert act_alpha.status_code == 200
    assert (await app_client.get("/api/providers/prov_alpha")).json()["provider"]["is_active"] is True

    act_beta = await app_client.post("/api/providers/prov_beta/activate")
    assert act_beta.status_code == 200
    assert (await app_client.get("/api/providers/prov_beta")).json()["provider"]["is_active"] is True
    assert (await app_client.get("/api/providers/prov_alpha")).json()["provider"]["is_active"] is False

    missing_act = await app_client.post("/api/providers/nonexistent_prov/activate")
    assert missing_act.status_code == 404


@pytest.mark.asyncio
async def test_provider_ssrf_blocked_base_url_rejected_e2e(app_client: AsyncClient):
    for bad_url in (
        "http://169.254.169.254/latest/meta-data",
        "http://10.0.0.5/v1",
        "ftp://example.com/v1",
    ):
        resp = await app_client.post(
            "/api/providers",
            json={
                "id": "ssrf_test_prov",
                "name": "SSRF Test",
                "provider_type": "custom",
                "base_url": bad_url,
                "chat_model": "test-model",
            },
        )
        assert resp.status_code in (400, 422), f"Expected SSRF/scheme rejection for {bad_url}, got {resp.status_code}"


@pytest.mark.asyncio
async def test_provider_delete_guards_and_clear_api_key_e2e(app_client: AsyncClient):
    await app_client.post(
        "/api/providers",
        json={
            "id": "guard_prov",
            "name": "Guard Prov",
            "provider_type": "custom",
            "base_url": "https://guard.example.com/v1",
            "chat_model": "guard-1",
            "api_key": "sk-guard-secret-9999",
            "is_active": True,
        },
    )

    clear_resp = await app_client.put("/api/providers/guard_prov", json={"api_key": ""})
    assert clear_resp.status_code == 200
    async with get_db() as conn:
        raw = await crud.get_provider_raw(conn, "guard_prov")
        assert raw is not None
        assert raw.api_key == "sk-guard-secret-9999"

    missing_del = await app_client.delete("/api/providers/does_not_exist_999")
    assert missing_del.status_code == 404
