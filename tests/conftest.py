"""Shared fixtures: every test gets its own database, folders and services, and never reaches the real host."""

import asyncio
import atexit
from contextlib import closing
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
from typing import Dict, Any, List, Optional
import pytest
import httpx

from galgame2voice.security import url_guard
from galgame2voice.security.url_guard import OFFICIAL_LLM_HOSTS
from tests.helpers.audio import make_test_wav_bytes, write_test_wav

# 净化沙箱环境中 no_proxy/NO_PROXY 环境变量里的带方括号 IPv6 地址（如 [::1]、[fd8b:4f84:7d32:99::1]）。
# 沙箱环境注入的代理忽略列表中常包含带括号的 IPv6 地址，但 httpx 创建 Client 时通过 urlparse 解析代理规则，
# 会将形如 [::1] 误判为 host 为 "["、port 为 ":1]"，进而抛出 httpx.InvalidURL: Invalid port: ':1]'。
# 将其净化为无括号形式（::1）后，httpx 能正常解析，且不破坏原有的代理绕过名单。
for _proxy_var in ("no_proxy", "NO_PROXY"):
    _val = os.environ.get(_proxy_var)
    if _val:
        os.environ[_proxy_var] = re.sub(r"\[([0-9a-fA-F:]+)\]", r"\1", _val)

os.environ.setdefault("GALGAME2VOICE_SKIP_MEM_CHECK", "1")


def pytest_configure(config):
    # pytest.ini sets --basetemp under .local/cache, and pytest creates only the last
    # folder of it. A fresh checkout (every CI run) has no .local/cache yet.
    if config.option.basetemp:
        Path(config.option.basetemp).absolute().parent.mkdir(parents=True, exist_ok=True)
    for line in _CAPABILITY_MARKER_DESCRIPTIONS:
        config.addinivalue_line("markers", line)
    config.addinivalue_line(
        "markers",
        "real_hardware_probe: keeps the real probe functions in galgame2voice.utils.hardware "
        "(subprocess runner, host memory, cgroup reader) instead of the suite-wide stubs; "
        "the test either fakes the OS beneath them itself or really reads the host",
    )


# A few tests need OS facilities that locked-down hosts withhold. They are marked, and skipped with a reason
# only where a probe that does the same work really fails, so such a host does not look like a broken product.

_CAPABILITY_MARKER_DESCRIPTIONS = (
    "requires_piped_subprocess: needs subprocesses with piped stdio (real ffmpeg / audio conversion)",
    "requires_process_termination: needs permission to terminate a child process it started",
    "wall_clock: asserts an absolute wall-clock budget, so it is skipped under coverage instrumentation",
    "serial: runs sequentially outside pytest-xdist workers when host resources or timing budgets cannot be shared",
)

_PROBE_SUBPROCESS_TIMEOUT_SECONDS = 60.0

PIPED_SUBPROCESS_SKIP_REASON = (
    "host cannot spawn subprocesses with piped stdio, which on Windows requires "
    "a named pipe (real ffmpeg/audio-conversion paths cannot run here)"
)
PROCESS_TERMINATION_SKIP_REASON = (
    "host denies terminating a process this suite started, so process-tree "
    "cleanup cannot be exercised here"
)


