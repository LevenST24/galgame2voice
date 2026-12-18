"""
HTTP middleware and static file handlers for galgame2voice.
"""

import logging
import posixpath
import zlib
from typing import Any
from urllib.parse import urlsplit

import anyio.to_thread
from fastapi import Request
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import Receive, Scope, Send

from galgame2voice.config import get_settings
from galgame2voice.security.auth import LOCAL_ONLY_HOSTS, require_auth

__all__ = [
    "HostValidationMiddleware",
    "CrossSiteGuardMiddleware",
    "AudioStaticFiles",
    "SelectiveGZipMiddleware",
    "StaticCacheControlMiddleware",
]

logger = logging.getLogger(__name__)


class HostValidationMiddleware:
    """
    Rejects /api/ and /audio/ requests whose Host header is not a loopback host.

    A malicious web page can DNS-rebind its own domain to 127.0.0.1 and call this
    API with the victim's browser; the browser still sends the attacker's domain
    as the Host header, so an exact allowlist breaks the attack. Only enabled for
    the local zero-config mode (see create_app) because TLS-terminating reverse
    proxies rewrite or forward their own Host value.
    """

    ALLOWED_LOOPBACK_HOSTS = LOCAL_ONLY_HOSTS

    def __init__(self, app: Any) -> None:
        self.app = app

    @staticmethod
    def extract_hostname(raw_host: str) -> str:
        """Strips the optional port from a Host header value, keeping IPv6 brackets semantics."""
        host = (raw_host or "").strip()
        if not host:
            return ""
        if host.startswith("["):
            # IPv6 literal, e.g. "[::1]:8080" -> "::1"
            return host[1:].split("]", 1)[0].lower()
        if host.count(":") == 1:
            # "host:port" -> "host"; a bare IPv6 without brackets has 2+ colons
            # and is deliberately NOT accepted (it cannot be parsed unambiguously).
            return host.split(":", 1)[0].lower()
        return host.lower()

    def _allowed_hostnames(self) -> set:
        allowed = set(self.ALLOWED_LOOPBACK_HOSTS)
        configured = str(get_settings().host).strip().lower()
        if configured:
            allowed.add(configured)
        return allowed

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and str(scope.get("path", "")).startswith(("/api/", "/audio/")):
            headers = {k.lower(): v for k, v in scope.get("headers") or []}
            raw_host = headers.get(b"host", b"").decode("latin-1")
            if self.extract_hostname(raw_host) not in self._allowed_hostnames():
                logger.warning("Rejected %s request with unexpected Host header: %r", scope.get("path"), raw_host)
                await send({
                    "type": "http.response.start",
                    "status": 403,
                    "headers": [(b"content-type", b"application/json")],
                })
                await send({
                    "type": "http.response.body",
                    "body": b'{"detail": "Forbidden: unexpected Host header"}',
                })
                return
        await self.app(scope, receive, send)


class CrossSiteGuardMiddleware:
    """Rejects cross-site mutating /api/ requests sent by web pages."""

    _MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
    _DENIED_BODY = '{"detail": "已拒绝来自其他网页的请求。"}'.encode("utf-8")

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and str(scope.get("path", "")).startswith("/api/") and (
            str(scope.get("method", "")).upper() in self._MUTATING_METHODS
        ):
            headers = {k.lower(): v for k, v in scope.get("headers") or []}
            if b"sec-fetch-site" in headers:
                allowed = headers[b"sec-fetch-site"].decode("latin-1").strip().lower() in ("same-origin", "none")
            elif b"origin" in headers:
                origin = headers[b"origin"].decode("latin-1").strip()
                parsed = urlsplit(origin)
                origin_host = parsed.netloc.lower() if parsed.scheme in ("http", "https") else ""
                host = headers.get(b"host", b"").decode("latin-1").strip().lower()
                allowed = (bool(origin_host) and origin_host == host) or (
                    origin.rstrip("/") in get_settings().cors_origins
                )
            else:
                allowed = True
            if not allowed:
                logger.warning("Rejected cross-site %s %s", scope.get("method"), scope.get("path"))
                await send(
                    {"type": "http.response.start", "status": 403, "headers": [(b"content-type", b"application/json")]}
                )
                await send({"type": "http.response.body", "body": self._DENIED_BODY})
                return
        await self.app(scope, receive, send)


