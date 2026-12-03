"""An address or model name copied from a doc page carries invisible zero-width characters; they are dropped."""

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.adapters.registry import get_llm_adapter
from galgame2voice.database import crud
from galgame2voice.database.models import ProviderUpdate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.services.chat_service import ChatService


@pytest.fixture
async def app_client(isolate_test_database):
    await init_db(isolate_test_database)
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as client:
        yield client


async def _stored(provider_id):
    async with get_db() as conn:
        return await crud.get_provider_raw(conn, provider_id)


@pytest.fixture
def upstream_urls(monkeypatch):
    sent = []
    orig_get, orig_post = httpx.AsyncClient.get, httpx.AsyncClient.post

    async def upstream(method, self_client, url, *args, **kwargs):
        if str(url).startswith("http://127.0.0.1:8080") or not str(url).startswith("http"):
            return await (orig_get if method == "GET" else orig_post)(self_client, url, *args, **kwargs)
        sent.append(str(url))
        return httpx.Response(200, json={"data": [{"id": "deepseek-flash"}], "choices": [{"message": {"content": "ok"}}]},
                              request=httpx.Request(method, str(url)))

    monkeypatch.setattr(httpx.AsyncClient, "get", lambda s, u, *a, **k: upstream("GET", s, u, *a, **k))
    monkeypatch.setattr(httpx.AsyncClient, "post", lambda s, u, *a, **k: upstream("POST", s, u, *a, **k))
    return sent


async def test_zero_width_space_after_the_address_is_dropped_on_save_and_test(app_client, upstream_urls):
    url = "https://api.deepseek.com/v1\u200b"
    saved = await app_client.post("/api/providers", json={
        "id": "deepseek", "api_base_url": url, "api_key": "sk-abcdefghijklmnop",
        "chat_model": "deepseek-flash", "is_active": True,
    })
    assert saved.status_code == 200
    assert (await _stored("deepseek")).api_base_url == "https://api.deepseek.com/v1"

    updated = await app_client.put("/api/providers/deepseek", json={"api_base_url": "\ufeffhttps://api.deepseek.com/v1\u2060"})
    assert updated.status_code == 200
    assert (await _stored("deepseek")).api_base_url == "https://api.deepseek.com/v1"

    tested = await app_client.post("/api/providers/test", json={
        "id": "deepseek", "api_base_url": url, "api_key": "sk-abcdefghijklmnop", "chat_model": "deepseek-flash",
    })
    assert tested.json()["success"] is True
    assert upstream_urls == ["https://api.deepseek.com/v1/models"]

    upstream_urls.clear()
    leading = await app_client.post("/api/providers/test", json={
        "id": "deepseek", "api_base_url": "\u200bhttps://api.deepseek.com/v1", "chat_model": "deepseek-flash",
    })
    assert leading.json()["success"] is True
    assert upstream_urls == ["https://api.deepseek.com/v1/models"]


async def test_zero_width_space_in_the_model_name_is_dropped_on_save(app_client):
    saved = await app_client.post("/api/providers", json={
        "id": "deepseek", "api_base_url": "https://api.deepseek.com/v1", "api_key": "sk-abcdefghijklmnop",
        "chat_model": "deepseek-flash\u200b",
    })
    assert saved.status_code == 200
    assert (await _stored("deepseek")).chat_model == "deepseek-flash"

    updated = await app_client.put("/api/providers/deepseek", json={"chat_model": "\u200cdeepseek-pro\u200d"})
    assert updated.status_code == 200
    assert (await _stored("deepseek")).chat_model == "deepseek-pro"

    created = await app_client.post("/api/providers", json={
        "id": "myrelay", "api_base_url": "https://relay.example.com/v1\u200b", "api_key": "sk-abcdefghijklmnop",
        "chat_model": "\u2060relay-model\ufeff",
    })
    assert created.status_code == 200
    stored = await _stored("myrelay")
    assert (stored.api_base_url, stored.chat_model) == ("https://relay.example.com/v1", "relay-model")


def test_an_address_already_saved_with_a_zero_width_space_still_works():
    adapter = get_llm_adapter("deepseek", api_key="sk-abcdefghijklmnop", base_url="https://api.deepseek.com/v1\u200b/")
    assert adapter.base_url == "https://api.deepseek.com/v1"


async def test_a_model_name_already_saved_with_a_zero_width_space_still_works(app_client, isolate_test_database):
    async with get_db() as conn:
        await crud.update_provider(conn, "deepseek", ProviderUpdate(
            api_base_url="https://api.deepseek.com/v1\u200b", api_key="sk-abcdefghijklmnop",
            chat_model="deepseek-flash\u200b", is_active=True,
        ))
        assert (await crud.get_provider_raw(conn, "deepseek")).chat_model == "deepseek-flash\u200b"
    adapter, model, _ = await ChatService(db_path=isolate_test_database)._get_active_llm_adapter(provider_id="deepseek")
    assert (adapter.base_url, model) == ("https://api.deepseek.com/v1", "deepseek-flash")


async def test_stored_host_with_zero_width_space_keeps_saved_key_on_test_and_save(app_client, upstream_urls):
    # DeepSeek's default base URL has no path; before this fix, a trailing U+200B sat on the host and saved.
    async with get_db() as conn:
        await crud.update_provider(conn, "deepseek", ProviderUpdate(
            api_base_url="https://api.deepseek.com\u200b", api_key="sk-abcdefghijklmnop",
            chat_model="deepseek-flash", is_active=True,
        ))
        await crud.update_provider(conn, "custom", ProviderUpdate(
            api_base_url="https://relay.example.com\u200b", api_key="sk-customsecretkey",
            chat_model="relay-model",
        ))

    tested = await app_client.post("/api/providers/test", json={
        "id": "deepseek", "api_base_url": "https://api.deepseek.com", "chat_model": "deepseek-flash",
    })
    assert tested.status_code == 200
    assert tested.json()["success"] is True
    assert upstream_urls == ["https://api.deepseek.com/models"]

    saved = await app_client.post("/api/providers", json={
        "id": "deepseek", "api_base_url": "https://api.deepseek.com", "chat_model": "deepseek-v4-pro",
    })
    assert saved.status_code == 200
    stored_ds = await _stored("deepseek")
    assert (stored_ds.api_base_url, stored_ds.api_key, stored_ds.chat_model) == (
        "https://api.deepseek.com", "sk-abcdefghijklmnop", "deepseek-v4-pro",
    )

    upstream_urls.clear()
    custom_saved = await app_client.post("/api/providers", json={
        "id": "custom", "api_base_url": "https://relay.example.com", "chat_model": "relay-model-2",
    })
    assert custom_saved.status_code == 200
    stored_custom = await _stored("custom")
    assert (stored_custom.api_base_url, stored_custom.api_key) == (
        "https://relay.example.com", "sk-customsecretkey",
    )


async def test_provider_test_without_explicit_url_cleans_stored_address_before_guard(app_client, upstream_urls):
    async with get_db() as conn:
        await crud.update_provider(conn, "deepseek", ProviderUpdate(
            api_base_url="\u200bhttps://api.deepseek.com/v1", api_key="sk-abcdefghijklmnop",
            chat_model="deepseek-flash",
        ))

    tested = await app_client.post("/api/providers/test", json={"id": "deepseek"})
    assert tested.status_code == 200
    assert tested.json()["success"] is True
    assert upstream_urls == ["https://api.deepseek.com/v1/models"]
