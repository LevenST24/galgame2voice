"""Reading this computer's graphics card and memory without hanging or guessing."""

from pathlib import Path
import sys
import time
from types import SimpleNamespace

import psutil
import pytest

from galgame2voice.utils import hardware

GB = 1024 ** 3


def torch(available=True):
    return SimpleNamespace(cuda=SimpleNamespace(
        is_available=lambda: available, device_count=lambda: 2, get_device_name=lambda index: "NVIDIA RTX 4080",
        get_device_properties=lambda index: SimpleNamespace(total_memory=8 * GB),
        mem_get_info=lambda index: (2 * GB, 8 * GB), empty_cache=lambda: None))


@pytest.mark.parametrize("platform, answers, loaded, expected", [
    ("win32", {"nvidia-smi": "GeForce GTX 1080\n"}, None, (True, "GeForce GTX 1080", 1)),
    ("win32", {"nvidia-smi": "GeForce GTX 1080\n"}, torch(False), (True, "GeForce GTX 1080", 1)),
    ("win32", {"nvidia-smi": "GeForce GTX 1080\n"}, torch(), (True, "NVIDIA RTX 4080", 2)),
    ("win32", {"wmic": "Name\nIntel(R) UHD\n\nNVIDIA GeForce RTX 3060\n"}, None, (True, "NVIDIA GeForce RTX 3060", 1)),
    ("win32", {"powershell": "AMD Radeon 780M\n"}, None, (False, "AMD Radeon 780M", 1)),
    ("linux", {"lspci": "01:00.0 VGA compatible controller: NVIDIA Corporation AD104\n"}, None,
     (True, "NVIDIA Corporation AD104", 1)),
    ("linux", {}, None, (False, "N/A", None)),
])
def test_graphics_card_is_named_without_loading_a_framework(monkeypatch, platform, answers, loaded, expected):
    monkeypatch.setattr(hardware.sys, "platform", platform)
    monkeypatch.setattr(hardware, "_exec_command_output", lambda command, **_: answers.get(command[0]))
    monkeypatch.delitem(sys.modules, "torch", raising=False)
    if loaded:
        monkeypatch.setitem(sys.modules, "torch", loaded)
    assert hardware.detect_gpu_capability(allow_torch_import=False) == expected
    assert ("torch" in sys.modules) == bool(loaded)


@pytest.mark.parametrize("answer, loaded, expected", [
    ("8192,2048\n", torch(), (8.0, 2.0)), (None, torch(), (8.0, 2.0)), ("broken", None, (None, None)),
    (None, torch(False), (None, None)),
])
def test_free_graphics_memory(monkeypatch, answer, loaded, expected):
    monkeypatch.setattr(hardware, "_exec_command_output", lambda *_args, **_kwargs: answer)
    monkeypatch.setitem(sys.modules, "torch", loaded)
    assert hardware.get_gpu_vram_status() == expected
    hardware.release_system_memory()


@pytest.mark.real_hardware_probe
@pytest.mark.parametrize("meminfo, expected", [
    ("MemTotal: 16384000 kB\nMemFree: 4096000 kB\nMemAvailable: 8192000 kB\n", (15.62, 7.81)),
    ("MemTotal: 16384000 kB\nMemFree: 2000000 kB\nBuffers: 1000000 kB\nCached: 3000000 kB\nbad line\n", (15.62, 5.72)),
    ("MemTotal: 16384000 kB\nMemFree: 2097152 kB\n", (15.62, 2.0)),
    ("", None),
])
def test_linux_memory(monkeypatch, tmp_path, meminfo, expected):
    (tmp_path / "meminfo").write_text(meminfo, encoding="utf-8")
    monkeypatch.setattr(hardware.sys, "platform", "linux")
    monkeypatch.setattr(hardware, "open", lambda *_args, **mode: open(tmp_path / "meminfo", **mode), raising=False)
    monkeypatch.setenv("GALGAME2VOICE_CGROUP_ROOT", str(tmp_path / "none"))
    measured = hardware.get_system_memory_status()
    assert measured == expected if expected else measured[0] == round(psutil.virtual_memory().total / GB, 2)


@pytest.mark.parametrize("files, slice_line, free", [
    ({"memory.max": 2 * GB, "memory.current": GB}, None, 1.0),
    ({"memory.max": "max", "memory.current": GB}, None, 12.0),
    ({"memory/memory.limit_in_bytes": 3 * GB, "memory/memory.usage_in_bytes": GB}, None, 2.0),
    ({"memory/memory.limit_in_bytes": 1 << 62, "memory/memory.usage_in_bytes": GB}, None, 12.0),
    ({"memory.max": "max", "pod/memory.max": 2 * GB, "pod/memory.current": GB}, "0::/pod", 1.0),
    ({"memory/pod/memory.limit_in_bytes": 2 * GB, "memory/pod/memory.usage_in_bytes": GB}, "5:cpu,memory:/pod", 1.0),
])
def test_container_memory_limit_caps_the_free_memory(monkeypatch, tmp_path, files, slice_line, free):
    for name, value in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(f"{value}\n", encoding="utf-8")
    (tmp_path / "self").write_text(slice_line or "", encoding="utf-8")
    monkeypatch.setattr(hardware, "Path", lambda path: tmp_path / "self" if path == "/proc/self/cgroup" else Path(path))
    monkeypatch.setenv("GALGAME2VOICE_CGROUP_ROOT", str(tmp_path))
    assert hardware.get_system_memory_status() == (16.0, free)


@pytest.mark.requires_piped_subprocess
@pytest.mark.real_hardware_probe
@pytest.mark.parametrize("code, expected", [
    ("print('NVIDIA')", "NVIDIA"), ("print('x'); raise SystemExit(2)", None), ("pass", None),
    ("import sys; sys.stdout.buffer.write(bytes([255, 254]))", None),
])
def test_only_a_clean_answer_of_a_probe_counts(code, expected):
    output = hardware._exec_command_output([sys.executable, "-S", "-c", code], timeout=30)
    assert (output and output.strip()) == expected
    assert hardware._exec_command_output(["no-such-gpu-tool"]) is None


@pytest.mark.requires_piped_subprocess
@pytest.mark.requires_process_termination
@pytest.mark.real_hardware_probe
def test_hanging_probe_is_ended_with_everything_it_started(tmp_path):
    pid_file = tmp_path / "child.pid"
    code = ("import pathlib, subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-S', '-c', 'import time; time.sleep(60)'], close_fds=False)\n"
            "pathlib.Path(sys.argv[1]).write_text(str(child.pid), encoding='utf-8')\ntime.sleep(60)\n")
    started = time.monotonic()
    assert hardware._exec_command_output([sys.executable, "-S", "-c", code, str(pid_file)], timeout=4) is None
    assert time.monotonic() - started < 30
    pid = int(pid_file.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 5
    while psutil.pid_exists(pid) and psutil.Process(pid).status() != "zombie" and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not psutil.pid_exists(pid) or psutil.Process(pid).status() == "zombie"
