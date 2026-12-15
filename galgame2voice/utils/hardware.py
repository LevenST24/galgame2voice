"""
Hardware Detection & Telemetry Utilities for galgame2voice.
Provides robust GPU capability detection by NVIDIA vendor-name matching,
and cross-platform host system memory status telemetry.
"""

import os
import signal
import subprocess
from subprocess import SubprocessError, TimeoutExpired
import sys
import threading
from pathlib import Path  # noqa: F401
from galgame2voice.utils.memory_probe import (  # noqa: F401
    _detect_darwin_memory,
    _detect_host_memory_status,
    _detect_linux_proc_meminfo,
    _detect_psutil_memory,
    _detect_windows_memory,
    _resolve_cgroup_paths,
    get_cgroup_memory_available_gb,
    get_system_memory_status,
)

BYTES_PER_KB: int = 1024
BYTES_PER_MB: int = 1024 * 1024
BYTES_PER_GB: int = 1024 ** 3
DEFAULT_SUBPROCESS_TIMEOUT: float = 2.0


def _terminate_probe_tree(proc: subprocess.Popen[bytes]) -> None:
    """Terminates a timed-out probe process and any descendant processes holding its pipes."""
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=3.0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, SubprocessError):
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass

    try:
        proc.kill()
    except OSError:
        pass

    try:
        proc.wait(timeout=1.0)
    except (OSError, SubprocessError):
        pass


def _exec_command_output(cmd: list[str], timeout: float = DEFAULT_SUBPROCESS_TIMEOUT) -> str | None:
    """Safely executes a system command with process-tree cleanup and bounded pipe reads."""
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            start_new_session=(sys.platform != "win32"),
        )
        stdout_pipe = proc.stdout
        chunks: list[bytes] = []

        def _drain() -> None:
            try:
                with stdout_pipe:
                    chunks.append(stdout_pipe.read())
            except (OSError, ValueError):
                pass

        reader = threading.Thread(target=_drain, daemon=True)
        reader.start()

        try:
            proc.wait(timeout=timeout)
        except TimeoutExpired:
            _terminate_probe_tree(proc)
            reader.join(timeout=0.5)
            return None

        reader.join(timeout=1.0)
        if reader.is_alive() or proc.returncode != 0 or not chunks or not chunks[0]:
            return None
        return chunks[0].decode("utf-8")
    except (SubprocessError, OSError, UnicodeDecodeError):
        return None


def _loaded_torch():
    """Return only a completed framework import; a metric read must not wait for it."""
    module = sys.modules.get("torch")
    if module is None or getattr(getattr(module, "__spec__", None), "_initializing", False) is True:
        return None
    return module


def _detect_torch_gpus() -> list[str]:
    """Detects GPU names via PyTorch CUDA interface if available."""
    try:
        import torch
        if torch.cuda.is_available():
            count = torch.cuda.device_count()
            names = []
            for i in range(count):
                try:
                    name = torch.cuda.get_device_name(i)
                    if name:
                        names.append(name)
                except Exception:
                    pass
            return names
    except Exception:
        pass
    return []


def _clean_output_lines(output: str | None) -> list[str]:
    """Splits command output into stripped non-empty lines."""
    if not output:
        return []
    return [line.strip() for line in output.splitlines() if line.strip()]


