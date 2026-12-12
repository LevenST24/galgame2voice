"""Shared GPT-SoVITS probe and restart-coordination state for services and routers.

Extracted to preserve strict one-way layering (`routers -> services`) so
`services/engine_supervisor.py` never imports `routers/health.py`.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import threading
import time
from typing import Any

from fastapi import status
import httpx
from pydantic import BaseModel

from galgame2voice.config import get_settings
from galgame2voice.services.sovits_endpoint import (
    SovitsEndpoint,
    resolve_effective_sovits_endpoint,
)
from galgame2voice.utils.logger import sanitize_error_detail


class GptSovitsTelemetry(BaseModel):
    """GPT-SoVITS backend reachability telemetry."""

    status: str  # "reachable" | "busy" | "unreachable"
    base_url: str
    latency_ms: float | None = None
    error: str | None = None
    # Where the probed base_url came from: "env" | "db" | "dotenv" | "default".
    # Optional for backward compatibility with older serialized payloads.
    source: str | None = None


_engine_restart_lock: Any = threading.Lock()
_engine_restart_target: str | None = None

_get_managed_launch_for_url: Callable[[str], Any | None] | None = None
_mark_engine_launch_ready: Callable[[Any, str | None], None] | None = None


def register_launch_state_hooks(
    get_launch: Callable[[str], Any | None],
    mark_ready: Callable[[Any, str | None], None],
) -> None:
    """Register supervisor launch-lookup/readiness hooks without creating a service import cycle."""
    global _get_managed_launch_for_url, _mark_engine_launch_ready
    _get_managed_launch_for_url = get_launch
    _mark_engine_launch_ready = mark_ready


def acquire_engine_restart_lock() -> Any:
    """Acquire and return the current engine restart lock object."""
    lock = _engine_restart_lock
    lock.acquire()
    return lock


def try_begin_engine_restart(target_url: str) -> Any | None:
    """Non-blockingly acquire the restart lock for ``target_url``, returning the lock or None."""
    global _engine_restart_target
    lock = _engine_restart_lock
    if not lock.acquire(blocking=False):
        return None
    _engine_restart_target = target_url
    return lock


def finish_engine_restart(lock: Any | None = None) -> None:
    """Clear the active restart target and release the restart lock."""
    global _engine_restart_target
    _engine_restart_target = None
    (lock if lock is not None else _engine_restart_lock).release()


@contextmanager
def engine_restart_guard(target_url: str) -> Iterator[None]:
    """Hold the restart lock and publish ``target_url`` until the block exits."""
    global _engine_restart_target
    lock = acquire_engine_restart_lock()
    _engine_restart_target = target_url
    try:
        yield
    finally:
        _engine_restart_target = None
        lock.release()


def is_restarting_endpoint(endpoint: SovitsEndpoint) -> bool:
    """Return True when ``endpoint`` is the target of an active engine restart."""
    return bool(_engine_restart_lock.locked()) and _engine_restart_target == endpoint.base_url


async def _probe_custom_gpt_sovits_target(target: str, base_url: str, t0: float) -> GptSovitsTelemetry:
    """One-shot probe against an explicitly different URL.

    Connect budget 1s: healthy local engines connect in <50ms;
    some VPN/TUN stacks delay loopback refusals to ~2s, so a tight
    budget converts 'engine down' into a fast unreachable verdict.
    """
    from galgame2voice.services.gpt_sovits_client import HEALTH_CONNECTION_ERRORS, HEALTH_TIMEOUT

    async with httpx.AsyncClient(trust_env=False, timeout=HEALTH_TIMEOUT) as one_shot:
        try:
            resp = await one_shot.get(f"{target}/control")
        except HEALTH_CONNECTION_ERRORS:
            raise
        except httpx.ReadTimeout:
            return GptSovitsTelemetry(
                status="busy",
                base_url=base_url,
                latency_ms=round((time.perf_counter() - t0) * 1000, 2),
                error="ReadTimeout: engine accepted the connection but is busy",
            )
        except Exception:
            resp = await one_shot.get(f"{target}/")
        latency = round((time.perf_counter() - t0) * 1000, 2)
        if resp.status_code in (status.HTTP_200_OK, status.HTTP_400_BAD_REQUEST):
            return GptSovitsTelemetry(
                status="reachable",
                base_url=base_url,
                latency_ms=latency,
                error=None,
            )
        return GptSovitsTelemetry(
            status="unreachable",
            base_url=base_url,
            latency_ms=latency,
            error=f"Unexpected status code: {resp.status_code}",
        )


async def probe_gpt_sovits(base_url: str) -> GptSovitsTelemetry:
    """Check GPT-SoVITS reachability through the shared singleton client pool.

    Probes GET /control (falling back to GET / only when /control fails other
    than by a connection error). HTTP 200/400 counts as reachable.
    """
    t0 = time.perf_counter()
    target = (base_url or "").strip().rstrip("/")
    if not target.startswith(("http://", "https://")):
        return GptSovitsTelemetry(
            status="unreachable",
            base_url=base_url or "",
            latency_ms=0.0,
            error="Invalid base_url: scheme must be http or https",
        )

    try:
        from galgame2voice.services.gpt_sovits_client import get_gpt_sovits_client

        client = get_gpt_sovits_client()
        before_launch = (
            _get_managed_launch_for_url(target) if _get_managed_launch_for_url is not None else None
        )

        if target and target != client.base_url.rstrip("/"):
            telemetry = await _probe_custom_gpt_sovits_target(target, base_url, t0)
            if telemetry.status == "reachable" and _mark_engine_launch_ready is not None:
                _mark_engine_launch_ready(before_launch, target)
            return telemetry

        result = await client.check_health()
        latency = round((time.perf_counter() - t0) * 1000, 2)
        reachable = bool(result.get("connected"))
        if reachable and _mark_engine_launch_ready is not None:
            _mark_engine_launch_ready(before_launch, target)
        raw_err = result.get("error")
        safe_err = sanitize_error_detail(raw_err) if raw_err else None
        return GptSovitsTelemetry(
            status="reachable" if reachable else "busy" if result.get("status") == "busy" else "unreachable",
            base_url=result.get("url") or target,
            latency_ms=latency,
            error=safe_err,
        )
    except Exception as exc:
        latency = round((time.perf_counter() - t0) * 1000, 2)
        safe_err = sanitize_error_detail(exc)
        return GptSovitsTelemetry(
            status="unreachable",
            base_url=base_url,
            latency_ms=latency,
            error=f"{type(exc).__name__}: {safe_err}",
        )


__all__ = [
    "GptSovitsTelemetry",
    "acquire_engine_restart_lock",
    "engine_restart_guard",
    "finish_engine_restart",
    "get_settings",
    "is_restarting_endpoint",
    "probe_gpt_sovits",
    "register_launch_state_hooks",
    "resolve_effective_sovits_endpoint",
    "try_begin_engine_restart",
]
