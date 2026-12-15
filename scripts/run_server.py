"""
Galgame2Voice Server Entry Point & Intelligent Auto-Launcher.
Handles automated GPT-SoVITS discovery & startup, browser auto-opening, and robust server lifecycle.
"""

import os
import sys
import time
import socket
import atexit
import signal
import threading
import webbrowser
import subprocess
import argparse
import importlib
import json
import shlex
from pathlib import Path
from typing import Any


def _print_python_too_old() -> None:
    print("\n" + "=" * 60)
    print(f"[错误] 当前 Python 版本为 {sys.version.split()[0]}，低于最低要求 (3.10+)")
    print("常见解决办法:")
    print("1. 前往官网下载安装最新 Python: https://www.python.org/downloads/")
    print("2. 安装时请务必勾选底部 'Add python.exe to PATH'")
    print("=" * 60 + "\n")


# 启动.bat runs whatever python is on PATH: say why before an import needs 3.10 syntax.
if sys.version_info < (3, 10):
    _print_python_too_old()
    sys.exit(1)

# Ensure repository root is importable when running scripts/run_server.py directly.
if not getattr(sys, "frozen", False):
    _repo_root = str(Path(__file__).resolve().parent.parent)
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from galgame2voice.runtime_paths import get_install_root, low_disk_hint  # noqa: E402

PROJECT_ROOT = get_install_root()
# Captured before tests monkeypatch PROJECT_ROOT. A redirected settings root
# wins over this default; otherwise the patched module global still applies.
_DEFAULT_PROJECT_ROOT = PROJECT_ROOT
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if __name__ == "__main__":
    # The API's engine restart must share this launcher's process ownership.
    sys.modules["scripts.run_server"] = sys.modules[__name__]


def _print_python_recovery_command(arguments: list[str]) -> None:
    """Show commands for the current interpreter in each supported shell."""
    command = [sys.executable, *arguments]
    if sys.platform == "win32":
        print(f"    命令提示符: {subprocess.list2cmdline(command)}")
        quoted = ["'" + part.replace("'", "''") + "'" for part in command]
        print("    PowerShell: & " + " ".join(quoted))
    else:
        print(f"    {shlex.join(command)}")


def check_python_environment() -> bool:
    """
    Validates Python runtime version and production core dependencies upfront.
    If dependencies are missing, offers automated installation or friendly guidance.
    """
    if sys.version_info < (3, 10):
        _print_python_too_old()
        return False

    core_deps = [
        ("fastapi", "fastapi"),
        ("uvicorn", "uvicorn"),
        ("aiosqlite", "aiosqlite"),
        ("pydantic", "pydantic"),
        ("httpx", "httpx"),
        ("pydantic_settings", "pydantic-settings"),
        ("psutil", "psutil"),
        ("cryptography", "cryptography"),
    ]
    if getattr(sys, "frozen", False):
        core_deps.append(("tkinter", "tkinter"))
    missing = []
    for mod_name, pkg_name in core_deps:
        try:
            __import__(mod_name)
        except ImportError:
            missing.append(pkg_name)

    if missing:
        print(f"\n[提示] 正在检查运行依赖... 发现缺少核心运行库: {', '.join(missing)}")
        if getattr(sys, "frozen", False):
            print("[错误] 便携包缺少运行组件。请重新解压完整的 Windows 便携包，保留 _internal 目录。")
            return False
        req_file = PROJECT_ROOT / "requirements.txt"
        if req_file.exists():
            print(f"[提示] 正在尝试自动安装依赖: {req_file.name} ...")
            try:
                subprocess.run(
                    [sys.executable, "-m", "pip", "install", "-r", str(req_file)],
                    check=True,
                )
            except Exception as e:
                print("\n" + "=" * 60)
                print(f"[错误] 核心运行依赖安装失败: {e}")
                print("请在命令行手动执行安装:")
                _print_python_recovery_command(["-m", "pip", "install", "-r", str(req_file)])
                print("如提示没有 pip，可先运行：")
                _print_python_recovery_command(["-m", "ensurepip", "--upgrade"])
                print("=" * 60 + "\n")
                return False
            importlib.invalidate_caches()
            still_missing = []
            for mod_name, pkg_name in core_deps:
                if pkg_name not in missing:
                    continue
                try:
                    __import__(mod_name)
                except ImportError:
                    still_missing.append(pkg_name)
            if still_missing:
                print(f"[错误] 安装命令已结束，但当前 Python 仍无法加载: {', '.join(still_missing)}")
                print("请检查 pip 安装位置及 PIP_TARGET、PIP_PREFIX；也可在项目目录运行 uv sync --frozen。")
                return False
            print("[OK] 运行依赖自动安装成功。")
        else:
            print("\n" + "=" * 60)
            print(f"[错误] 缺少核心运行库: {', '.join(missing)}")
            print("请手动运行：")
            _print_python_recovery_command(["-m", "pip", "install", *missing])
            print("=" * 60 + "\n")
            return False

    return True