class AudioStaticFiles(StaticFiles):
    """
    Enhanced StaticFiles handler for audio files.
    Cache-Control is written only by StaticCacheControlMiddleware.
    This class only adds Accept-Ranges: bytes on successful responses.
    """

    async def get_response(self, path: str, scope: Scope) -> Response:
        await require_auth(Request(scope))
        response = await super().get_response(path, scope)
        if response.status_code in (200, 206):
            if "accept-ranges" not in response.headers:
                response.headers["Accept-Ranges"] = "bytes"
        return response


class SelectiveGZipMiddleware:
    """
    Selective ASGI GZip middleware.

    Compresses compressible responses (JSON, HTML, JS, CSS, text, SVG) at or above
    ``minimum_size`` with a balanced compression level, while bypassing:
    - Audio, media, and portrait asset paths
    - Partial content / range responses (HTTP 206) and bodyless statuses
    - Streaming and already-compressed or binary Content-Types (SSE, audio/*,
      video/*, non-SVG image/*, application/octet-stream, zip/gzip archives, fonts)
    """

    _BYPASS_PATH_PREFIXES = ("/audio/", "/api/media/")
    _BYPASS_PATH_SEGMENTS = ("/portrait/file/", "/portrait/layers/")
    _EXCLUDED_CONTENT_TYPES = frozenset({
        "text/event-stream",
        "application/octet-stream",
        "application/zip",
        "application/x-zip-compressed",
        "application/gzip",
        "application/x-gzip",
        "application/ogg",
        "font/woff",
        "font/woff2",
    })
    _EXCLUDED_CONTENT_TYPE_PREFIXES = ("audio/", "video/", "image/")
    _COMPRESSIBLE_IMAGE_TYPES = frozenset({"image/svg+xml"})
    _BYPASS_STATUS_CODES = frozenset({204, 206, 304})
    _THREAD_OFFLOAD_MIN_BYTES = 128 * 1024

    def __init__(
        self,
        app: Any,
        minimum_size: int = 1024,
        compresslevel: int = 5,
    ) -> None:
        self.app = app
        self.minimum_size = minimum_size
        self.compresslevel = compresslevel

    @classmethod
    def should_bypass_path(cls, raw_path: str) -> bool:
        if not raw_path:
            return False
        norm = posixpath.normpath(raw_path.replace("\\", "/"))
        if norm.startswith("//"):
            norm = "/" + norm.lstrip("/")
        if raw_path.endswith("/") and norm != "/":
            norm += "/"
        return (
            norm.startswith(cls._BYPASS_PATH_PREFIXES)
            or any(segment in norm for segment in cls._BYPASS_PATH_SEGMENTS)
        )

    @classmethod
    def is_non_compressible_content_type(cls, content_type: str) -> bool:
        media_type = content_type.partition(";")[0].strip().lower()
        if not media_type:
            return False
        if media_type in cls._COMPRESSIBLE_IMAGE_TYPES:
            return False
        if media_type in cls._EXCLUDED_CONTENT_TYPES:
            return True
        return media_type.startswith(cls._EXCLUDED_CONTENT_TYPE_PREFIXES)

    @staticmethod
    def _accepts_gzip(accept_encoding: str) -> bool:
        for raw_item in accept_encoding.split(","):
            parts = [part.strip().lower() for part in raw_item.split(";")]
            if not parts or parts[0] not in ("gzip", "x-gzip"):
                continue
            q_value = 1.0
            for param in parts[1:]:
                if param.startswith("q="):
                    try:
                        q_value = float(param[2:].strip())
                    except ValueError:
                        q_value = 0.0
            if q_value > 0.0:
                return True
        return False

    @staticmethod
    def _parse_content_length(raw_value: str | None) -> int | None:
        if raw_value is None:
            return None
        try:
            length = int(raw_value.strip())
        except ValueError:
            return None
        return length if length >= 0 else None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or str(scope.get("method", "")).upper() == "HEAD"
            or self.should_bypass_path(str(scope.get("path", "")))
        ):
            await self.app(scope, receive, send)
            return

        request_headers = Headers(scope=scope)
        accepts_gzip = self._accepts_gzip(",".join(request_headers.getlist("accept-encoding")))

        initial_message: dict[str, Any] | None = None
        started = False
        bypass = False
        compressing = False
        compressor: Any = None

        def _compress_sync(chunk: bytes, finish: bool) -> bytes:
            nonlocal compressor
            if compressor is None:
                compressor = zlib.compressobj(
                    self.compresslevel,
                    zlib.DEFLATED,
                    16 + zlib.MAX_WBITS,
                )
            if finish:
                return compressor.compress(chunk) + compressor.flush()
            return compressor.compress(chunk) + compressor.flush(zlib.Z_SYNC_FLUSH)

        async def _compress_chunk(chunk: bytes, *, more_body: bool) -> bytes:
            finish = not more_body
            if len(chunk) >= self._THREAD_OFFLOAD_MIN_BYTES:
                return await anyio.to_thread.run_sync(_compress_sync, chunk, finish)
            return _compress_sync(chunk, finish)

        async def send_with_compression(message: Any) -> None:
            nonlocal initial_message, started, bypass, compressing

            message_type = message["type"]
            if message_type == "http.response.start":
                status_code = int(message.get("status", 200))
                if status_code < 200:
                    await send(message)
                    return

                resp_headers = Headers(raw=message.get("headers", []))
                declared_length = self._parse_content_length(resp_headers.get("content-length"))
                bypass = (
                    status_code in self._BYPASS_STATUS_CODES
                    or "content-encoding" in resp_headers
                    or self.is_non_compressible_content_type(resp_headers.get("content-type", ""))
                    or (declared_length is not None and declared_length < self.minimum_size)
                )
                if bypass:
                    started = True
                    await send(message)
                else:
                    initial_message = {
                        **message,
                        "headers": list(message.get("headers", [])),
                    }
                return

            if message_type == "http.response.body":
                if bypass:
                    await send(message)
                    return

                if not started:
                    assert initial_message is not None
                    started = True
                    body = message.get("body", b"")
                    more_body = bool(message.get("more_body", False))

                    if not more_body and len(body) < self.minimum_size:
                        bypass = True
                        await send(initial_message)
                        await send(message)
                        return

                    mutable_headers = MutableHeaders(scope=initial_message)
                    mutable_headers.add_vary_header("Accept-Encoding")

                    if not accepts_gzip:
                        bypass = True
                        await send(initial_message)
                        await send(message)
                        return

                    compressing = True
                    compressed = await _compress_chunk(body, more_body=more_body)
                    mutable_headers["Content-Encoding"] = "gzip"
                    if more_body:
                        del mutable_headers["Content-Length"]
                    else:
                        mutable_headers["Content-Length"] = str(len(compressed))
                    await send(initial_message)
                    await send({**message, "body": compressed})
                    return

                if compressing:
                    body = message.get("body", b"")
                    more_body = bool(message.get("more_body", False))
                    compressed = await _compress_chunk(body, more_body=more_body)
                    await send({**message, "body": compressed})
                    return

                await send(message)
                return

            # Pass through pathsend or any other extension message untouched.
            if not started and initial_message is not None:
                started = True
                bypass = True
                await send(initial_message)
            await send(message)

        await self.app(scope, receive, send_with_compression)


