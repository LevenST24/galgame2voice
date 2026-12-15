"""Process, Windows Job Object, port, and environment helpers for GPT-SoVITS engine supervision."""

import os
from pathlib import Path
import signal
import socket
import tempfile
import time

from galgame2voice.utils.windows_runtime import kernel32


def setup_windows_job_object():
    """Creates a Windows Job Object configured with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE."""
    from galgame2voice.services.engine_supervisor import _host

    runtime_host = _host()
    if runtime_host.sys.platform != "win32":
        return None
    existing = getattr(runtime_host, "_WINDOWS_JOB_HANDLE", None)
    if existing:
        return existing
    try:
        import ctypes
        from ctypes import wintypes

        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
        JobObjectExtendedLimitInformation = 9

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
                ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_ulonglong),
                ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong),
                ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong),
                ("OtherTransferCount", ctypes.c_ulonglong),
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryLimit", ctypes.c_size_t),
                ("PeakJobMemoryLimit", ctypes.c_size_t),
            ]

        api = kernel32()
        h_job = api.CreateJobObjectW(None, None)
        if not h_job:
            return None

        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE

        res = api.SetInformationJobObject(
            h_job,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not res:
            api.CloseHandle(h_job)
            return None

        runtime_host._WINDOWS_JOB_HANDLE = h_job
        return h_job
    except Exception:
        return None


def assign_process_to_job(proc) -> bool:
    """Assigns a spawned child process to the Windows Job Object."""
    from galgame2voice.services.engine_supervisor import _host

    runtime_host = _host()
    job_handle = getattr(runtime_host, "_WINDOWS_JOB_HANDLE", None)
    if runtime_host.sys.platform != "win32" or not job_handle:
        return False
    try:
        if hasattr(proc, "_handle") and proc._handle:
            return bool(kernel32().AssignProcessToJobObject(job_handle, int(proc._handle)))
    except Exception:
        pass
    return False


def terminate_process_tree(pid: int, timeout: float = 2.0) -> None:
    """Robustly terminates a process and all of its recursive child processes."""
    from galgame2voice.services.engine_supervisor import _host

    if not pid or pid <= 1 or pid == os.getpid():
        return

    runtime_host = _host()
    host_sys = runtime_host.sys
    host_subprocess = runtime_host.subprocess

    psutil_success = False
    still_alive = False
    try:
        import psutil

        try:
            parent = psutil.Process(pid)
            children = parent.children(recursive=True)
            for child in children:
                try:
                    child.terminate()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            parent.terminate()

            _, alive = psutil.wait_procs(children + [parent], timeout=timeout)
            for p in alive:
                try:
                    p.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            if alive:
                _, still_alive_procs = psutil.wait_procs(alive, timeout=0.5)
                if still_alive_procs:
                    still_alive = True
            psutil_success = not still_alive
        except psutil.NoSuchProcess:
            psutil_success = True
        except (psutil.AccessDenied, Exception):
            psutil_success = False
    except Exception:
        psutil_success = False

    if not psutil_success or still_alive:
        if host_sys.platform == "win32":
            try:
                host_subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=host_subprocess.DEVNULL,
                    stderr=host_subprocess.DEVNULL,
                    timeout=3.0,
                    check=False,
                )
            except Exception:
                pass
        else:
            try:
                host_subprocess.run(
                    ["pkill", "-TERM", "-P", str(pid)],
                    stdout=host_subprocess.DEVNULL,
                    stderr=host_subprocess.DEVNULL,
                    timeout=1.0,
                    check=False,
                )
            except Exception:
                pass

            sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
            try:
                getpgid = getattr(os, "getpgid", None)
                getpgrp = getattr(os, "getpgrp", None)
                killpg = getattr(os, "killpg", None)
                if getpgid is not None and getpgrp is not None and killpg is not None:
                    pgid = getpgid(pid)
                    if pgid != getpgrp() and pgid > 1:
                        killpg(pgid, signal.SIGTERM)
                        time.sleep(0.1)
                        killpg(pgid, sigkill)
            except Exception:
                pass

            try:
                os.kill(pid, signal.SIGTERM)
                time.sleep(0.1)
                os.kill(pid, sigkill)
            except (OSError, ProcessLookupError):
                pass


def is_port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    """Checks if a TCP port is open and listening across IPv4 and IPv6."""
    from galgame2voice.services.engine_supervisor import _host

    host_socket = _host().socket
    try:
        infos = host_socket.getaddrinfo(
            host,
            port,
            family=host_socket.AF_UNSPEC,
            type=host_socket.SOCK_STREAM,
        )
    except (socket.gaierror, OSError):
        return False

    for family, socktype, proto, _, sockaddr in infos:
        try:
            with host_socket.socket(family, socktype, proto) as s:
                s.settimeout(0.5)
                if s.connect_ex(sockaddr) == 0:
                    return True
        except OSError:
            continue
    return False


def build_gpt_sovits_env(
    sovits_dir: Path,
    is_half: bool = False,
    *,
    project_root: Path | None = None,
) -> dict[str, str]:
    """Constructs an isolated process environment for GPT-SoVITS."""
    from galgame2voice.services.engine_supervisor import _host, _resolve_project_root

    root = _resolve_project_root(project_root)
    env = os.environ.copy()
    env["is_half"] = "True" if is_half else "False"

    runtime_scripts = (
        (sovits_dir / "runtime" / "Scripts")
        if _host().sys.platform == "win32"
        else (sovits_dir / "runtime" / "bin")
    )
    env["PATH"] = os.pathsep.join(
        [str(sovits_dir / "runtime"), str(runtime_scripts), env.get("PATH", "")]
    )
    env["no_proxy"] = "localhost, 127.0.0.1, ::1"
    env["NO_PROXY"] = "localhost, 127.0.0.1, ::1"
    env["all_proxy"] = ""
    env["ALL_PROXY"] = ""

    cache_dir = root / "data" / "engine_cache" / "numba"
    cache_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=cache_dir):
        pass
    env["NUMBA_CACHE_DIR"] = str(cache_dir)

    sovits_temp = cache_dir.parent / "temp"
    sovits_temp.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=sovits_temp):
        pass
    for name in ("TEMP", "TMP", "TMPDIR"):
        env[name] = str(sovits_temp)

    return env
