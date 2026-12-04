"""
FastAPI Main Application Entry Point for galgame2voice.
Manages application lifespan, CORS, static routing, and router registration.
"""

import asyncio
import logging
import mimetypes
import sqlite3
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.types import Receive, Scope, Send

from galgame2voice.config import get_settings, require_settings
from galgame2voice.database import crud
from galgame2voice.database.session import get_db, init_db
from galgame2voice.routers import chat, config, health, voice, characters, metrics, system, backgrounds
from galgame2voice.security.auth import LOCAL_ONLY_HOSTS, is_local_only_host, require_auth
from galgame2voice.security.rate_limit import RateLimitMiddleware
from galgame2voice.services.engine_supervisor import DefaultEngineSupervisor, EngineSupervisor
from galgame2voice.services.gpt_sovits_client import get_gpt_sovits_client, close_gpt_sovits_client, watch_player_engine
from galgame2voice.services.telemetry_jobs import TelemetryJobs
from galgame2voice.services.audio_cleaner import _audio_cleanup_loop
from galgame2voice.services.character_package_import import sweep_import_leftovers
from galgame2voice.utils.http_client import close_shared_async_clients
from galgame2voice.utils.logger import DISK_FULL_MESSAGE, describe_database_write_error, setup_logger

__all__ = [
    "app",
    "create_app",
    "lifespan",
    "run",
    "AudioStaticFiles",
    "_audio_cleanup_loop",
]

# Windows 注册表常把 .js 映射为 text/plain，ES module 会被浏览器 Strict MIME 拒载
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/javascript", ".mjs")

# Starlette 新旧版本状态码名称兼容：旧版只有 HTTP_422_UNPROCESSABLE_ENTITY，
# 代码中多处使用新名 CONTENT；缺失时补齐为同一数值，否则校验路径会 500。
if not hasattr(status, "HTTP_422_UNPROCESSABLE_CONTENT"):
    status.HTTP_422_UNPROCESSABLE_CONTENT = 422


logger = logging.getLogger("galgame2voice.main")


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


def _init_logging_and_safety(settings) -> None:
    """Initializes logging with secret masking and runs fail-fast network exposure checks."""
    setup_logger(
        log_level=settings.log_level,
        logs_dir=settings.logs_dir if settings.log_to_file else None,
        log_to_file=settings.log_to_file,
    )
    logger.info("Initializing %s v%s...", settings.app_name, settings.app_version)

    is_loopback = is_local_only_host(settings.host)
    from galgame2voice.security.auth import is_auth_disabled

    if not is_loopback and is_auth_disabled():
        err_msg = (
            f"无法监听 {settings.host}：未开启访问令牌时只允许本机（127.0.0.1）访问。"
            "如需让局域网或其他设备访问，请在程序目录的 .env 中加入 GALGAME2VOICE_AUTH_DISABLED=0"
            "（Docker 部署写在 docker-compose.yml 中）后重新启动；令牌保存在 data/.console_token。"
            "只在本机使用时，请把监听地址改回 127.0.0.1。\n"
            f"FATAL: Application is configured to listen on '{settings.host}' with auth_disabled=True."
        )
        logger.critical(err_msg)
        raise RuntimeError(err_msg)


def _init_directories(settings) -> None:
    """Ensures required application runtime directories exist."""
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.audio_dir.mkdir(parents=True, exist_ok=True)
    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    try:
        settings.characters_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        # Character packages are optional. A read-only install (such as the non-root
        # container without a characters volume) must still start and serve chat.
        logger.warning("Characters directory unavailable, character packages disabled: %s", exc)
    logger.info(
        "Verified directories: data=%s, audio=%s, logs=%s, characters=%s",
        settings.data_dir,
        settings.audio_dir,
        settings.logs_dir,
        settings.characters_dir,
    )


async def _read_db_console_token(settings) -> str:
    async with get_db(settings.db_path) as conn:
        raw = await crud.get_settings_raw(conn)
    return str(raw.console_token or "").strip()


