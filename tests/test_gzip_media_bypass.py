"""Regression tests for SelectiveGZipMiddleware (compressible payloads vs audio/media/SSE/206 bypass)."""

from __future__ import annotations

import asyncio
import gzip
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from httpx import ASGITransport, AsyncClient

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db
from galgame2voice.main import SelectiveGZipMiddleware, create_app
from galgame2voice.routers import characters as characters_router
from galgame2voice.routers.chat import set_chat_service
from galgame2voice.security import media_urls
from galgame2voice.security.media_urls import sign_media_url

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Deterministic > 4 KiB binary payloads with valid file signatures.
LARGE_WAV_BYTES = (
    b"RIFF\x24\x20\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80>\x00\x00"
    b"\x00}\x00\x00\x02\x00\x10\x00data\x00\x20\x00\x00"
    + (b"\x00\x7f\x12\x34" * 2048)
)
LARGE_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    b"\x00\x00\x00\x64\x00\x00\x00\x64"
    b"\x08\x06\x00\x00\x00\x70\xe1\xd5\x12"
    + (b"\x00\x01\x02\x03" * 1024)
    + b"\x00\x00\x00\x00IEND\xaeB`\x82"
)
LARGE_WEBP_BYTES = b"RIFF\x00\x10\x00\x00WEBPVP8 " + (b"\xab\xcd\xef\x01" * 1024)