# Third-party runtime packages imported while this module loads (via config,
# services/__init__.py, engine_supervisor, database, and crypto), before main()
# can run check_python_environment().
_STARTUP_IMPORT_DEPS = (
    "pydantic",
    "pydantic_settings",
    "fastapi",
    "httpx",
    "aiosqlite",
    "cryptography",
    "anyio",
)

if __name__ == "__main__" and not getattr(sys, "frozen", False) and (PROJECT_ROOT / "requirements.txt").is_file():
    # App imports below need these runtime packages before main() runs, so a
    # plain Python missing any of them gets the automatic install here. If that
    # cannot help, the import below still prints the recovery commands.
    try:
        for _mod in _STARTUP_IMPORT_DEPS:
            __import__(_mod)
    except ImportError:
        check_python_environment()


# E402: these imports must follow the sys.path bootstrap above, otherwise the
# script cannot find the package when it is executed directly from a checkout.
try:
    # Config first: it imports Pydantic, the dependency a broken source checkout usually lacks.
    from galgame2voice.config import get_settings, require_settings  # noqa: E402
    from galgame2voice.utils.precision import (  # noqa: E402, F401
        read_precision_cache,
        write_precision_cache,
        write_sovits_yaml_config,
        resolve_initial_device_and_half,
        sync_runtime_precision,
    )
    from galgame2voice.utils.hardware import get_gpu_vram_status  # noqa: E402, F401
    from galgame2voice.services.sovits_installation import (  # noqa: E402, F401
        find_engine_python,
        missing_engine_parts,
        read_sovits_directory,
        read_sovits_directory_hint,
        write_sovits_directory_hint,
    )
    from galgame2voice.services.engine_runtime import EngineLaunch, prepare_engine_entrypoint  # noqa: E402, F401
    from galgame2voice.services.engine_supervisor import (  # noqa: E402, F401
        _is_matching_managed_host,
        _launch_sovits_process,
        assign_process_to_job,
        build_gpt_sovits_env as _build_gpt_sovits_env,
        get_engine_supervisor,
        get_managed_engine_launch,
        get_managed_engine_precision,
        is_port_in_use,
        register_runtime_host,
        setup_windows_job_object as _setup_windows_job_object,
        terminate_process_tree,
    )
    from galgame2voice.utils.active_turns import stop_active_turns  # noqa: E402
    from galgame2voice.utils.windows_runtime import disable_console_quick_edit, kernel32  # noqa: E402
    from scripts.launcher_address import browser_hosts, lan_urls  # noqa: E402
    from scripts import desktop_instance  # noqa: E402
except ImportError as exc:
    # App imports above need third-party runtime packages before main() can run
    # the ordinary dependency check. Give source-checkout users a recovery path,
    # but keep missing local modules and frozen/imported launcher failures
    # visible to their callers.
    if (__name__ != "__main__" or getattr(sys, "frozen", False)
            or (exc.name or "").split(".")[0] not in _STARTUP_IMPORT_DEPS):
        raise
    print(f"[错误] 当前 Python 环境的运行依赖缺少或版本不兼容：{exc.name}。")
    print("请在项目目录打开终端，运行：uv sync --frozen")
    print("如果没有 uv，可先确认此 Python 有 pip，再运行：")
    _print_python_recovery_command(["-m", "pip", "install", "-r", str(PROJECT_ROOT / "requirements.txt")])
    print("如提示没有 pip，可先运行：")
    _print_python_recovery_command(["-m", "ensurepip", "--upgrade"])
    sys.exit(1)

def configure_windows_console() -> None:
    """Configure UTF-8 stdio and console window title on Windows during CLI startup."""
    if sys.platform == "win32":
        try:
            if hasattr(sys.stdout, "reconfigure"):
                sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            if hasattr(sys.stderr, "reconfigure"):
                sys.stderr.reconfigure(encoding="utf-8", errors="replace")
            import ctypes

            ctypes.windll.kernel32.SetConsoleTitleW("Galgame2Voice 启动器")
        except Exception:
            pass