def _probe_piped_subprocess() -> bool:
    """True when a subprocess with piped stdio can be started."""
    try:
        result = subprocess.run(
            [sys.executable, "-c", "print('ok')"], capture_output=True, timeout=_PROBE_SUBPROCESS_TIMEOUT_SECONDS)
    except (OSError, NotImplementedError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and b"ok" in result.stdout


def _probe_process_termination() -> bool:
    """True when the host lets us terminate a process this suite started."""
    try:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    except OSError:
        return False
    try:
        if sys.platform == "win32":
            result = subprocess.run(
                ["taskkill", "/f", "/pid", str(proc.pid)],
                capture_output=True,
                text=True,
            )
            return result.returncode == 0
        proc.terminate()
        return True
    except OSError:
        return False
    finally:
        try:
            proc.kill()
        except OSError:
            pass


_MARKER_PROBES = (
    ("requires_piped_subprocess", _probe_piped_subprocess, PIPED_SUBPROCESS_SKIP_REASON),
    ("requires_process_termination", _probe_process_termination, PROCESS_TERMINATION_SKIP_REASON),
)


def pytest_make_parametrize_id(val, argname):
    # The test's name goes into an environment variable, and Windows refuses one that holds a whole archive.
    # An archive also holds the time it was made, so each xdist worker would name the test differently.
    if isinstance(val, bytes) or isinstance(val, str) and len(val) > 200:
        return argname


def pytest_collection_modifyitems(config, items):
    """Turns capability markers into skips when the host lacks the capability."""
    # A wall-clock assertion and a coverage run cannot both be honest: tracing
    # multiplies the cost of every executed line, so a budget like "average cache
    # hit under 0.005 ms" measures the tracer, not the cache. Skipping is the
    # only outcome that does not turn the coverage job into a false alarm.
    coverage_active = bool(config.getoption("cov_source", None)) and not config.getoption("no_cov", False)
    if coverage_active:
        for item in items:
            if "wall_clock" in item.keywords:
                item.add_marker(pytest.mark.skip(
                    reason="wall-clock assertion is meaningless under coverage instrumentation"
                ))

    for marker_name, probe, skip_reason in _MARKER_PROBES:
        matching = [item for item in items if marker_name in item.keywords]
        if matching and not probe():
            for item in matching:
                item.add_marker(pytest.mark.skip(reason=skip_reason))


def _filter_aiosqlite_teardown_race(args: threading.ExceptHookArgs) -> None:
    """Swallows the known aiosqlite worker-thread race at loop teardown.

    When pytest-asyncio closes a test's event loop while a fire-and-forget
    background task's aiosqlite connection is still finishing, the worker
    thread raises RuntimeError('Event loop is closed'). This is harmless
    teardown noise, not a product bug; any other thread exception still
    surfaces through pytest's threadexception plugin.
    """
    exc = args.exc_value
    is_aiosqlite_worker = False
    tb = args.exc_traceback
    while tb is not None:
        if "aiosqlite" in tb.tb_frame.f_code.co_filename:
            is_aiosqlite_worker = True
            break
        tb = tb.tb_next
    if isinstance(exc, RuntimeError) and str(exc) == "Event loop is closed" and is_aiosqlite_worker:
        return
    _original_thread_excepthook(args)


_original_thread_excepthook = threading.excepthook
threading.excepthook = _filter_aiosqlite_teardown_race


class MockGptSovitsServer:
    """Stands in for the GPT-SoVITS engine: loads weights and reference audio, speaks, and fails when told to."""

    def __init__(self, base_url: str = "http://127.0.0.1:9880"):
        self.base_url = base_url
        self.current_gpt_weights = "weights/default.ckpt"
        self.current_sovits_weights = "weights/default.pth"
        self.current_refer_audio = "ref/default.wav"
        self.current_refer_text = "デフォルトの音声テキストです。"
        self.call_history: List[Dict[str, Any]] = []
        self.failure_step: Optional[str] = None

    def fail_on_step(self, step_name: Optional[str]):
        """Makes one step fail: 'set_gpt_weights', 'set_sovits_weights', 'set_refer_audio' or 'tts'."""
        self.failure_step = step_name

    async def handle_request(self, method: str, path: str, json_data: Optional[Dict[str, Any]] = None,
                             params: Optional[Dict[str, Any]] = None) -> httpx.Response:
        data = json_data or params or {}
        self.call_history.append({"endpoint": path, "payload": data})
        if path in ("/control", "/health", "/"):
            return httpx.Response(200, json={"status": "running", "version": "v2", "service": "GPT-SoVITS"})
        needed = {"/set_gpt_weights": "weights_path", "/set_sovits_weights": "weights_path",
                  "/set_refer_audio": "refer_audio_path", "/tts": "text"}.get(path)
        if needed is None:
            return httpx.Response(404, json={"error": f"Endpoint {path} not found"})
        if self.failure_step == path[1:]:
            return httpx.Response(500, json={"code": 1, "message": f"Mocked {path[1:]} error"})
        value = data.get(needed)
        if not value or (path != "/tts" and "invalid" in str(value)):
            return httpx.Response(400, json={"code": 1, "message": f"Invalid {needed}"})
        if path == "/tts":
            # About as long as the line takes to say, as from a real engine
            audio = make_test_wav_bytes(duration_sec=0.3 + 0.2 * len(value), amplitude=32512)
            return httpx.Response(200, content=audio, headers={"Content-Type": "audio/wav"})
        if path == "/set_gpt_weights":
            self.current_gpt_weights = str(value)
        elif path == "/set_sovits_weights":
            self.current_sovits_weights = str(value)
        else:
            self.current_refer_audio, self.current_refer_text = str(value), data.get("refer_text", "")
        return httpx.Response(200, json={"code": 0, "message": "success"})


_MIGRATED_TEMPLATE_DIR: Optional[Path] = None
_TEMPLATE_SIDECAR_FILES = (".master_key", ".console_token")


def _ensure_migrated_template_dir() -> Path:
    """Lazily builds one real migrated SQLite template directory per pytest process."""
    global _MIGRATED_TEMPLATE_DIR
    if (
        _MIGRATED_TEMPLATE_DIR is not None
        and (_MIGRATED_TEMPLATE_DIR / "galgame2voice.db").is_file()
    ):
        return _MIGRATED_TEMPLATE_DIR

    from galgame2voice.config import get_settings
    from galgame2voice.database.session import init_db

    cache_root = Path(__file__).resolve().parent.parent / ".local" / "cache" / "migrated-db-templates"
    cache_root.mkdir(parents=True, exist_ok=True)
    template_data_dir = Path(
        tempfile.mkdtemp(prefix=f"tpl_{os.getpid()}_", dir=str(cache_root))
    )
    atexit.register(shutil.rmtree, str(template_data_dir), True)

    template_db_path = template_data_dir / "galgame2voice.db"
    env_keys = ("DATA_DIR_NAME", "GALGAME2VOICE_DB_PATH", "GALGAME_DB_PATH")
    saved_env = {k: os.environ.get(k) for k in env_keys}
    errors: List[BaseException] = []

    def _init_worker() -> None:
        try:
            asyncio.run(init_db(str(template_db_path)))
        except BaseException as exc:
            errors.append(exc)

    try:
        os.environ["DATA_DIR_NAME"] = str(template_data_dir)
        os.environ["GALGAME2VOICE_DB_PATH"] = str(template_db_path)
        os.environ["GALGAME_DB_PATH"] = str(template_db_path)
        get_settings.cache_clear()
        worker = threading.Thread(target=_init_worker, daemon=True)
        worker.start()
        worker.join()
        if errors:
            raise errors[0]
    finally:
        for k, old_val in saved_env.items():
            if old_val is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = old_val
        get_settings.cache_clear()

    with closing(sqlite3.connect(str(template_db_path))) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        conn.commit()

    for suffix in ("-wal", "-shm"):
        Path(f"{template_db_path}{suffix}").unlink(missing_ok=True)

    _MIGRATED_TEMPLATE_DIR = template_data_dir
    return template_data_dir


@pytest.fixture
def mock_gpt_sovits():
    """Provides a fresh instance of MockGptSovitsServer."""
    return MockGptSovitsServer()


@pytest.fixture
async def configured_voice(tmp_path):
    """Supply an explicit neutral voice for tests that exercise audio output."""
    from galgame2voice.database import crud
    from galgame2voice.database.models import VoiceProfileCreate
    from galgame2voice.database.session import get_db, init_db
    await init_db()
    reference = write_test_wav(tmp_path / "test_reference.wav", duration_sec=4.0, sample_rate=16000)
    async with get_db() as conn:
        profile = await crud.create_voice_profile(conn, VoiceProfileCreate(
            name="Test voice", gpt_weights_path="test.ckpt", sovits_weights_path="test.pth",
            ref_audio_path=str(reference), prompt_text="Test reference", prompt_lang="ja",
        ))
        assert await crud.set_active_voice_profile(conn, profile.id)
    return profile


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    """Drops the lru_cached Settings around every test.

    ``get_settings()`` is memoized, so a test that redirects configuration
    through the environment (project root, data dir, DB path) would otherwise
    leave the next test reading the previous test's resolved settings — or read
    a stale object resolved before its own ``monkeypatch.setenv`` ran.
    """
    from galgame2voice.config import get_settings
    from galgame2voice.services.character_manager import CharacterManager
    from galgame2voice.services.chat_pipelines.context_builder import clear_acting_menu_cache
    from galgame2voice.utils.custom_readings import set_custom_readings

    get_settings.cache_clear()
    CharacterManager.reset_instance()
    clear_acting_menu_cache()
    try:
        yield
    finally:
        set_custom_readings([])
        clear_acting_menu_cache()
        CharacterManager.reset_instance()
        get_settings.cache_clear()


@pytest.fixture(autouse=True)
def forbid_unmarked_real_ffmpeg(request, monkeypatch):
    """Unit tests must not reach the real ffmpeg executable.

    ``is_ffmpeg_available()`` is **not** the decision point the conversion path
    uses — that is ``_run_ffmpeg_transcode`` → ``_require_ffmpeg_bin`` →
    ``find_ffmpeg``. A test that patches ``is_ffmpeg_available()`` therefore only
    *believes* it mocked ffmpeg: the real binary is still discovered, and the
    test quietly depends on whether the host happens to ship ffmpeg. That is how
    a suite goes red on a runner while passing on the developer's machine.

    Fail loudly instead. Tests that genuinely exercise the toolchain declare
    ``requires_piped_subprocess`` and are exempt.
    """
    if request.node.get_closest_marker("requires_piped_subprocess"):
        return

    def _forbidden(*args, **kwargs):
        raise AssertionError(
            "unit test reached real ffmpeg discovery through find_ffmpeg(); patch "
            "galgame2voice.utils.audio_converter.find_ffmpeg (the real decision "
            "point) or mark the test requires_piped_subprocess if it genuinely "
            "runs the toolchain"
        )

    monkeypatch.setattr("galgame2voice.utils.audio_converter.find_ffmpeg", _forbidden)


SYNTHETIC_HOST_MEMORY_GB = (16.0, 12.0)


@pytest.fixture(autouse=True)
def stub_real_hardware_probes(request, monkeypatch):
    """Unit tests must not read the real host's GPU, memory or cgroup limits.

    Every hardware reading in ``galgame2voice.utils.hardware`` bottoms out in three
    host reads: ``_exec_command_output`` (nvidia-smi, lspci, the Windows GPU query,
    sysctl), ``_detect_host_memory_status`` (Win32 API, /proc/meminfo, psutil) and
    ``get_cgroup_memory_available_gb`` on the default /sys/fs/cgroup root. Left real,
    ``get_gpu_vram_status()`` spawns nvidia-smi with a 2 s budget on every voice
    switch or status read, and the memory guard compares against whatever the
    runner happens to have free, so results depend on the machine.

    These three are stubbed at the bottom, so tests that patch a higher layer
    (``get_gpu_vram_status``, ``_detect_nvidia_smi_gpus``) or set
    ``GALGAME2VOICE_CGROUP_ROOT`` keep working unchanged: the host reports no GPU
    tool output, a fixed ample amount of memory, and no cgroup quota unless the
    test points the cgroup root at its own files. Tests that exercise the real
    probes declare ``real_hardware_probe`` and are exempt.
    """
    if request.node.get_closest_marker("real_hardware_probe"):
        return

    from galgame2voice.utils import hardware

    real_cgroup_available = hardware.get_cgroup_memory_available_gb

    def cgroup_available(cgroup_root=None):
        if cgroup_root is None and not os.getenv("GALGAME2VOICE_CGROUP_ROOT"):
            return None
        return real_cgroup_available(cgroup_root)

    monkeypatch.setattr(hardware, "_exec_command_output", lambda *args, **kwargs: None)
    monkeypatch.setattr(hardware, "_detect_host_memory_status", lambda: SYNTHETIC_HOST_MEMORY_GB)
    monkeypatch.setattr(hardware, "get_cgroup_memory_available_gb", cgroup_available)


@pytest.fixture(autouse=True)
def isolate_test_database(monkeypatch, tmp_path):
    """Ensures every test runs against an isolated temporary SQLite database."""
    template_dir = _ensure_migrated_template_dir()
    # The test suite drives the app through raw ASGI clients without console
    # tokens; dedicated auth tests re-enable authentication themselves.
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "1")
    # Redirect credential files as well as SQLite: ignored data/ is user data.
    test_data_dir = tmp_path / ".runtime-data"
    test_data_dir.mkdir()
    monkeypatch.setenv("DATA_DIR_NAME", str(test_data_dir))
    monkeypatch.setenv("AUDIO_DIR_NAME", str(tmp_path / ".runtime-audio"))
    monkeypatch.setenv("LOGS_DIR_NAME", str(tmp_path / ".runtime-logs"))
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    # Match Settings.db_path as well as the legacy DB environment override.
    path = str(test_data_dir / "galgame2voice.db")
    shutil.copy2(template_dir / "galgame2voice.db", path)
    for sidecar_name in _TEMPLATE_SIDECAR_FILES:
        src_sidecar = template_dir / sidecar_name
        if src_sidecar.is_file():
            shutil.copy2(src_sidecar, test_data_dir / sidecar_name)

    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", path)
    monkeypatch.setenv("GALGAME_DB_PATH", path)
    from galgame2voice.config import get_settings
    get_settings.cache_clear()
    from galgame2voice.routers.chat import set_chat_service
    set_chat_service(None)
    yield path
    set_chat_service(None)
    for db_file in (path, f"{path}-wal", f"{path}-shm"):
        if os.path.exists(db_file):
            try:
                os.remove(db_file)
            except OSError:
                pass


