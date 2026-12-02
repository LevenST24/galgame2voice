"""ASGI StaticCacheControlMiddleware Cache-Control header tests for /audio/ and /static/assets/."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from galgame2voice.config import get_settings
from galgame2voice.main import AudioStaticFiles, create_app

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE = b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80>\x00\x00"
IMMUTABLE = "public, max-age=31536000, immutable"
PRIVATE = "private, max-age=0"
NO_STORE = "no-cache, no-store, must-revalidate"
VALID = "cache/tts_sample_valid.wav"


def _audio_client(*relative_paths: str) -> TestClient:
    settings = get_settings()
    for relative in relative_paths:
        path = settings.audio_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(SAMPLE)
    return TestClient(create_app(), base_url="http://127.0.0.1:8080")


@pytest.mark.parametrize(
    ("files", "method", "url", "headers", "status", "cache_control"),
    [
        (("cache/tts_immutable_sample.wav",), "GET", "/audio/cache/tts_immutable_sample.wav", {}, 200, IMMUTABLE),
        (("user_mic_ephemeral.wav",), "GET", "/audio/user_mic_ephemeral.wav", {}, 200, PRIVATE),
        ((), "GET", "/audio/cache/missing_audio_segment_404.wav", {}, 404, NO_STORE),
        # HEAD is a separate branch from GET.
        ((VALID,), "HEAD", "/audio/cache/tts_sample_valid.wav", {}, 200, IMMUTABLE),
        ((VALID,), "GET", "/audio/cache/tts_sample_valid.wav", {"Range": "bytes=0-3"}, 206, IMMUTABLE),
        # 416 is not a 404, but must still be no-store.
        ((VALID,), "GET", "/audio/cache/tts_sample_valid.wav", {"Range": "bytes=9999-9999"}, 416, NO_STORE),
        # cache_not_really shares a prefix with cache but is not the cache directory.
        (("cache_not_really/misleading_cache.wav",), "GET", "/audio/cache_not_really/misleading_cache.wav", {}, 200, PRIVATE),
        (("cache/tts_sample_upper.WAV",), "GET", "/audio/cache/tts_sample_upper.WAV", {}, 200, IMMUTABLE),
        ((VALID,), "GET", "/audio/%63ache/tts_sample_valid.wav", {}, 200, IMMUTABLE),
        ((VALID,), "GET", "/audio/cache/../missing_traversal.wav", {}, 404, NO_STORE),
    ],
)
def test_audio_cache_control(files, method, url, headers, status, cache_control):
    resp = _audio_client(*files).request(method, url, headers=headers)
    assert resp.status_code == status
    assert resp.headers.get("Cache-Control") == cache_control
    if method == "GET" and status == 200:
        assert resp.content.startswith(b"RIFF")
    if status == 206:
        assert "bytes 0-3/" in resp.headers.get("Content-Range", "")


def test_audio_cache_traversal_attempts_protected():
    resp = _audio_client().get("/audio/cache/../../secret.txt")
    assert resp.status_code in (403, 404)
    assert resp.headers.get("Cache-Control") != IMMUTABLE


def test_audio_cache_post_is_not_immutable():
    resp = _audio_client(VALID).post("/audio/cache/tts_sample_valid.wav")
    assert resp.status_code == 405
    assert "immutable" not in resp.headers.get("Cache-Control", "")


def test_percent_encoded_cache_traversal_is_not_immutable():
    resp = _audio_client(VALID, "user_private_recording.wav").get("/audio/cache/%2e%2e/user_private_recording.wav")
    assert resp.headers.get("Cache-Control") != IMMUTABLE
    if resp.status_code == 200:
        assert resp.headers.get("Cache-Control") == PRIVATE


def test_static_assets_encoded_traversal_is_not_immutable():
    resp = TestClient(create_app()).get("/static/assets/%2e%2e/index.html")
    assert resp.headers.get("Cache-Control") != IMMUTABLE


def _asset_name():
    static_assets = list((PROJECT_ROOT / "galgame2voice" / "static" / "assets").glob("index-*.js"))
    return static_assets[0].name if static_assets else "index-C1humFBM.js"


async def test_static_assets_cache_headers():
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as client:
        resp = await client.get(f"/static/assets/{_asset_name()}")
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == IMMUTABLE
        resp_index = await client.get("/")
        assert resp_index.status_code == 200
        assert resp_index.headers.get("cache-control") == "no-cache"
        resp_settings = await client.get("/settings.html")
        assert resp_settings.status_code == 307
        assert resp_settings.headers["location"] == "/?settings=1"
        missing = await client.get("/static/assets/non_existent_asset_xyz.js")
        assert missing.status_code == 404
        assert "immutable" not in missing.headers.get("cache-control", "")
        assert "no-cache" in missing.headers.get("cache-control", "")
        posted = await client.post(f"/static/assets/{_asset_name()}")
        assert "immutable" not in posted.headers.get("cache-control", "")


async def test_audio_static_files_only_add_accept_ranges(tmp_path: Path):
    """Cache-Control belongs to the middleware, not AudioStaticFiles."""
    audio_dir = tmp_path / "audio"
    (audio_dir / "cache").mkdir(parents=True)
    (audio_dir / "cache" / "abc12345.wav").write_bytes(b"RIFFcache")
    (audio_dir / "voice_001.wav").write_bytes(b"RIFFephemeral")
    static_handler = AudioStaticFiles(directory=str(audio_dir))
    for relative in ("cache/abc12345.wav", "voice_001.wav"):
        scope = {"type": "http", "method": "GET", "path": f"/{relative}", "headers": []}
        resp = await static_handler.get_response(relative, scope)
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") is None
        assert resp.headers.get("accept-ranges") == "bytes"