async def _announce_console_token(settings) -> None:
    """Say where the access token is on every startup, never the token itself.

    The token was only logged (in English) the first time it was generated, so a
    later visit that asked for it left the user to search the README.
    """
    from galgame2voice.security import auth

    if auth.is_auth_disabled():
        return
    if auth.get_env_console_token():
        logger.info(
            "已开启访问令牌：网页要求输入令牌时，填写 %s（环境变量或 .env）里设置的值。",
            auth.ENV_TOKEN_VAR,
        )
        return
    token_file = settings.data_dir / ".console_token"
    missing = not token_file.is_file()
    if not missing:
        try:
            missing = not token_file.read_text(encoding="utf-8").strip()
        except Exception:
            missing = False
    if missing:
        # Someone deleted the file or a truncated write left it empty; restore it from the DB.
        try:
            token = await _read_db_console_token(settings)
            if token:
                token_file.parent.mkdir(parents=True, exist_ok=True)
                token_file.write_text(token, encoding="utf-8")
                try:
                    token_file.chmod(0o600)
                except OSError:
                    pass
                missing = False
        except Exception as exc:
            logger.warning("Could not restore the console token file: %s", exc)
    if not missing:
        logger.info(
            "已开启访问令牌：网页要求输入令牌时，用记事本打开 %s，复制里面的内容粘贴进去。",
            token_file,
        )
    else:
        logger.warning(
            "已开启访问令牌，但没能写出令牌文件 %s。可以在 .env 里设置 %s=自己定的令牌，重启后用它登录。",
            token_file,
            auth.ENV_TOKEN_VAR,
        )


async def _init_database_and_characters(settings) -> None:
    """Initializes SQLite schema, auto-heals voice profiles, and syncs character packages."""
    await init_db(settings.db_path)
    logger.info("Database initialized successfully at %s", settings.db_path)

    try:
        async with get_db(settings.db_path) as conn:
            healed = await crud.auto_heal_voice_profiles(conn)
            if healed > 0:
                logger.info("Auto-healed %d voice profile(s) with missing/invalid reference audio paths", healed)
    except Exception as exc:
        logger.debug("Startup auto-heal check skipped: %s", exc)

    try:
        from galgame2voice.services.character_manager import get_character_manager
        char_mgr = get_character_manager()
        discovered = char_mgr.discover_characters()
        logger.info("Discovered %d character package(s)", len(discovered))
        async with get_db(settings.db_path) as conn:
            synced = await char_mgr.sync_with_db(conn)
            if synced > 0:
                logger.info("Synced %d character package(s) with voice profiles", synced)
    except Exception as exc:
        logger.debug("Startup character packages sync skipped: %s", exc)


async def _init_gpt_sovits_client(settings) -> None:
    """Initialize the endpoint and queue warm-up without inventing loaded state."""
    try:
        from galgame2voice.services.voice_manager import get_voice_manager
        from galgame2voice.services.sovits_endpoint import (
            resolve_effective_sovits_endpoint,
        )

        # Unified endpoint resolution: explicit process env > SQLite >
        # .env/Settings > built-in default (single source of truth).
        endpoint = await resolve_effective_sovits_endpoint()
        logger.info(
            "GPT-SoVITS endpoint resolved: %s (source: %s)",
            endpoint.base_url,
            endpoint.source,
        )

        client = get_gpt_sovits_client()
        if client.base_url.rstrip("/") != endpoint.base_url:
            await client.set_base_url(endpoint.base_url)

        # Trigger non-blocking background warm-up of default voice profile
        try:
            vm = get_voice_manager()
            vm._spawn_background(vm.warmup_current_profile())
        except Exception as warmup_err:
            logger.debug("Could not trigger startup voice profile warm-up: %s", warmup_err)

        logger.info("GPT-SoVITS client initialized (endpoint: %s)", client.base_url)
    except Exception as exc:
        logger.error(
            "Failed to initialize GPT-SoVITS client: %s (如引擎在别处运行，请配置 "
            "GPT_SOVITS_BASE_URL 环境变量，例如 http://127.0.0.1:9880)",
            exc,
            exc_info=True,
        )


async def _drain_active_services() -> None:
    """Drains background tasks from ChatService, SessionManager, and caches before WAL checkpoint."""
    try:
        from galgame2voice.routers import chat as chat_router_mod
        active_svcs = {
            getattr(chat_router_mod, "_chat_service", None),
            getattr(chat_router_mod, "_explicit_chat_service", None),
        }
        for chat_svc in active_svcs:
            if chat_svc is not None:
                if hasattr(chat_svc, "aclose"):
                    await chat_svc.aclose()
                if (
                    hasattr(chat_svc, "tts_service")
                    and hasattr(chat_svc.tts_service, "cache_manager")
                    and hasattr(chat_svc.tts_service.cache_manager, "aclose")
                ):
                    await chat_svc.tts_service.cache_manager.aclose()
                if (
                    hasattr(chat_svc, "session_manager")
                    and hasattr(chat_svc.session_manager, "aclose")
                ):
                    await chat_svc.session_manager.aclose()
        import galgame2voice.services.tts_cache_manager as tts_cache_mod
        await tts_cache_mod.close_tts_cache_managers()
        import galgame2voice.services.voice_manager as vm_mod
        vm_inst = getattr(vm_mod, "_global_voice_manager", None)
        if vm_inst is not None and hasattr(vm_inst, "aclose"):
            await vm_inst.aclose()

        # Gracefully shut down default thread pool executor before WAL checkpoint
        loop = asyncio.get_running_loop()
        if hasattr(loop, "shutdown_default_executor"):
            await loop.shutdown_default_executor()
            if hasattr(loop, "_executor_shutdown_called"):
                loop._executor_shutdown_called = False
            if hasattr(loop, "_default_executor"):
                loop._default_executor = None
    except Exception as exc:
        logger.debug("Error draining background tasks on shutdown: %s", exc)