@pytest.fixture(autouse=True)
async def isolate_runtime_services(monkeypatch, isolate_test_database):
    """Singletons must use this test's paths and release their background jobs."""
    from galgame2voice.services import (
        character_manager,
        gpt_sovits_client,
        tts_cache_manager,
        tts_scheduler,
        voice_manager,
        voice_resolver,
    )
    from galgame2voice.utils import http_client
    owners = set()
    spawn = voice_manager.VoiceManager._spawn_background
    def track_background_owner(manager, coro):
        owners.add(manager)
        return spawn(manager, coro)
    monkeypatch.setattr(voice_manager.VoiceManager, "_spawn_background", track_background_owner)
    monkeypatch.setattr(tts_cache_manager, "_tts_cache_manager_instance", None)
    monkeypatch.setattr(tts_cache_manager, "_tts_cache_managers", {})
    monkeypatch.setattr(tts_scheduler, "_GLOBAL_TTS_SCHEDULER", None)
    monkeypatch.setattr(voice_manager, "_global_voice_manager", None)
    monkeypatch.setattr(gpt_sovits_client, "_global_gpt_sovits_client", None)
    monkeypatch.setattr(voice_resolver, "_GLOBAL_VOICE_RESOLVER", None)
    character_manager.CharacterManager.reset_instance()
    try:
        yield
    finally:
        character_manager.CharacterManager.reset_instance()
        manager = voice_manager._global_voice_manager
        if isinstance(manager, voice_manager.VoiceManager):
            owners.add(manager)
        # Close producers before the scheduler they use. Local test-created managers
        # can own warmups even when they were never installed as the global manager.
        for owner in owners:
            await owner.aclose()
        scheduler = tts_scheduler._GLOBAL_TTS_SCHEDULER
        if isinstance(scheduler, tts_scheduler.TtsScheduler):
            await scheduler.aclose()
        await tts_cache_manager.close_tts_cache_managers()
        await gpt_sovits_client.close_gpt_sovits_client()
        await http_client.close_shared_async_clients()
        character_manager.CharacterManager.reset_instance()