class StaticCacheControlMiddleware:
    """
    Cache headers middleware: static assets are safe to cache (immutable fingerprinted
    assets cached for 1 year, other static for 1 hour), while user-generated audio is private.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        raw_path = scope.get("path", "") if scope["type"] == "http" else ""
        if raw_path:
            norm_path = posixpath.normpath(raw_path.replace("\\", "/"))
            if raw_path.endswith("/") and norm_path != "/":
                norm_path += "/"
        else:
            norm_path = ""
        if norm_path in ("/", "/index.html", "/static/index.html"):
            # 入口页面必须每次回源校验，避免发版后浏览器用旧 index 加载旧 JS
            cache_value = "no-cache"
        elif norm_path.startswith("/static/assets/") or norm_path == "/static/assets":
            # 指纹化静态资源永久强缓存（1年），极大提升二次加载速度
            cache_value = "public, max-age=31536000, immutable"
        elif norm_path.startswith("/static/"):
            cache_value = "public, max-age=3600"
        elif norm_path.startswith("/audio/"):
            if get_settings().privacy_mode:
                cache_value = "no-cache, no-store, must-revalidate"
            elif norm_path.startswith("/audio/cache/") or norm_path == "/audio/cache":
                cache_value = "public, max-age=31536000, immutable"
            else:
                cache_value = "private, max-age=0"
        else:
            cache_value = None

        if cache_value and scope.get("method") in ("GET", "HEAD"):
            async def send_with_cache(message: Any) -> None:
                if message["type"] == "http.response.start":
                    status_code = message.get("status", 200)
                    if status_code < 400:
                        MutableHeaders(scope=message)["Cache-Control"] = cache_value
                    else:
                        # Never cache 4xx/5xx error responses immutably
                        MutableHeaders(scope=message)["Cache-Control"] = "no-cache, no-store, must-revalidate"
                await send(message)
            await self.app(scope, receive, send_with_cache)
            return
        await self.app(scope, receive, send)
