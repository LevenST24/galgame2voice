"""E2E tests for provider model/base_url updates and encrypted API key preservation."""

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
async def test_updating_model_and_base_url_preserves_encrypted_api_key_e2e(app_client: AsyncClient):
    original_key = "sk-preserve-me-abcdef123456"
    create_resp = await app_client.post(
        "/api/providers",
        json={
            "id": "preserve_prov",
            "name": "Preserve Prov",
            "provider_type": "custom",
            "base_url": "https://v1.example.com/v1",
            "chat_model": "model-v1",
            "api_key": original_key,
        },
    )
    assert create_resp.status_code == 200

    async with get_db() as conn:
        raw_before = await crud.get_provider_raw(conn, "preserve_prov")
        assert raw_before is not None
        assert raw_before.api_key == original_key

    # Update model via PUT without sending api_key
    put_resp = await app_client.put(
        "/api/providers/preserve_prov",
        json={"chat_model": "model-v2"},
    )
    assert put_resp.status_code == 200
    updated = (await app_client.get("/api/providers/preserve_prov")).json()["provider"]
    assert updated["chat_model"] == "model-v2"

    async with get_db() as conn:
        raw_after_put = await crud.get_provider_raw(conn, "preserve_prov")
        assert raw_after_put.api_key == original_key

    # Update via POST with masked key should also preserve original key
    masked_key = updated.get("api_key") or "sk-p****3456"
    post_resp = await app_client.post(
        "/api/providers",
        json={
            "id": "preserve_prov",
            "chat_model": "model-v3",
            "api_key": masked_key,
        },
    )
    assert post_resp.status_code == 200

    async with get_db() as conn:
        raw_after_post = await crud.get_provider_raw(conn, "preserve_prov")
        assert raw_after_post.api_key == original_key


@pytest.mark.asyncio
async def test_updating_with_new_api_key_reencrypts_and_replaces_e2e(app_client: AsyncClient):
    await app_client.post(
        "/api/providers",
        json={
            "id": "rotate_prov",
            "name": "Rotate Prov",
            "provider_type": "custom",
            "base_url": "https://rotate.example.com/v1",
            "chat_model": "rotate-1",
            "api_key": "sk-old-key-111111",
        },
    )

    new_key = "sk-new-key-999999"
    resp = await app_client.put("/api/providers/rotate_prov", json={"api_key": new_key})
    assert resp.status_code == 200

    async with get_db() as conn:
        raw = await crud.get_provider_raw(conn, "rotate_prov")
        assert raw.api_key == new_key