@pytest.fixture(autouse=True)
def hermetic_dns_for_official_hosts(monkeypatch):
    """实现测试环境的 DNS hermetic 化，避免沙箱环境不可信 DNS 影响测试。

    说明与理由：
    1. 这些测试（如各类 adapter 和 provider 测试）mock 了 HTTP transport，本意只测重试与诊断逻辑；
    2. 官方 host 本就是 allowlist 设计（url_guard.py 第 134 行对官方 host 强制 https 即体现了这一点）；
    3. 沙箱 DNS 不可信（官方域名常被解析到私网 IP 导致 _resolve_host 做真实 DNS 检查时抛 PermissionError 或返回拒绝误杀测试）。

    对 host.lower() 在 OFFICIAL_LLM_HOSTS 中的官方 host 直接返回 (True, "")，不做真实 DNS 解析；
    否则调用原始 _resolve_host(host, port)。
    """
    orig_resolve_host = url_guard._resolve_host

    def wrapper(host: str, port: int):
        hl = host.lower()
        if hl in OFFICIAL_LLM_HOSTS:
            return True, ""
        # RFC 保留域名与单测占位域名直通：
        # 理由：
        # 1. RFC 2606 / RFC 6761 保留的文档/测试专用域名（example.com, example.org, example.net 及 .test, .invalid, .example 后缀）；
        # 2. 测试套件内实际使用的占位域名（api.test.com、api.special.org，见 test_adversarial_m5.py、test_settings_console.py）。
        # 永远不可能是真实 SSRF 目标；单测使用它们做占位 URL 只关心 CRUD、表单回显与重试/错误诊断逻辑。
        # 沙箱环境不可信 DNS 会将任意域名解析到私网 IP 导致误杀，故在此直通避免沙箱污染。
        if (
            hl in ("example.com", "example.org", "example.net")
            or hl.endswith(
                (
                    ".test",
                    ".invalid",
                    ".example",
                    ".example.com",
                    ".example.org",
                    ".example.net",
                )
            )
            or hl in ("api.test.com", "api.special.org")
        ):
            return True, ""
        return orig_resolve_host(host, port)

    # 保留被替换函数的 cache_clear 属性（url_guard.py 第 111 行给 _resolve_host 挂了 cache_clear = clear_dns_cache），
    # wrapper 上也要能调到，否则引用它的测试会坏。
    wrapper.cache_clear = getattr(orig_resolve_host, "cache_clear", url_guard.clear_dns_cache)

    monkeypatch.setattr("galgame2voice.security.url_guard._resolve_host", wrapper)


@pytest.fixture
def temp_db_path():
    """Creates a temporary sqlite database file initialized via real schema migrations."""
    template_dir = _ensure_migrated_template_dir()
    fd, path = tempfile.mkstemp(suffix=".db", prefix="test_galgame2voice_")
    os.close(fd)
    shutil.copy2(template_dir / "galgame2voice.db", path)

    yield path

    for db_file in (path, f"{path}-wal", f"{path}-shm"):
        if os.path.exists(db_file):
            try:
                os.remove(db_file)
            except OSError:
                pass