async def _shutdown_services(settings, cleanup_task: asyncio.Task) -> None:
    """Gracefully drains background tasks, closes connections, and checkpoints SQLite WAL."""
    cleanup_task.cancel()
    try:
        await cleanup_task
    except asyncio.CancelledError:
        pass

    # Cancel synthesis before closing its HTTP pool or draining cache writers.
    try:
        from galgame2voice.services import tts_scheduler as scheduler_mod
        scheduler = scheduler_mod._GLOBAL_TTS_SCHEDULER
        if scheduler is not None:
            await scheduler.aclose()
    except Exception as exc:
        logger.debug("Error closing TTS scheduler: %s", exc)

    # Release the shared GPT-SoVITS connection pool.
    try:
        await close_gpt_sovits_client()
    except Exception as exc:
        logger.debug("Error closing GPT-SoVITS client: %s", exc)

    # Drain background tasks from ChatService, SessionManager, and caches before WAL checkpoint
    await _drain_active_services()

    # Release shared outbound LLM HTTP clients after active streams have drained.
    try:
        await close_shared_async_clients()
    except Exception as exc:
        logger.debug("Error closing shared HTTP clients: %s", exc)

    # Safe SQLite WAL truncation checkpoint
    try:
        async with get_db(settings.db_path) as conn:
            await conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    except Exception as exc:
        logger.debug("WAL checkpoint on shutdown: %s", exc)

    logger.info("Shutting down %s...", settings.app_name)
    logger.info("Graceful shutdown complete.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Application lifespan context manager.
    Handles startup directory creation, DB initialization, and graceful shutdown.
    """
    settings = get_settings()

    # --- STARTUP PHASE ---
    app.state.start_time = time.time()
    app.state.start_time_iso = datetime.now(timezone.utc).isoformat()
    app.state.telemetry_jobs = TelemetryJobs()

    _init_logging_and_safety(settings)
    _init_directories(settings)
    # No import can be running yet, so whatever a crash left behind can go.
    await asyncio.to_thread(sweep_import_leftovers, settings.data_dir, older_than=None)
    await _init_database_and_characters(settings)
    await _announce_console_token(settings)
    await _init_gpt_sovits_client(settings)

    cleanup_task = asyncio.create_task(
        _audio_cleanup_loop(
            audio_dir=settings.audio_dir,
            interval_seconds=settings.audio_cleanup_interval_seconds,
        )
    )
    engine_watch_task = asyncio.create_task(watch_player_engine())

    logger.info(
        "Service startup complete. Listening on http://%s:%d",
        settings.host,
        settings.port,
    )

    try:
        yield  # Application serving requests
    finally:
        engine_watch_task.cancel()
        await asyncio.gather(engine_watch_task, return_exceptions=True)
        # Release workers and connections even when the serving context raises.
        try:
            await app.state.telemetry_jobs.aclose()
        finally:
            await _shutdown_services(settings, cleanup_task)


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


class StaticCacheControlMiddleware:
    """
    Cache headers middleware: static assets are safe to cache (immutable fingerprinted
    assets cached for 1 year, other static for 1 hour), while user-generated audio is private.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        import posixpath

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


def create_app(*, engine_supervisor: EngineSupervisor | None = None) -> FastAPI:
    """Factory function creating configured FastAPI application instance."""
    settings = get_settings()

    app = FastAPI(
        title="galgame2voice",
        description="Lightweight Python/FastAPI companion extension patch for GPT-SoVITS",
        version=settings.app_version,
        lifespan=lifespan,
        docs_url="/docs" if settings.enable_docs else None,
        redoc_url="/redoc" if settings.enable_docs else None,
        # The schema lists every endpoint and is served without the console token, so it
        # stays off with the docs pages that read it.
        openapi_url="/openapi.json" if settings.enable_docs else None,
    )
    app.state.engine_supervisor = (
        engine_supervisor if engine_supervisor is not None else DefaultEngineSupervisor()
    )

    # 1. Configure CORS Middleware
    # Trust loopback only on this server's port (even when the launcher auto-switches
    # away from a busy 8080), plus origins explicitly configured via cors_origins.
    cors_origins = [
        f"http://127.0.0.1:{settings.port}",
        f"http://localhost:{settings.port}",
        f"http://[::1]:{settings.port}",
    ]
    if "cors_origins" in settings.model_fields_set:
        cors_origins = list(dict.fromkeys([*cors_origins, *settings.cors_origins]))
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=settings.cors_allow_credentials,
        allow_methods=settings.cors_allow_methods,
        allow_headers=settings.cors_allow_headers,
    )

    # Request rate limiting. Middleware added later wraps this one, so the
    # cache-control/gzip/host-validation layers run first; CORS is inside it, so
    # 429s bypassing CORS is acceptable: the console is same-origin.
    app.add_middleware(RateLimitMiddleware)

    # DNS Rebinding mitigation (audit finding: Host header validation).
    from galgame2voice.security.auth import is_auth_disabled

    app.add_middleware(CrossSiteGuardMiddleware)
    _is_loopback_host = is_local_only_host(settings.host)
    if (
        settings.auth_disabled
        and _is_loopback_host
        and is_auth_disabled()
        and not settings.host_header_validation_disabled
    ):
        app.add_middleware(HostValidationMiddleware)

    # Compress large static/JS/CSS payloads.
    app.add_middleware(GZipMiddleware, minimum_size=1024)

    # Cache headers: static assets vs user-generated audio
    app.add_middleware(StaticCacheControlMiddleware)

    # 2. Register API Routers (every router except health gets console token auth as a
    # router-level dependency; health declares it per-route for /api/system/*, leaving
    # /api/health unauthenticated)
    auth_deps = [Depends(require_auth)]
    app.include_router(health.router)
    app.include_router(characters.media_router)
    app.include_router(backgrounds.media_router)
    app.include_router(config.router, dependencies=auth_deps)
    app.include_router(voice.router, dependencies=auth_deps)
    app.include_router(characters.router, dependencies=auth_deps)
    app.include_router(backgrounds.router, dependencies=auth_deps)
    app.include_router(chat.router, dependencies=auth_deps)
    app.include_router(metrics.router, dependencies=auth_deps)
    app.include_router(system.router, dependencies=auth_deps)


    # 3. Mount Static Audio Storage Directory
    settings.audio_dir.mkdir(parents=True, exist_ok=True)
    app.mount(
        "/audio",
        AudioStaticFiles(directory=str(settings.audio_dir)),
        name="audio",
    )

    # 4. Mount Frontend Static Assets
    if settings.static_dir.exists():
        app.mount(
            "/static",
            StaticFiles(directory=str(settings.static_dir)),
            name="static",
        )

        @app.get("/", include_in_schema=False)
        async def serve_index():
            index_path = settings.static_dir / "index.html"
            if index_path.exists():
                return FileResponse(str(index_path))
            return JSONResponse({"message": "galgame2voice backend active. UI index.html not found."})
    else:
        @app.get("/", include_in_schema=False)
        async def root_fallback():
            return JSONResponse({
                "app": settings.app_name,
                "version": settings.app_version,
                "docs": "/docs",
                "status": "/api/health",
            })

    @app.get("/settings.html", include_in_schema=False)
    @app.get("/console", include_in_schema=False)
    @app.get("/settings", include_in_schema=False)
    async def console_redirect(request: Request):
        query = request.url.query
        target_url = f"/?settings=1&{query}" if query else "/?settings=1"
        return RedirectResponse(url=target_url, status_code=status.HTTP_307_TEMPORARY_REDIRECT)

    # Global Exception Handler Sanitizing Internal Errors
    @app.exception_handler(Exception)
    async def global_exception_handler(request: Request, exc: Exception):
        logger.error("Unhandled Exception on %s %s: %s", request.method, request.url.path, exc, exc_info=True)
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal Server Error", "error_type": type(exc).__name__},
        )

    # Storage errors get their own handler so the user sees why, not a generic 500.
    @app.exception_handler(sqlite3.Error)
    @app.exception_handler(OSError)
    async def storage_exception_handler(request: Request, exc: Exception):
        message = describe_database_write_error(exc)
        if message is None:
            return await global_exception_handler(request, exc)
        logger.error("Storage error on %s %s: %s", request.method, request.url.path, exc, exc_info=True)
        return JSONResponse(
            status_code=507 if message == DISK_FULL_MESSAGE else 503,
            content={"detail": message, "error_type": type(exc).__name__},
        )

    return app


# Application singleton instance for Uvicorn
require_settings()
app = create_app()


def run():
    """CLI execution entrypoint.

    `galgame2voice doctor [--json] [--offline]` diagnoses the local environment
    and exits instead of serving; every other invocation starts the server.
    """
    argv = sys.argv[1:]
    if argv and argv[0] == "doctor":
        from galgame2voice.doctor import main as doctor_main

        raise SystemExit(doctor_main(argv[1:]))

    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "galgame2voice.main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.debug,
        log_config=None,  # Delegate log formatting to custom MaskingFilter logger
    )


if __name__ == "__main__":
    run()
