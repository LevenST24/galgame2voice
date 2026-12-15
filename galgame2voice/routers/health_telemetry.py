"""
Telemetry schemas and hardware/storage collection helpers for health diagnostics.
"""

import asyncio
import logging
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Request
from pydantic import BaseModel, Field

from galgame2voice import __version__
from galgame2voice.config import get_settings
from galgame2voice.services import engine_state
from galgame2voice.services.engine_state import GptSovitsTelemetry
from galgame2voice.services.engine_supervisor import get_engine_supervisor
from galgame2voice.services.sovits_endpoint import (
    DEFAULT_SOVITS_BASE_URL,
    SovitsEndpoint,
    parse_sovits_endpoint,
)
from galgame2voice.services.sovits_installation import read_sovits_directory
from galgame2voice.services.telemetry_jobs import TelemetryJobs, default_telemetry_jobs
from galgame2voice.utils.async_tasks import gather_owned
from galgame2voice.utils.hardware import detect_gpu_capability, get_system_memory_status
from galgame2voice.utils.precision import read_db_precision, resolve_initial_device_and_half

logger = logging.getLogger("galgame2voice.routers.health")

# Directory metrics are cached: the settings console re-requests status on demand,
# and scanning thousands of cache files each time would freeze the event loop.
_DIR_METRICS_TTL_SECONDS = 15.0
_DIR_METRICS_MAX_ENTRIES = 64
_dir_metrics_cache: dict[str, tuple[float, tuple[int, float]]] = {}
_dir_metrics_cache_lock = threading.Lock()

_GPU_METRICS_TTL_SECONDS = 60.0
_gpu_telemetry_cache: tuple[float, tuple[bool, str]] | None = None


class AppTelemetry(BaseModel):
    """Application level telemetry information."""

    name: str = "galgame2voice"
    version: str = __version__
    uptime_seconds: float
    start_time: str
    python_version: str
    pid: int
    memory_usage_mb: float | None = None


class DatabaseTelemetry(BaseModel):
    """Database connectivity and state telemetry."""

    status: str
    wal_mode: bool
    path: str


class StorageTelemetry(BaseModel):
    """Storage metrics for audio and data directories."""

    audio_files_count: int
    audio_dir_size_mb: float
    data_dir_size_mb: float


class HardwareTelemetry(BaseModel):
    """Host GPU and system memory diagnostic telemetry."""

    gpu_available: bool
    gpu_name: str
    fp32_forced: bool
    inference_precision: str | None = Field(
        default=None,
        description="Precision passed to this managed engine at launch; unknown for external engines",
    )
    precision_source: str = "unknown"
    next_inference_precision: str | None = None
    precision_pending_restart: bool | None = None
    configured_precision: str = "auto"
    system_memory_gb: float | None = None
    system_memory_avail_gb: float | None = None


class SystemStatusResponse(BaseModel):
    """Full comprehensive system diagnostic status response."""

    status: str  # "healthy" | "degraded"
    timestamp: str
    app: AppTelemetry
    database: DatabaseTelemetry
    gpt_sovits: GptSovitsTelemetry
    storage: StorageTelemetry
    hardware: HardwareTelemetry


async def get_effective_sovits_url() -> str:
    """Returns the unified effective GPT-SoVITS URL.

    Thin wrapper over the unified resolver (explicit process env > SQLite >
    .env/Settings > built-in default) — the same source the runtime traffic
    uses. Never raises: falls back to the Settings/default layer on error.
    """
    try:
        return (await engine_state.resolve_effective_sovits_endpoint()).base_url
    except Exception as exc:
        logger.debug("Failed resolving effective sovits url: %s", exc)
    try:
        return parse_sovits_endpoint(
            engine_state.get_settings().gpt_sovits_base_url, source="dotenv"
        ).base_url
    except Exception:
        return DEFAULT_SOVITS_BASE_URL


async def _resolve_sovits_endpoint_best_effort() -> SovitsEndpoint | None:
    """Resolves the effective endpoint, returning None (never raising) on failure."""
    try:
        return await engine_state.resolve_effective_sovits_endpoint()
    except Exception as exc:
        logger.debug("Failed resolving GPT-SoVITS endpoint: %s", exc)
        return None


def _scan_dir_sync(directory: Path) -> tuple[int, float]:
    """Blocking recursive file count + size scan (runs in a worker thread)."""
    if not directory.exists() or not directory.is_dir():
        return 0, 0.0
    count = 0
    total_bytes = 0
    try:
        for p in directory.rglob("*"):
            try:
                if p.is_file():
                    count += 1
                    total_bytes += p.stat().st_size
            except OSError:
                continue
    except OSError:
        pass
    return count, round(total_bytes / (1024 * 1024), 2)