def ensure_runtime_directories(root: Path | None = None) -> None:
    """Ensure writable runtime directories exist under the resolved project root."""
    target_root = _resolve_project_root() if root is None else Path(root)
    for dirname in ("logs", "data", "audio"):
        (target_root / dirname).mkdir(parents=True, exist_ok=True)


def init_launcher_runtime(root: Path | None = None, *, create_dirs: bool = True) -> None:
    """Explicit CLI startup initializer (replaces import-time filesystem/console side effects)."""
    configure_windows_console()
    if create_dirs:
        ensure_runtime_directories(root)


_SPAWNED_SOVITS_PROC = None
_SPAWNED_SOVITS_STARTED_AT: float | None = None
_SPAWNED_SOVITS_LAUNCH: EngineLaunch | None = None
_WINDOWS_JOB_HANDLE = None
_CONSOLE_CTRL_HANDLER = None
register_runtime_host(sys.modules[__name__])

# Console events that end the process: the window closed, the user signed out,
# or Windows is shutting down. Windows ends the process about 5 s after it
# reports one of them, so a turn in progress gets slightly less than that.
_CONSOLE_EXIT_EVENTS = frozenset({2, 5, 6})  # CTRL_CLOSE, CTRL_LOGOFF, CTRL_SHUTDOWN
_CONSOLE_EXIT_SAVE_SECONDS = 4.0


def setup_windows_job_object():
    """Creates a Windows Job Object configured with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE."""
    return _setup_windows_job_object()


class StoppedBySignal(SystemExit):
    """Raised by the launcher's signal handler: a deliberate stop, not a startup failure."""


def setup_signal_handlers():
    """
    Registers signal handlers for graceful shutdown on POSIX systems (and Windows where supported).
    Ensures SIGTERM (Docker stop / systemd), SIGHUP (terminal closure), and SIGQUIT clean up
    child processes and runtime PID/port files.
    """
    if threading.current_thread() is not threading.main_thread():
        return

    def _posix_signal_handler(signum, frame):
        cleanup_subprocesses()
        raise StoppedBySignal(128 + signum)

    signals_to_register = []
    if hasattr(signal, "SIGTERM"):
        signals_to_register.append(signal.SIGTERM)
    if hasattr(signal, "SIGHUP") and sys.platform != "win32":
        signals_to_register.append(signal.SIGHUP)
    if hasattr(signal, "SIGQUIT") and sys.platform != "win32":
        signals_to_register.append(signal.SIGQUIT)

    for sig in signals_to_register:
        try:
            signal.signal(sig, _posix_signal_handler)
        except (ValueError, OSError, AttributeError):
            pass


_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def lan_bind_is_allowed(host: str) -> bool:
    """A non-loopback bind needs console token auth, the same rule the app's lifespan enforces."""
    if str(host).strip().lower() in _LOOPBACK_HOSTS:
        return True
    from galgame2voice.security.auth import is_auth_disabled

    return not is_auth_disabled()


def print_lan_bind_needs_token(host: str) -> None:
    print(
        f"\n[无法启动] 你让服务监听 {host}，局域网里的其他设备都能访问它，但访问令牌没有开启，任何人都能控制这台电脑上的服务。\n"
        "      要在局域网使用：在程序文件夹的 .env 里加一行 GALGAME2VOICE_AUTH_DISABLED=0 后重新启动，"
        "网页会要求输入访问令牌，令牌保存在 data/.console_token。\n"
        "      只在本机使用：去掉 --host 参数即可。"
    )


def _on_console_control(ctrl_type: int) -> bool:
    """Save the replies still streaming before Windows ends the process."""
    if ctrl_type in _CONSOLE_EXIT_EVENTS:
        try:
            stop_active_turns(_CONSOLE_EXIT_SAVE_SECONDS)
        except Exception:
            pass
    # Not handled: the next handler (Python's Ctrl+C, then Windows) still runs.
    return False


def setup_console_close_handler():
    """Let a closed console window stop chat turns so their partial replies are saved."""
    global _CONSOLE_CTRL_HANDLER
    if sys.platform != "win32" or _CONSOLE_CTRL_HANDLER is not None:
        return
    import ctypes
    from ctypes import wintypes

    routine = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)(_on_console_control)
    if kernel32().SetConsoleCtrlHandler(routine, True):
        # Windows calls the routine from its own thread; keep it alive.
        _CONSOLE_CTRL_HANDLER = routine