def _detect_nvidia_smi_gpus() -> list[str]:
    """Detects GPU names using nvidia-smi tool output."""
    out = _exec_command_output(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"])
    return _clean_output_lines(out)


def _detect_windows_gpus() -> list[str]:
    """Detects GPU names via Windows WMI or PowerShell CIM commands."""
    out = _exec_command_output(["wmic", "path", "win32_VideoController", "get", "name"])
    if out:
        names = [
            line.strip() for line in out.splitlines()
            if line.strip() and line.strip().lower() != "name"
        ]
        if names:
            return names

    out = _exec_command_output(
        ["powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_VideoController).Name"],
        timeout=3.0,
    )
    return _clean_output_lines(out)


def _detect_linux_lspci_gpus() -> list[str]:
    """Detects GPU names via Linux lspci tool output."""
    out = _exec_command_output(["lspci"])
    if out:
        vga_lines = [line.strip() for line in out.splitlines() if any(k in line.lower() for k in ["vga", "3d controller", "display"])]
        if vga_lines:
            names = []
            for line in vga_lines:
                parts = line.split(":")
                names.append(parts[-1].strip() if len(parts) >= 3 else line)
            return names
    return []


def _get_all_detected_gpu_names(*, allow_torch_import: bool = True) -> list[str]:
    """
    Reuse loaded CUDA metadata; otherwise prefer native inventory before importing
    PyTorch. A status poll must not initialize a large framework unnecessarily.
    """
    torch_loaded = _loaded_torch() is not None
    if torch_loaded:
        torch_names = _detect_torch_gpus()
        if torch_names:
            return torch_names

    # Native tools are bounded and do not allocate a PyTorch CUDA context.
    smi_names = _detect_nvidia_smi_gpus()
    if smi_names:
        return smi_names

    # Windows WMI / CIM query
    if sys.platform == "win32":
        win_names = _detect_windows_gpus()
        if win_names:
            return win_names

    # Linux lspci query
    if sys.platform.startswith("linux"):
        linux_names = _detect_linux_lspci_gpus()
        if linux_names:
            return linux_names

    return _detect_torch_gpus() if allow_torch_import and not torch_loaded else []


def detect_gpu_capability(*, allow_torch_import: bool = True) -> tuple[bool, str, int | None]:
    """
    Detects GPU compute availability and primary device metadata.
    Returns: (gpu_available, gpu_name, device_count)
    - gpu_available: True if a CUDA-compatible or NVIDIA accelerator is detected.
    - gpu_name: Name of the primary graphics device or 'N/A' if none found.
    - device_count: Number of detected discrete compute units (or None if unverified).
    Set allow_torch_import=False for diagnostics: native inventory and a fully
    loaded framework may be reused, but a status read never initializes one.
    """
    gpu_names = _get_all_detected_gpu_names(allow_torch_import=allow_torch_import)
    if not gpu_names:
        return False, "N/A", None

    nvidia_names = [
        n for n in gpu_names
        if any(k in n.lower() for k in ["nvidia", "geforce", "rtx", "gtx", "quadro", "tesla"])
    ]
    if nvidia_names:
        return True, nvidia_names[0], len(nvidia_names)

    return False, gpu_names[0], len(gpu_names)


def release_system_memory() -> None:
    """
    Explicitly invokes Python garbage collection and safely clears PyTorch
    cached memory allocations (CUDA / MPS) if PyTorch is loaded.
    Prevents resident memory accumulation during model swaps on constrained hosts (e.g. 16GB RAM).
    """
    import gc
    gc.collect()
    torch = _loaded_torch()
    if torch is not None:
        try:
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
            if hasattr(torch, "mps") and hasattr(torch.mps, "empty_cache"):
                torch.mps.empty_cache()
        except Exception:
            pass


def get_gpu_vram_status() -> tuple[float | None, float | None]:
    """
    Returns (total_vram_gb, free_vram_gb) of primary NVIDIA GPU if available, else (None, None).
    Queries nvidia-smi first, then reuses an already loaded PyTorch CUDA interface.
    Never cold-imports the training framework just to check a remote engine's resources.
    Not cheap: the nvidia-smi branch spawns a blocking subprocess (up to
    DEFAULT_SUBPROCESS_TIMEOUT seconds) and nothing is cached, so every call stalls the
    calling thread — cache it or run it via asyncio.to_thread before calling from the loop.
    """
    out = _exec_command_output(
        ["nvidia-smi", "--query-gpu=memory.total,memory.free", "--format=csv,noheader,nounits"],
        timeout=DEFAULT_SUBPROCESS_TIMEOUT,
    )
    if out:
        try:
            first_line = out.strip().splitlines()[0]
            parts = [float(x.strip()) for x in first_line.split(",")]
            if len(parts) >= 2:
                return round(parts[0] / BYTES_PER_KB, 2), round(parts[1] / BYTES_PER_KB, 2)
        except (ValueError, IndexError):
            pass

    torch = _loaded_torch()
    try:
        if torch is None:
            return None, None
        if torch.cuda.is_available():
            props = torch.cuda.get_device_properties(0)
            total_gb = round(props.total_memory / BYTES_PER_GB, 2)
            free_bytes, _ = torch.cuda.mem_get_info(0)
            return total_gb, round(free_bytes / BYTES_PER_GB, 2)
    except Exception:
        pass

    return None, None