async def _raw_asgi_request(
    app: Any,
    method: str,
    target: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> tuple[int, dict[str, str], bytes, list[dict[str, Any]]]:
    """Send one raw ASGI HTTP request and capture exact wire headers and body bytes."""
    parsed = urlsplit(target)
    raw_headers: list[tuple[bytes, bytes]] = [(b"host", b"127.0.0.1:8080")]
    for key, value in (headers or {}).items():
        raw_headers.append((key.lower().encode("latin-1"), value.encode("latin-1")))
    if body:
        raw_headers.append((b"content-length", str(len(body)).encode("latin-1")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": parsed.path,
        "raw_path": parsed.path.encode("latin-1"),
        "query_string": parsed.query.encode("latin-1"),
        "headers": raw_headers,
        "client": ("127.0.0.1", 54321),
        "server": ("127.0.0.1", 8080),
    }

    sent_body = False
    disconnect_event = asyncio.Event()

    async def receive() -> dict[str, Any]:
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body, "more_body": False}
        await disconnect_event.wait()
        return {"type": "http.disconnect"}

    messages: list[dict[str, Any]] = []
    status_code = 0
    response_headers: dict[str, str] = {}
    wire_chunks: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code
        messages.append(message)
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
            for k, v in message.get("headers", []):
                name = k.decode("latin-1").lower()
                val = v.decode("latin-1")
                if name in response_headers:
                    response_headers[name] = f"{response_headers[name]}, {val}"
                else:
                    response_headers[name] = val
        elif message["type"] == "http.response.body":
            chunk = message.get("body", b"")
            if chunk:
                wire_chunks.append(chunk)

    await app(scope, receive, send)
    return status_code, response_headers, b"".join(wire_chunks), messages


def _find_static_asset(pattern: str) -> Path:
    matches = sorted((PROJECT_ROOT / "galgame2voice" / "static" / "assets").glob(pattern))
    assert matches, f"Expected built static asset matching {pattern}"
    return matches[0]


def test_create_app_registers_selective_gzip_with_balanced_level():
    app = create_app()
    middleware_classes = [m.cls for m in app.user_middleware]
    assert SelectiveGZipMiddleware in middleware_classes
    assert GZipMiddleware not in middleware_classes

    gzip_entry = next(m for m in app.user_middleware if m.cls is SelectiveGZipMiddleware)
    assert gzip_entry.kwargs.get("minimum_size") == 1024
    compresslevel = gzip_entry.kwargs.get("compresslevel")
    assert compresslevel in (5, 6), f"Expected balanced compresslevel 5 or 6, got {compresslevel}"


async def test_large_json_is_gzipped_and_small_json_is_not():
    app = create_app()
    async with get_db() as conn:
        await crud.get_or_create_session(conn, "gzip_json_sess")
        for idx in range(25):
            await conn.execute(
                "INSERT INTO messages (session_id, role, content_chinese, content_japanese) VALUES (?, ?, ?, ?);",
                (
                    "gzip_json_sess",
                    "assistant" if idx % 2 else "user",
                    f"第 {idx} 条用于验证 JSON 压缩的测试消息内容。" * 4,
                    f"{idx}番目のJSON圧縮テスト用のメッセージ本文です。" * 4,
                ),
            )
        await conn.commit()

    # Large JSON (>= 1024B) with Accept-Encoding: gzip -> gzipped on the wire.
    status_code, headers, raw_wire, _ = await _raw_asgi_request(
        app,
        "GET",
        "/api/chat/history?session_id=gzip_json_sess&limit=100",
        headers={"Accept-Encoding": "gzip, deflate"},
    )
    assert status_code == 200
    assert headers.get("content-encoding") == "gzip"
    assert "accept-encoding" in headers.get("vary", "").lower()
    assert raw_wire[:2] == b"\x1f\x8b"
    assert headers.get("content-length") == str(len(raw_wire))
    decompressed = gzip.decompress(raw_wire)
    assert len(decompressed) >= 1024
    assert len(raw_wire) < len(decompressed)
    payload = json.loads(decompressed.decode("utf-8"))
    assert len(payload["messages"]) == 25

    # Same large JSON without gzip acceptance (or gzip;q=0) -> uncompressed, Vary preserved.
    for accept_encoding in ("identity", "gzip;q=0"):
        status_code, headers, raw_wire, _ = await _raw_asgi_request(
            app,
            "GET",
            "/api/chat/history?session_id=gzip_json_sess&limit=100",
            headers={"Accept-Encoding": accept_encoding},
        )
        assert status_code == 200
        assert headers.get("content-encoding") is None
        assert "accept-encoding" in headers.get("vary", "").lower()
        assert headers.get("content-length") == str(len(raw_wire))
        assert raw_wire == decompressed

    # Small JSON (< 1024B) -> NOT gzipped even when Accept-Encoding: gzip is sent.
    status_code, headers, raw_wire, _ = await _raw_asgi_request(
        app,
        "GET",
        "/api/health",
        headers={"Accept-Encoding": "gzip"},
    )
    assert status_code == 200
    assert len(raw_wire) < 1024
    assert headers.get("content-encoding") is None
    assert json.loads(raw_wire.decode("utf-8"))["status"] == "ok"


async def test_static_js_css_and_html_are_gzipped_while_206_range_is_not():
    app = create_app()
    js_path = _find_static_asset("index-*.js")
    css_path = _find_static_asset("index-*.css")
    html_path = PROJECT_ROOT / "galgame2voice" / "static" / "index.html"

    for url, disk_path in (
        ("/", html_path),
        (f"/static/assets/{js_path.name}", js_path),
        (f"/static/assets/{css_path.name}", css_path),
    ):
        disk_bytes = disk_path.read_bytes()
        assert len(disk_bytes) >= 1024

        status_code, headers, raw_wire, _ = await _raw_asgi_request(
            app,
            "GET",
            url,
            headers={"Accept-Encoding": "gzip"},
        )
        assert status_code == 200, url
        assert headers.get("content-encoding") == "gzip", url
        assert "accept-encoding" in headers.get("vary", "").lower(), url
        assert raw_wire[:2] == b"\x1f\x8b", url
        assert len(raw_wire) < len(disk_bytes), url
        assert gzip.decompress(raw_wire) == disk_bytes, url

    # Range request (206 Partial Content) on a compressible JS file must NOT be gzipped.
    js_bytes = js_path.read_bytes()
    status_code, headers, raw_wire, _ = await _raw_asgi_request(
        app,
        "GET",
        f"/static/assets/{js_path.name}",
        headers={"Accept-Encoding": "gzip", "Range": "bytes=0-2047"},
    )
    assert status_code == 206
    assert headers.get("content-encoding") is None
    assert headers.get("content-length") == "2048"
    assert headers.get("content-range") == f"bytes 0-2047/{len(js_bytes)}"
    assert raw_wire == js_bytes[:2048]


async def test_audio_wav_200_206_and_head_bypass_gzip_and_preserve_headers():
    settings = get_settings()
    cached_wav = settings.audio_dir / "cache" / "tts_large_sample.wav"
    ephemeral_wav = settings.audio_dir / "ephemeral_large_sample.wav"
    cached_wav.parent.mkdir(parents=True, exist_ok=True)
    cached_wav.write_bytes(LARGE_WAV_BYTES)
    ephemeral_wav.write_bytes(LARGE_WAV_BYTES)

    app = create_app()
    expected_len = str(len(LARGE_WAV_BYTES))

    # Full 200 GET on /audio/cache/*.wav
    status_code, headers, raw_wire, _ = await _raw_asgi_request(
        app,
        "GET",
        "/audio/cache/tts_large_sample.wav",
        headers={"Accept-Encoding": "gzip, deflate"},
    )
    assert status_code == 200
    assert headers.get("content-encoding") is None
    assert headers.get("content-length") == expected_len
    assert headers.get("accept-ranges") == "bytes"
    assert headers.get("cache-control") == "public, max-age=31536000, immutable"
    assert raw_wire == LARGE_WAV_BYTES

    # Full 200 GET on ephemeral /audio/*.wav
    status_code, headers, raw_wire, _ = await _raw_asgi_request(
        app,
        "GET",
        "/audio/ephemeral_large_sample.wav",
        headers={"Accept-Encoding": "gzip"},
    )
    assert status_code == 200
    assert headers.get("content-encoding") is None
    assert headers.get("content-length") == expected_len
    assert headers.get("accept-ranges") == "bytes"
    assert headers.get("cache-control") == "private, max-age=0"
    assert raw_wire == LARGE_WAV_BYTES

    # Partial 206 Range request on /audio/cache/*.wav
    status_code, headers, raw_wire, _ = await _raw_asgi_request(
        app,
        "GET",
        "/audio/cache/tts_large_sample.wav",
        headers={"Accept-Encoding": "gzip", "Range": "bytes=0-2047"},
    )
    assert status_code == 206
    assert headers.get("content-encoding") is None
    assert headers.get("content-length") == "2048"
    assert headers.get("content-range") == f"bytes 0-2047/{len(LARGE_WAV_BYTES)}"
    assert headers.get("accept-ranges") == "bytes"
    assert raw_wire == LARGE_WAV_BYTES[:2048]

    # HEAD request on /audio/cache/*.wav
    status_code, headers, raw_wire, _ = await _raw_asgi_request(
        app,
        "HEAD",
        "/audio/cache/tts_large_sample.wav",
        headers={"Accept-Encoding": "gzip"},
    )
    assert status_code == 200
    assert headers.get("content-encoding") is None
    assert headers.get("content-length") == expected_len
    assert headers.get("accept-ranges") == "bytes"
    assert raw_wire == b""


async def test_portrait_and_background_media_png_webp_bypass_gzip_and_preserve_content_length(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(media_urls, "_cached_key", None)

    package_dir = tmp_path / "characters" / "GzipTestHeroine"
    casual_dir = package_dir / "portrait" / "casual"
    layers_dir = package_dir / "portrait" / "layers" / "body"
    casual_dir.mkdir(parents=True)
    layers_dir.mkdir(parents=True)
    (casual_dir / "gentle.png").write_bytes(LARGE_PNG_BYTES)
    (casual_dir / "happy.webp").write_bytes(LARGE_WEBP_BYTES)
    (layers_dir / "01.png").write_bytes(LARGE_PNG_BYTES)

    bg_pack_dir = tmp_path / "backgrounds" / "test_work"
    bg_pack_dir.mkdir(parents=True)
    (bg_pack_dir / "room_day.webp").write_bytes(LARGE_WEBP_BYTES)
    (bg_pack_dir / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "work": "test_work",
                "name": "Test Work",
                "backgrounds": [
                    {
                        "id": "room",
                        "name": "Room",
                        "variants": {"day": "room_day.webp"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("BACKGROUNDS_DIR_NAME", str(tmp_path / "backgrounds"))
    get_settings.cache_clear()

    pkg_obj = SimpleNamespace(
        folder=package_dir,
        manifest=SimpleNamespace(id="gzip_heroine", name="GzipTestHeroine"),
    )
    monkeypatch.setattr(
        characters_router,
        "get_character_manager",
        lambda: SimpleNamespace(
            get_character=lambda name: pkg_obj if name in ("GzipTestHeroine", "gzip_heroine") else None,
            discover_characters=lambda: [pkg_obj],
            sync_with_db=lambda conn: 1,
            catalog_warning=None,
        ),
    )

    async with get_db() as conn:
        profile = await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(
                name="GzipTestHeroine",
                gpt_weights_path="heroine.ckpt",
                sovits_weights_path="heroine.pth",
                ref_audio_path="heroine.wav",
                prompt_text="こんにちは",
                prompt_lang="ja",
                text_lang="ja",
            ),
        )

    app = create_app()
    cases = [
        (
            sign_media_url(f"/api/media/portrait/{profile.id}/casual/gentle.png", v="v1"),
            LARGE_PNG_BYTES,
        ),
        (
            sign_media_url(f"/api/media/portrait/{profile.id}/casual/happy.webp", v="v1"),
            LARGE_WEBP_BYTES,
        ),
        (
            sign_media_url(f"/api/media/portrait/{profile.id}/layers/body/01.png", v="v1"),
            LARGE_PNG_BYTES,
        ),
        (
            f"/api/characters/{profile.id}/portrait/file/casual/gentle.png",
            LARGE_PNG_BYTES,
        ),
        (
            f"/api/characters/{profile.id}/portrait/layers/body/01.png",
            LARGE_PNG_BYTES,
        ),
        (
            sign_media_url("/api/media/background/test_work/room/day", v="v1"),
            LARGE_WEBP_BYTES,
        ),
    ]

    for url, expected_bytes in cases:
        status_code, headers, raw_wire, _ = await _raw_asgi_request(
            app,
            "GET",
            url,
            headers={"Accept-Encoding": "gzip"},
        )
        assert status_code == 200, url
        assert headers.get("content-encoding") is None, url
        assert headers.get("content-length") == str(len(expected_bytes)), url
        assert raw_wire == expected_bytes, url


async def test_sse_text_event_stream_remains_uncompressed_and_flushes_headers_immediately():
    # 1. End-to-end check on real POST /api/chat/stream route (>= 2 KiB SSE payload).
    class FakeChatService:
        async def stream_chat(self, **_kwargs: Any):
            for idx in range(25):
                yield {
                    "event": "text",
                    "data": {"delta_chinese": f"流式片段 {idx}: " + ("你好" * 20)},
                }
            yield {"event": "done", "data": {"truncated": False}}

    set_chat_service(FakeChatService())
    try:
        app = create_app()
        req_body = json.dumps({"prompt": "测试 SSE 不压缩", "session_id": "gzip_sse_sess"}).encode("utf-8")
        status_code, headers, raw_wire, _ = await _raw_asgi_request(
            app,
            "POST",
            "/api/chat/stream",
            headers={"Accept-Encoding": "gzip", "Content-Type": "application/json"},
            body=req_body,
        )
    finally:
        set_chat_service(None)

    assert status_code == 200
    assert headers.get("content-type", "").startswith("text/event-stream")
    assert headers.get("content-encoding") is None
    assert len(raw_wire) >= 2048
    assert raw_wire[:2] != b"\x1f\x8b"
    assert b"event: text\n" in raw_wire
    assert b"event: done\n" in raw_wire

    # 2. Direct ASGI streaming test proving http.response.start flushes before body chunks complete.
    first_chunk_gate = asyncio.Event()
    headers_seen = asyncio.Event()

    async def sse_gen():
        await first_chunk_gate.wait()
        yield f"event: text\ndata: {json.dumps({'text': 'x' * 1500})}\n\n"
        yield "event: done\ndata: {}\n\n"

    mini = FastAPI()
    mini.add_middleware(SelectiveGZipMiddleware, minimum_size=1024, compresslevel=5)

    @mini.get("/events")
    async def events():
        return StreamingResponse(sse_gen(), media_type="text/event-stream")

    received_types: list[str] = []
    received_headers: dict[str, str] = {}
    received_chunks: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        received_types.append(message["type"])
        if message["type"] == "http.response.start":
            for k, v in message.get("headers", []):
                received_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
            headers_seen.set()
        elif message["type"] == "http.response.body":
            received_chunks.append(message.get("body", b""))

    sent_req = False
    sse_disconnect = asyncio.Event()

    async def receive() -> dict[str, Any]:
        nonlocal sent_req
        if not sent_req:
            sent_req = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await sse_disconnect.wait()
        return {"type": "http.disconnect"}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/events",
        "raw_path": b"/events",
        "query_string": b"",
        "headers": [(b"accept-encoding", b"gzip")],
    }

    task = asyncio.create_task(mini(scope, receive, send))
    await asyncio.wait_for(headers_seen.wait(), timeout=2.0)
    assert received_types == ["http.response.start"]
    assert received_headers.get("content-encoding") is None
    first_chunk_gate.set()
    await asyncio.wait_for(task, timeout=2.0)
    full_sse = b"".join(received_chunks)
    assert b"event: text\n" in full_sse
    assert b"event: done\n" in full_sse


@pytest.mark.parametrize(
    ("content_type", "should_compress"),
    [
        ("application/json", True),
        ("application/json; charset=utf-8", True),
        ("text/html; charset=utf-8", True),
        ("text/javascript", True),
        ("application/javascript", True),
        ("text/css", True),
        ("text/plain; charset=utf-8", True),
        ("image/svg+xml", True),
        ("image/svg+xml; charset=utf-8", True),
        ("text/event-stream", False),
        ("text/event-stream; charset=utf-8", False),
        ("audio/wav", False),
        ("audio/mpeg", False),
        ("video/mp4", False),
        ("image/png", False),
        ("image/webp", False),
        ("image/jpeg", False),
        ("image/gif", False),
        ("image/bmp", False),
        ("image/x-icon", False),
        ("application/octet-stream", False),
        ("application/zip", False),
        ("application/gzip", False),
        ("application/x-gzip", False),
        ("font/woff2", False),
    ],
)
async def test_content_type_compression_matrix(content_type: str, should_compress: bool):
    payload = b"<svg>" + (b"A" * 2048) + b"</svg>"
    mini = FastAPI()
    mini.add_middleware(SelectiveGZipMiddleware, minimum_size=1024, compresslevel=5)

    @mini.get("/probe")
    async def probe():
        return Response(content=payload, media_type=content_type)

    status_code, headers, raw_wire, _ = await _raw_asgi_request(
        mini,
        "GET",
        "/probe",
        headers={"Accept-Encoding": "gzip"},
    )
    assert status_code == 200
    if should_compress:
        assert headers.get("content-encoding") == "gzip", content_type
        assert "accept-encoding" in headers.get("vary", "").lower(), content_type
        assert raw_wire[:2] == b"\x1f\x8b", content_type
        assert gzip.decompress(raw_wire) == payload
    else:
        assert headers.get("content-encoding") is None, content_type
        assert headers.get("content-length") == str(len(payload)), content_type
        assert raw_wire == payload


async def test_large_payload_thread_offload_and_streaming_without_gzip():
    mini = FastAPI()
    mini.add_middleware(SelectiveGZipMiddleware, minimum_size=1024, compresslevel=5)

    large_obj = {"items": [f"entry-{i}-" + ("hello" * 8) for i in range(4000)]}
    expected_json = json.dumps(large_obj).encode("utf-8")
    assert len(expected_json) > SelectiveGZipMiddleware._THREAD_OFFLOAD_MIN_BYTES

    @mini.get("/large-json")
    async def large_json():
        return JSONResponse(large_obj)

    @mini.get("/stream-text")
    async def stream_text():
        async def chunks():
            yield b"chunk-1:" + (b"x" * 1024)
            yield b"chunk-2:" + (b"y" * 1024)

        return StreamingResponse(chunks(), media_type="text/plain")

    # >= 128 KiB single-chunk JSON offloaded to worker thread still compresses cleanly.
    status_code, headers, raw_wire, _ = await _raw_asgi_request(
        mini,
        "GET",
        "/large-json",
        headers={"Accept-Encoding": "gzip"},
    )
    assert status_code == 200
    assert headers.get("content-encoding") == "gzip"
    assert headers.get("content-length") == str(len(raw_wire))
    assert json.loads(gzip.decompress(raw_wire).decode("utf-8")) == large_obj

    # Multi-chunk streaming text WITH gzip -> compressed cleanly across all chunks.
    status_code, headers, raw_wire, _ = await _raw_asgi_request(
        mini,
        "GET",
        "/stream-text",
        headers={"Accept-Encoding": "gzip"},
    )
    assert status_code == 200
    assert headers.get("content-encoding") == "gzip"
    assert "content-length" not in headers
    assert gzip.decompress(raw_wire) == (b"chunk-1:" + (b"x" * 1024) + b"chunk-2:" + (b"y" * 1024))

    # Multi-chunk streaming text WITHOUT gzip -> all chunks stay raw, Vary added.
    async with AsyncClient(transport=ASGITransport(app=mini), base_url="http://127.0.0.1:8080") as client:
        resp = await client.get("/stream-text", headers={"Accept-Encoding": "identity"})
    assert resp.status_code == 200
    assert resp.headers.get("content-encoding") is None
    assert "accept-encoding" in resp.headers.get("vary", "").lower()
    assert resp.content == (b"chunk-1:" + (b"x" * 1024) + b"chunk-2:" + (b"y" * 1024))


def test_bypass_path_normalization_edge_cases():
    assert SelectiveGZipMiddleware.should_bypass_path("/audio/cache/a.wav") is True
    assert SelectiveGZipMiddleware.should_bypass_path("//audio/cache/a.wav") is True
    assert SelectiveGZipMiddleware.should_bypass_path("/api/media/portrait/1/casual/a.png") is True
    assert SelectiveGZipMiddleware.should_bypass_path("/api/characters/1/portrait/file/casual/a.png") is True
    assert SelectiveGZipMiddleware.should_bypass_path("/api/characters/1/portrait/layers/body/01.png") is True
    # Portrait JSON manifest itself must remain compressible.
    assert SelectiveGZipMiddleware.should_bypass_path("/api/characters/1/portrait") is False
    assert SelectiveGZipMiddleware.should_bypass_path("/audio/../api/health") is False
    assert SelectiveGZipMiddleware.should_bypass_path("/static/assets/index.js") is False