async def _get_dir_metrics_cached(directory: Path, owner: TelemetryJobs | None = None) -> tuple[int, float]:
    """TTL-cached directory metrics computed off the event loop."""
    absolute = Path(directory)
    if not absolute.is_absolute():
        absolute = await asyncio.to_thread(absolute.absolute)
    key = os.path.normcase(str(absolute))
    time_mod = _h("time", time)
    now = time_mod.monotonic()
    with _dir_metrics_cache_lock:
        cached = _dir_metrics_cache.get(key)
        if cached is not None:
            stamp, value = cached
            if now - stamp < _DIR_METRICS_TTL_SECONDS:
                _dir_metrics_cache.pop(key)
                _dir_metrics_cache[key] = cached
                return value

    async def collect():
        value = await asyncio.to_thread(_h("_scan_dir_sync", _scan_dir_sync), absolute)
        with _dir_metrics_cache_lock:
            _dir_metrics_cache[key] = (_h("time", time).monotonic(), value)
            while len(_dir_metrics_cache) > _DIR_METRICS_MAX_ENTRIES:
                _dir_metrics_cache.pop(next(iter(_dir_metrics_cache)))
        return value

    return await (owner or default_telemetry_jobs).run(("directory", key), collect)


def _get_process_memory_mb() -> float | None:
    """Retrieves RSS memory usage in MB using psutil if available."""
    try:
        import psutil

        process = psutil.Process(os.getpid())
        return round(process.memory_info().rss / (1024 * 1024), 2)
    except Exception:
        return None


def _h(name: str, default):
    health_mod = sys.modules.get("galgame2voice.routers.health")
    return getattr(health_mod, name, default) if health_mod is not None else default


def _get_gpu_telemetry_cached() -> tuple[bool, str]:
    """TTL-cached static GPU capability to prevent blocking subprocess spawning on frequent status polls."""
    global _gpu_telemetry_cache
    health_mod = sys.modules.get("galgame2voice.routers.health")
    cache = getattr(health_mod, "_gpu_telemetry_cache", _gpu_telemetry_cache) if health_mod else _gpu_telemetry_cache
    time_mod = _h("time", time)
    now = time_mod.monotonic()
    if cache is not None:
        stamp, val = cache
        if now - stamp < _GPU_METRICS_TTL_SECONDS:
            return val
    gpu_avail, gpu_name, _ = _h("detect_gpu_capability", detect_gpu_capability)(allow_torch_import=False)
    val = (gpu_avail, gpu_name or "N/A")
    _gpu_telemetry_cache = (time_mod.monotonic(), val)
    if health_mod is not None and hasattr(health_mod, "_gpu_telemetry_cache"):
        health_mod._gpu_telemetry_cache = _gpu_telemetry_cache
    return val


def _collect_hardware_telemetry_sync(
    endpoint: SovitsEndpoint | None = None,
    gpu_snapshot: tuple[bool, str] | None = None,
) -> HardwareTelemetry:
    """Collects GPU capability and host RAM telemetry synchronously."""
    total_ram, avail_ram = _h("get_system_memory_status", get_system_memory_status)()
    gpu_avail, gpu_name = (
        gpu_snapshot if gpu_snapshot is not None else _h("_get_gpu_telemetry_cached", _get_gpu_telemetry_cached)()
    )
    settings = _h("get_settings", get_settings)()
    project_root = settings.project_root
    try:
        sovits_dir = _h("read_sovits_directory", read_sovits_directory)(project_root) or project_root
    except (OSError, ValueError, UnicodeError):
        # The directory card explains an unreadable hint; telemetry must still load.
        sovits_dir = project_root

    device, is_half, source = _h("resolve_initial_device_and_half", resolve_initial_device_and_half)(
        project_root, sovits_dir, db_path=settings.db_path, gpu_available=gpu_avail,
    )
    next_prec: str | None = "CPU" if device == "cpu" else "FP16" if is_half else "FP32"
    if source == "default" and gpu_name == "N/A":
        # A failed native inventory does not prove CPU-only hardware. Explicit
        # env/DB/cache/YAML choices still have a known next launch mode.
        next_prec = None
    active_prec = _h("get_engine_supervisor", get_engine_supervisor)().get_managed_precision(endpoint)

    cfg_prec = _h("read_db_precision", read_db_precision)(project_root, db_path=settings.db_path) or "auto"
    env_prec = os.environ.get("GPT_SOVITS_PRECISION", "").strip().lower()
    if env_prec == "cpu" or os.environ.get("GPT_SOVITS_DEVICE", "").strip().lower() == "cpu":
        cfg_prec = "cpu"
    elif env_prec in ("fp16", "half", "true", "1"):
        cfg_prec = "fp16"
    elif env_prec in ("fp32", "float32", "false", "0"):
        cfg_prec = "fp32"
    elif env_prec == "auto":
        cfg_prec = "auto"

    return HardwareTelemetry(
        gpu_available=gpu_avail,
        gpu_name=gpu_name,
        fp32_forced=active_prec == "FP32",
        inference_precision=active_prec,
        precision_source="managed_launch" if active_prec else "unknown",
        next_inference_precision=next_prec,
        precision_pending_restart=(active_prec != next_prec) if active_prec and next_prec else None,
        configured_precision=cfg_prec,
        system_memory_gb=total_ram,
        system_memory_avail_gb=avail_ram,
    )


