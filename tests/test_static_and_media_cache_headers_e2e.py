"""E2E tests for static, audio, and media cache headers and traversal guards."""

from pathlib import Path

import httpx
import pytest

from galgame2voice.config import get_settings
from galgame2voice.main import create_app


@pytest.fixture
def static_audio_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    frontend_dir = tmp_path / "static"
    assets_dir = frontend_dir / "assets"
    assets_dir.mkdir(parents=True)
    (frontend_dir / "index.html").write_text("<html><body>ok</body></html>", encoding="utf-8")
    (frontend_dir / "favicon.ico").write_bytes(b"\x00\x00\x01\x00")
    (assets_dir / "app.abc123.js").write_text("console.log('ok');", encoding="utf-8")

    audio_dir = tmp_path / "audio"
    audio_cache_dir = audio_dir / "cache"
    audio_cache_dir.mkdir(parents=True)
    (audio_dir / "voice.wav").write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
    (audio_cache_dir / "cached.wav").write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")

    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("STATIC_DIR_NAME", str(frontend_dir))
    monkeypatch.setenv("AUDIO_DIR_NAME", str(audio_dir))
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "1")
    monkeypatch.setenv("PRIVACY_MODE", "0")
    get_settings.cache_clear()
    return {"root": tmp_path, "frontend": frontend_dir, "audio": audio_dir}


async def test_static_cache_control_headers_e2e(static_audio_env: dict[str, Path]) -> None:
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        # Entry HTML must revalidate
        idx = await client.get("/static/index.html")
        assert idx.status_code == 200
        assert idx.headers["cache-control"] == "no-cache"

        # Fingerprinted asset is immutable
        asset = await client.get("/static/assets/app.abc123.js")
        assert asset.status_code == 200
        assert asset.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert "etag" in asset.headers

        # HEAD on fingerprinted asset preserves Cache-Control and returns empty body
        head_asset = await client.head("/static/assets/app.abc123.js")
        assert head_asset.status_code == 200
        assert head_asset.content == b""
        assert head_asset.headers["cache-control"] == "public, max-age=31536000, immutable"

        # Non-fingerprinted static file gets 1h public cache
        ico = await client.get("/static/favicon.ico")
        assert ico.status_code == 200
        assert ico.headers["cache-control"] == "public, max-age=3600"

        # 404 on /static/assets/ must NOT be cached immutably
        missing = await client.get("/static/assets/does-not-exist.js")
        assert missing.status_code == 404
        assert missing.headers["cache-control"] == "no-cache, no-store, must-revalidate"


async def test_audio_cache_control_and_privacy_mode_e2e(
    static_audio_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        # Cached audio is immutable + Accept-Ranges: bytes
        cached = await client.get("/audio/cache/cached.wav")
        assert cached.status_code == 200
        assert cached.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert cached.headers.get("accept-ranges") == "bytes"

        # Non-cached audio is private, max-age=0
        voice = await client.get("/audio/voice.wav")
        assert voice.status_code == 200
        assert voice.headers["cache-control"] == "private, max-age=0"

        # 404 on /audio/cache/ must NOT be cached immutably
        missing = await client.get("/audio/cache/missing.wav")
        assert missing.status_code == 404
        assert missing.headers["cache-control"] == "no-cache, no-store, must-revalidate"

        # Privacy mode forces no-store on all /audio/ responses
        monkeypatch.setenv("PRIVACY_MODE", "1")
        get_settings.cache_clear()
        priv_cached = await client.get("/audio/cache/cached.wav")
        assert priv_cached.status_code == 200
        assert priv_cached.headers["cache-control"] == "no-cache, no-store, must-revalidate"


async def test_media_portrait_traversal_guard_e2e(static_audio_env: dict[str, Path]) -> None:
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        # Encoded traversal in raw_path is rejected with 400 or 404
        resp = await client.get("/api/media/portrait/1/default/%2e%2e?exp=9999999999&sig=abc")
        assert resp.status_code in (400, 404)
