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


async def test_audio_responses_are_no_store_in_privacy_mode(monkeypatch):
    settings = get_settings()
    ephemeral = settings.audio_dir / "chunk_privacy_check.wav"
    cached = settings.audio_dir / "cache" / "cached_privacy_check.wav"
    ephemeral.parent.mkdir(parents=True, exist_ok=True)
    cached.parent.mkdir(parents=True, exist_ok=True)
    wav = b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80>\x00\x00"
    ephemeral.write_bytes(wav)
    cached.write_bytes(wav)

    monkeypatch.setattr(settings, "privacy_mode", True)
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as client:
        r_tmp = await client.get("/audio/chunk_privacy_check.wav")
        r_cache = await client.get("/audio/cache/cached_privacy_check.wav")
        assert r_tmp.status_code == 200
        assert r_cache.status_code == 200
        assert r_tmp.headers.get("Cache-Control") == "no-cache, no-store, must-revalidate"
        assert r_cache.headers.get("Cache-Control") == "no-cache, no-store, must-revalidate"

    monkeypatch.setattr(settings, "privacy_mode", False)
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as client:
        r_tmp = await client.get("/audio/chunk_privacy_check.wav")
        r_cache = await client.get("/audio/cache/cached_privacy_check.wav")
        assert r_tmp.headers.get("Cache-Control") == "private, max-age=0"
        assert r_cache.headers.get("Cache-Control") == "public, max-age=31536000, immutable"