def _resolve_project_root() -> Path:
    """Prefer a redirected settings root, otherwise ``PROJECT_ROOT``.

    When ``get_settings().project_root`` differs from the repository root
    captured at import, that configured directory (``GALGAME2VOICE_PROJECT_ROOT``
    or an explicit test redirect) owns runtime files. Tests that only
    monkeypatch ``run_server.PROJECT_ROOT`` keep using that patched global.
    """
    configured = getattr(get_settings(), "project_root", None)
    if configured is not None and Path(configured) != _DEFAULT_PROJECT_ROOT:
        return Path(configured)
    return Path(PROJECT_ROOT)


def cleanup_subprocesses():
    """
    Explicitly stops spawned subprocesses and cleans runtime tracking files.
    Ensures full process tree is terminated via Job Object or fallback tree kill.
    """
    global _SPAWNED_SOVITS_PROC, _WINDOWS_JOB_HANDLE
    proc, _SPAWNED_SOVITS_PROC = _SPAWNED_SOVITS_PROC, None
    # Enumerate descendants before terminating their parent. A PID file alone
    # never establishes ownership, and an exited Popen PID may already be reused.
    if proc is not None:
        try:
            if proc.poll() is None:
                terminate_process_tree(proc.pid)
                proc.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            pass
    if _WINDOWS_JOB_HANDLE:
        kernel32().CloseHandle(_WINDOWS_JOB_HANDLE)
        _WINDOWS_JOB_HANDLE = None
    # Another launcher may own these files. Preserve them while it is alive.
    root = _resolve_project_root()
    owner_file = root / "galgame2voice.pid"
    try:
        raw_pid = owner_file.read_text(encoding="utf-8").strip()
        if raw_pid.isdigit() and int(raw_pid) != os.getpid():
            import psutil
            if psutil.pid_exists(int(raw_pid)):
                return
    except FileNotFoundError:
        pass
    except (OSError, ImportError):
        return
    try:
        (root / "data" / "active_port.txt").unlink(missing_ok=True)
        (root / "galgame2voice.pid").unlink(missing_ok=True)
        get_engine_supervisor().clear_owned_process(project_root=root)
        (root / "data" / "desktop_instance.json").unlink(missing_ok=True)
    except Exception:
        pass


def _check_sovits_dir(p: Path) -> Path | None:
    """Checks if p or a nested directory inside p contains api_v2.py."""
    if not p.exists() or not p.is_dir():
        return None
    def _ready(d: Path) -> bool:
        return (d / "api_v2.py").is_file() and not missing_engine_parts(d)
    if _ready(p):
        return p
    # Check nested directory with same name or any subfolder containing api_v2.py
    nested_same = p / p.name
    if _ready(nested_same):
        return nested_same
    try:
        for sub in p.iterdir():
            if sub.is_dir():
                if _ready(sub):
                    return sub
                # Check 2 levels deep (e.g. outer / nested / api_v2.py)
                try:
                    for sub2 in sub.iterdir():
                        if sub2.is_dir() and _ready(sub2):
                            return sub2
                except (PermissionError, OSError):
                    pass
    except (PermissionError, OSError):
        pass
    return None


