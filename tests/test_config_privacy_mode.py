"""The page needs to know about GALGAME2VOICE_PRIVACY_MODE so it does not keep
generated voice in the browser's Cache Storage either."""

from httpx import ASGITransport, AsyncClient

from galgame2voice.config import get_settings
from galgame2voice.main import create_app


async def _privacy_mode() -> object:
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as client:
        resp = await client.get("/api/config")
        assert resp.status_code == 200
        return resp.json().get("privacy_mode")


async def test_config_reports_privacy_mode(monkeypatch):
    monkeypatch.setattr(get_settings(), "privacy_mode", True)
    assert await _privacy_mode() is True
    monkeypatch.setattr(get_settings(), "privacy_mode", False)
    assert await _privacy_mode() is False