def _resolve_rel_db_path(db_path: Path, project_root: Path, data_dir_name: str) -> str:
    """Returns normalized relative database path with safe fallback for out-of-tree test databases."""
    try:
        return db_path.relative_to(project_root).as_posix()
    except Exception:
        folder = Path(data_dir_name)
        # DATA_DIR_NAME may itself be an absolute external directory. Returning
        # it here would expose the host path in otherwise normalized telemetry.
        if folder.is_absolute() or ".." in folder.parts:
            folder = Path("data")
        return f"{folder.as_posix()}/{db_path.name}"


async def _collect_hardware_telemetry(endpoint: SovitsEndpoint | None, owner: TelemetryJobs) -> HardwareTelemetry:
    # Physical GPU identity can be shared, while configuration and managed-engine
    # precision are sampled afresh for each request after the slow probe finishes.
    gpu = await owner.run(("gpu",), lambda: asyncio.to_thread(_h("_get_gpu_telemetry_cached", _get_gpu_telemetry_cached)))
    return await asyncio.to_thread(_h("_collect_hardware_telemetry_sync", _collect_hardware_telemetry_sync), endpoint, gpu)


async def _collect_system_status(request: Request, owner: TelemetryJobs) -> SystemStatusResponse:
    """
    Deep diagnostic telemetry endpoint for Web Management Console.
    Inspects DB state, GPT-SoVITS latency, storage sizes, memory usage, and hardware telemetry.
    """
    settings = _h("get_settings", get_settings)()
    start_time = getattr(request.app.state, "start_time", time.time())
    uptime = round(time.time() - start_time, 2)
    start_time_iso = getattr(
        request.app.state,
        "start_time_iso",
        datetime.fromtimestamp(start_time, tz=timezone.utc).isoformat(),
    )

    # 1-5 gathered in PARALLEL: the GPT-SoVITS probe (network-bound) overlaps
    # with storage scans, memory retrieval, and hardware telemetry (thread-bound) so total latency = max, not sum.
    sovits_endpoint = await _h("_resolve_sovits_endpoint_best_effort", _resolve_sovits_endpoint_best_effort)()
    probe_fn = _h("_probe_gpt_sovits", engine_state.probe_gpt_sovits)
    url_fn = _h("get_effective_sovits_url", get_effective_sovits_url)
    gpt_probe_task = asyncio.create_task(
        probe_fn(sovits_endpoint.base_url if sovits_endpoint else await url_fn())
    )
    dir_metrics_fn = _h("_get_dir_metrics_cached", _get_dir_metrics_cached)
    audio_metrics_task = asyncio.create_task(dir_metrics_fn(settings.audio_dir, owner))
    data_metrics_task = asyncio.create_task(dir_metrics_fn(settings.data_dir, owner))
    memory_task = asyncio.create_task(asyncio.to_thread(_h("_get_process_memory_mb", _get_process_memory_mb)))
    hardware_task = asyncio.create_task(_h("_collect_hardware_telemetry", _collect_hardware_telemetry)(sovits_endpoint, owner))
    database_exists_task = asyncio.create_task(asyncio.to_thread(settings.db_path.exists))

    tasks = [gpt_probe_task, audio_metrics_task, data_metrics_task, memory_task, hardware_task, database_exists_task]
    results = await gather_owned(tasks)
    gpt_probe, (audio_count, audio_size_mb), (_, data_size_mb), memory_mb, hardware_telemetry, database_exists = results
    if sovits_endpoint is not None:
        gpt_probe.source = sovits_endpoint.source

    # 2. Database Status Check (Normalized Relative Path)
    db_telemetry = DatabaseTelemetry(
        status="connected" if database_exists else "initializing",
        wal_mode=True,
        path=_resolve_rel_db_path(settings.db_path, settings.project_root, settings.data_dir_name),
    )

    # 3. Storage Metrics
    storage_telemetry = StorageTelemetry(
        audio_files_count=audio_count,
        audio_dir_size_mb=audio_size_mb,
        data_dir_size_mb=data_size_mb,
    )

    # 4. Process Memory & Runtime Telemetry
    app_telemetry = AppTelemetry(
        name=settings.app_name,
        version=settings.app_version,
        uptime_seconds=uptime,
        start_time=start_time_iso,
        python_version=sys.version.split()[0],
        pid=os.getpid(),
        memory_usage_mb=memory_mb,
    )

    overall_status = "healthy" if gpt_probe.status == "reachable" else "degraded"

    return SystemStatusResponse(
        status=overall_status,
        timestamp=datetime.now(timezone.utc).isoformat(),
        app=app_telemetry,
        database=db_telemetry,
        gpt_sovits=gpt_probe,
        storage=storage_telemetry,
        hardware=hardware_telemetry,
    )