def find_gpt_sovits_directory() -> Path | None:
    """Probes candidate paths for local GPT-SoVITS installation (known path first)."""
    import glob

    candidates: list[Path] = []

    # 1. Explicit env overrides
    env_dir = os.environ.get("GPT_SOVITS_DIR")
    if env_dir:
        p = Path(env_dir.strip().strip("\"'"))
        if not p.is_absolute():
            p = PROJECT_ROOT / p
        candidates.append(p)
    # Legacy known-installation hints (kept as low-priority fallbacks only)
    for extra in (os.environ.get("GALGAME2VOICE_DATA_ROOT"),):
        if extra:
            candidates.append(Path(extra))

    # Fast cache lookup to avoid repeating disk searches on every run.
    # A redirected project_root owns the folder saved from Settings, so check it
    # before the install-tree copy; sibling and drive search stay on PROJECT_ROOT.
    # Strictly use utf-8-sig to strip any invisible Windows PowerShell UTF-8 BOM (\ufeff)
    install_root = Path(PROJECT_ROOT)
    configured_root = _resolve_project_root()
    hint_roots = (install_root,) if configured_root == install_root else (configured_root, install_root)
    for hint_root in hint_roots:
        cache_file = hint_root / "data" / "sovits_dir.txt"
        if cache_file.exists():
            try:
                cached_path = read_sovits_directory(hint_root)
                if cached_path is not None:
                    valid_cached = _check_sovits_dir(cached_path)
                    if valid_cached:
                        try:
                            raw_hint = read_sovits_directory_hint(cache_file)
                            if Path(raw_hint).is_absolute() and valid_cached.resolve().is_relative_to(hint_root.resolve().parent):
                                write_sovits_directory_hint(hint_root, valid_cached)
                        except Exception:
                            pass
                        return valid_cached
            except Exception:
                pass

    for p in candidates:
        valid_dir = _check_sovits_dir(p)
        if valid_dir:
            try:
                write_sovits_directory_hint(PROJECT_ROOT, valid_dir)
            except Exception:
                pass
            return valid_dir

    # 2. Sibling and local project folders
    local_candidates = [
        PROJECT_ROOT.parent / "GPT-SoVITS",
        PROJECT_ROOT / "GPT-SoVITS",
    ]
    try:
        for p in PROJECT_ROOT.parent.glob("GPT-SoVITS*"):
            local_candidates.append(p)
    except Exception:
        pass

    for p in local_candidates:
        valid_dir = _check_sovits_dir(p)
        if valid_dir:
            try:
                write_sovits_directory_hint(PROJECT_ROOT, valid_dir)
            except Exception:
                pass
            return valid_dir

    # 3. Generic drive patterns for other versions / drives (probe existing drives only)
    for drive in ("D", "E", "C", "F"):
        if not os.path.exists(f"{drive}:\\"):
            continue
        for p_str in glob.glob(rf"{drive}:\GPT-SoVITS*\GPT-SoVITS*"):
            p = Path(p_str)
            valid_dir = _check_sovits_dir(p)
            if valid_dir:
                try:
                    write_sovits_directory_hint(PROJECT_ROOT, valid_dir)
                except Exception:
                    pass
                return valid_dir
        for p_str in glob.glob(rf"{drive}:\GPT-SoVITS*"):
            p = Path(p_str)
            valid_dir = _check_sovits_dir(p)
            if valid_dir:
                try:
                    write_sovits_directory_hint(PROJECT_ROOT, valid_dir)
                except Exception:
                    pass
                return valid_dir

    return None

from scripts.sovits_launcher import (  # noqa: E402, F401
    _calibrate_precision_after_ready,
    _find_custom_voice_ref_audio,
    _probe_engine_identity,
    _probe_synth_peak,
    _spawn_sovits_process,
    _wait_for_sovits_port,
    build_gpt_sovits_env,
    calibrate_engine_precision,
    detect_gpu_capability,
    ensure_gpt_sovits_running,
    get_system_memory_status,
    get_system_ram_gb,
    run_hardware_diagnostics,
)
def reserve_available_socket(preferred_port: int = 8080, host: str = "127.0.0.1") -> socket.socket:
    """Bind and retain a listening socket until the server takes ownership."""
    candidates = [preferred_port, 8081, 8082, 8085, 8088, 8888, 18080, 28080]
    unique_candidates = list(dict.fromkeys(candidates))
    family = socket.AF_INET6 if ":" in host else socket.AF_INET

    for p in [*unique_candidates, 0]:
        listener = None
        try:
            listener = socket.socket(family, socket.SOCK_STREAM)
            # Windows SO_REUSEADDR can bind over an existing listener that
            # also enabled reuse, so it cannot establish availability.
            option = socket.SO_EXCLUSIVEADDRUSE if sys.platform == "win32" else socket.SO_REUSEADDR
            listener.setsockopt(socket.SOL_SOCKET, option, 1)
            listener.bind((host, p))
            listener.listen(2048)
            return listener
        except OSError:
            if listener is not None:
                listener.close()
            if p == 0:
                raise

    raise RuntimeError("Could not reserve a listening port")


def find_available_port(preferred_port: int = 8080, host: str = "127.0.0.1") -> int:
    """Compatibility helper: report a port without keeping it reserved."""
    with reserve_available_socket(preferred_port, host) as listener:
        return listener.getsockname()[1]


def auto_open_browser(port: int = 8080, host: str = "127.0.0.1"):
    """Background thread that waits for the HTTP service to answer, then launches the browser."""
    import http.client

    def _runner():
        probe_host, display_host = browser_hosts(host)
        url = f"http://{display_host}:{port}/"
        expected_app = get_settings().app_name
        deadline = time.monotonic() + 60.0
        # Fast local probe directly via raw loopback socket bypassing OS proxy delay
        while time.monotonic() < deadline:
            time.sleep(min(0.3, max(0.0, deadline - time.monotonic())))
            conn = None
            ready = False
            try:
                conn = http.client.HTTPConnection(probe_host, port, timeout=0.2)
                conn.request("GET", "/api/health")
                resp = conn.getresponse()
                if resp.status == 200:
                    health = json.loads(resp.read(4096))
                    ready = isinstance(health, dict) and health.get("app") == expected_app and health.get("status") == "ok"
            except (OSError, ValueError, http.client.HTTPException):
                pass
            finally:
                if conn is not None:
                    conn.close()
            if ready:
                try:
                    if not webbrowser.open(url):
                        print(f"[提示] 未能自动打开浏览器，请手动访问：{url}")
                except Exception:
                    print(f"[提示] 未能自动打开浏览器，请手动访问：{url}")
                return
        print(f"[提示] 页面尚未确认就绪，请查看启动窗口；服务就绪后可手动访问：{url}")

    t = threading.Thread(target=_runner, daemon=True, name="browser-launcher")
    t.start()



def sync_runtime_address(*, host: str | None = None, port: int | None = None) -> None:
    """Synchronize runtime host/port across all environment aliases and clear Settings cache.

    Pydantic Settings configures AliasChoices("GALGAME2VOICE_HOST", "HOST", "GALGAME_HOST")
    and AliasChoices("GALGAME2VOICE_PORT", "PORT", "GALGAME_PORT"). To guarantee that
    all Settings consumers and lifespan security guards reflect the actual binding,
    every alias must be set and the lru_cache cleared.
    """
    if host is not None:
        canonical_host = str(host).strip()
        os.environ["GALGAME2VOICE_HOST"] = canonical_host
        os.environ["HOST"] = canonical_host
        os.environ["GALGAME_HOST"] = canonical_host
    if port is not None:
        canonical_port = str(port).strip()
        os.environ["GALGAME2VOICE_PORT"] = canonical_port
        os.environ["PORT"] = canonical_port
        os.environ["GALGAME_PORT"] = canonical_port
    try:
        from galgame2voice.config import get_settings
        get_settings.cache_clear()
    except Exception:
        pass


def _first_env_value(names: tuple[str, ...]) -> str | None:
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return None


def _dotenv_setting(field: str) -> Any:
    """Read host/port the way Settings does, from its own .env source.

    Settings would pick these up too, but the launcher syncs its own CLI defaults
    into the environment before Settings runs, so without this the documented
    GALGAME2VOICE_HOST/PORT lines in .env were silently replaced by 127.0.0.1:8080.
    Only consulted when no environment variable sets the value.
    """
    try:
        from galgame2voice.config import Settings

        return getattr(Settings(), field)
    except Exception:
        return None


class _ChineseHelpFormatter(argparse.HelpFormatter):
    """Chinese headings and defaults; argparse's own strings stay English otherwise."""

    def add_usage(self, usage, actions, groups, prefix=None):
        return super().add_usage(usage, actions, groups, prefix="用法：")

    def _get_help_string(self, action):
        help_text = action.help or ""
        if action.default not in (None, False, argparse.SUPPRESS) and "%(default)" not in help_text:
            help_text += "（默认：%(default)s）"
        return help_text


class _LauncherArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(2, f"[错误] 启动参数有误：{message}\n      运行时加上 --help 可以查看所有参数。\n")


def _port_number(value: str) -> int:
    """argparse type for --port: a whole number within the TCP range."""
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"端口应是 0-65535 之间的整数，收到的是「{value}」") from None
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"端口应在 0-65535 之间，收到的是 {port}")
    return port


def parse_args(args: list[str] | None = None) -> argparse.Namespace:
    """Parses CLI flags for the Galgame2Voice server launcher."""
    parser = _LauncherArgumentParser(
        description="Galgame2Voice 启动器：启动本机服务，并按需拉起 GPT-SoVITS 语音引擎、打开浏览器。",
        formatter_class=_ChineseHelpFormatter,
        add_help=False,
    )
    parser._optionals.title = "参数"
    parser.add_argument("-h", "--help", action="help", help="显示这份帮助并退出")
    port_names = ("GALGAME2VOICE_PORT", "PORT", "GALGAME_PORT")
    host_names = ("GALGAME2VOICE_HOST", "HOST", "GALGAME_HOST")
    env_port = 8080
    env_port_str = _first_env_value(port_names) or str(_dotenv_setting("port") or "")
    if env_port_str:
        try:
            env_port = _port_number(env_port_str)
        except argparse.ArgumentTypeError:
            # An out-of-range environment value would crash bind() later; keep the default.
            pass
    env_host = _first_env_value(host_names) or _dotenv_setting("host") or "127.0.0.1"
    env_no_browser = os.environ.get("GALGAME_NO_BROWSER", "").lower() in ("1", "true", "yes")

    parser.add_argument(
        "--host",
        type=str,
        default=env_host,
        help="监听地址。改成 127.0.0.1 以外的地址（如 0.0.0.0）时，必须先在 .env 里设置 GALGAME2VOICE_AUTH_DISABLED=0 开启访问令牌",
    )
    parser.add_argument(
        "--port",
        type=_port_number,
        default=env_port,
        help="网页端口，被占用时会自动换一个可用端口",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        default=env_no_browser,
        help="启动后不自动打开浏览器（也可设置环境变量 GALGAME_NO_BROWSER=1）",
    )
    parser.add_argument(
        "--no-engine",
        action="store_true",
        help="不查找、不启动本机的 GPT-SoVITS 语音引擎，稍后可在网页里配置",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="只检查运行环境和硬件，打印结果后退出（通过返回 0，有致命问题返回 1）",
    )
    parser.add_argument(
        "--precision",
        choices=["fp16", "fp32", "cpu", "auto"],
        default=None,
        help="语音推理精度：fp16（半精度，显存占用小）、fp32（全精度）、cpu（只用 CPU，最稳但慢）或 auto（自动选择）",
    )
    parser.add_argument(
        "--fp16",
        action="store_true",
        default=False,
        help="使用半精度推理，同 --precision fp16",
    )
    parser.add_argument(
        "--fp32",
        action="store_true",
        default=False,
        help="使用全精度推理，同 --precision fp32",
    )
    parser.add_argument(
        "--cpu",
        action="store_true",
        default=False,
        help="只用 CPU 推理，不占显卡显存，可避免显存不足和显卡驱动崩溃，同 --precision cpu",
    )
    parser.add_argument(
        "--profile",
        action="store_true",
        default=False,
        help="开启延迟分析，在日志里显示每轮对话各阶段的耗时（首字、首句、语音合成等）",
    )
    return parser.parse_args(args)


def main(args: list[str] | None = None):
    init_launcher_runtime(create_dirs=False)
    parsed = parse_args(args)
    if not parsed.check_only and not getattr(sys, "frozen", False):
        require_settings()  # an invalid setting stops here with its Chinese message, not as a crash
        root = _resolve_project_root()
        from scripts.desktop_entry import single_instance_guard

        with single_instance_guard(root, no_browser=parsed.no_browser, instance_mod=desktop_instance) as acquired:
            if not acquired:
                sys.exit(0)
            return _run_main(parsed)
    return _run_main(parsed)


def _run_main(parsed: argparse.Namespace):
    # Immediately synchronize the requested host/port across all environment aliases
    # and clear any early-cached Settings before any diagnostic or engine setup runs.
    sync_runtime_address(host=parsed.host, port=parsed.port)
    sync_runtime_precision(
        fp16=getattr(parsed, "fp16", False),
        fp32=getattr(parsed, "fp32", False),
        cpu=getattr(parsed, "cpu", False),
        precision=getattr(parsed, "precision", None),
    )

    if getattr(parsed, "profile", False):
        os.environ["GALGAME2VOICE_PROFILE"] = "1"
        print("[性能追踪] 已启用 --profile 实时延迟瀑布图分析模式 (GALGAME2VOICE_PROFILE=1)")

    # Step 0: Pre-Flight Environment & Hardware Diagnostics
    if not check_python_environment():
        if parsed.check_only:
            print("\n[巡检失败] Python 运行环境或核心运行库校验未通过。")
        sys.exit(1)
    require_settings()

    try:
        run_hardware_diagnostics()
    except Exception as e:
        print(f"\n[错误] 硬件巡检诊断异常: {e}")
        sys.exit(1)

    if parsed.check_only:
        print("[巡检通过] 所有前置依赖与硬件诊断均已就绪，系统运行状态正常。")
        sys.exit(0)

    if not lan_bind_is_allowed(parsed.host):
        print_lan_bind_needs_token(parsed.host)
        sys.exit(2)

    if getattr(sys, "frozen", False) and parsed.port != 0 and is_port_in_use(parsed.port):
        import http.client

        conn = None
        other_running = False
        try:
            conn = http.client.HTTPConnection("127.0.0.1", parsed.port, timeout=1.5)
            conn.request("GET", "/api/health")
            resp = conn.getresponse()
            if resp.status == 200:
                health = json.loads(resp.read(4096))
                other_running = isinstance(health, dict) and health.get("app") == "galgame2voice"
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            if conn is not None:
                conn.close()
        if other_running:
            print(
                f"[提示] 端口 {parsed.port} 上已经有另一个 Galgame2Voice 在运行（多半是旧版本，或另一个文件夹里的程序）。"
            )
            print("请先关掉它的黑色启动窗口，再重新双击这个文件夹里的「启动.bat」。")
            print("两个同时开着时，这个会换到别的端口，浏览器里的本地记录和录音会看不到。")
            sys.exit(1)

    ensure_runtime_directories()
    setup_windows_job_object()
    setup_signal_handlers()
    setup_console_close_handler()
    disable_console_quick_edit()
    atexit.register(cleanup_subprocesses)

    listener = None
    try:
        # Step 1: GPT-SoVITS
        if getattr(parsed, "no_engine", False):
            print("[1/2] 已跳过语音引擎自动启动；可在网页中完成首次配置。")
        else:
            ensure_gpt_sovits_running(
                fp16=getattr(parsed, "fp16", False),
                fp32=getattr(parsed, "fp32", False),
                cpu=getattr(parsed, "cpu", False),
                precision=getattr(parsed, "precision", None),
            )

        # Step 2: Determine & Probe Port
        preferred_port = parsed.port
        bind_host = parsed.host
        listener = reserve_available_socket(preferred_port, host=bind_host)
        active_port = listener.getsockname()[1]
        if preferred_port != 0 and active_port != preferred_port:
            print(f"[提示] 默认端口 {preferred_port} 无法绑定 (可能被系统代理或其他程序占用)，已自动切换至可用端口: {active_port}")

        # Synchronize active port and host across all aliases and clear Settings cache
        sync_runtime_address(host=bind_host, port=active_port)
        runtime_root = _resolve_project_root()
        try:
            (runtime_root / "data").mkdir(parents=True, exist_ok=True)
            (runtime_root / "data" / "active_port.txt").write_text(str(active_port), encoding="utf-8")
            (runtime_root / "galgame2voice.pid").write_text(str(os.getpid()), encoding="utf-8")
        except Exception:
            pass

        try:
            desktop_instance.write_instance_address(runtime_root, bind_host, active_port)
        except OSError:
            pass

        # Step 3: Auto Open Browser
        _, display_host = browser_hosts(bind_host)
        print(f"[2/2] 正在启动 Galgame2Voice 伴侣服务 ({bind_host}:{active_port})...")
        if not parsed.no_browser:
            auto_open_browser(active_port, host=bind_host)
            print(f"      [OK] 浏览器将在后台探测到 /api/health 返回 200 后自动打开: http://{display_host}:{active_port}/")
        else:
            print(f"      [提示] 已开启 --no-browser，跳过自动打开浏览器。访问地址: http://{display_host}:{active_port}/")
        lan_list = lan_urls(bind_host, active_port)
        if lan_list:
            from galgame2voice.security.auth import ENV_TOKEN_VAR, get_env_console_token

            token_hint = (
                f"{ENV_TOKEN_VAR} 里设置的访问令牌"
                if get_env_console_token()
                else f"data{os.sep}.console_token 里的访问令牌"
            )
            for lan_url in lan_list:
                print(f"      手机/平板在同一 Wi-Fi 下打开 {lan_url} （首次需要输入 {token_hint}）")
        print("      关闭此窗口即可退出并释放资源。")
        try:
            import uvicorn
            config = uvicorn.Config("galgame2voice.main:app", host=bind_host, port=active_port, log_level="info")
            server = uvicorn.Server(config)
            server.run(sockets=[listener])
            if not server.started:
                raise SystemExit(3)
        except KeyboardInterrupt:
            print("\n[提示] 服务已正常停止，正在释放资源...")
        except StoppedBySignal:
            print("\n[提示] 收到停止信号，服务已正常停止，正在释放资源...")
            raise
        except SystemExit as exc:
            if exc.code not in (None, 0):
                if hint := low_disk_hint(runtime_root):
                    print(f"\n[启动失败] {hint}")
                else:
                    print("\n[启动失败] 本机服务未能就绪。请确认解压目录可写，并查看 logs 中的错误日志；若提示数据库损坏，请先保留 data 文件夹，再从备份恢复。")
                    if getattr(sys, "frozen", False):
                        print("可双击「数据恢复.bat」选择经过校验的数据库备份，恢复前会另存原文件。")
                raise
            print("\n[提示] 服务已正常停止，正在释放资源...")
        except Exception as e:
            print(f"\n[错误] 服务运行异常: {e}")
            sys.exit(1)
    finally:
        if listener is not None:
            listener.close()
        cleanup_subprocesses()
    sys.exit(0)


if __name__ == "__main__":
    main()

