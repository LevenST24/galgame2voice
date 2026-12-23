"""Starting, watching, stopping and explaining the voice engine this program runs."""

import asyncio
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import psutil
import pytest

from galgame2voice.config import get_settings
from galgame2voice.services import engine_recovery, engine_state, engine_supervisor, gpt_sovits_client
from galgame2voice.services.engine_runtime import EngineLaunch, prepare_engine_entrypoint, write_engine_guard
from galgame2voice.services.sovits_endpoint import parse_sovits_endpoint
from galgame2voice.utils.windows_runtime import kernel32
from tests.voice_support import ENGINE_URL, Engine, api, engine_client, make_engine_folder, use_project_root

REMOTE_URL = "http://10.0.0.8:9880"


@pytest.fixture
def host(tmp_path, monkeypatch):
    """The engine supervisor without a launcher, with nothing started yet."""
    use_project_root(monkeypatch, tmp_path)
    for name in ("GALGAME2VOICE_GPT_SOVITS_BASE_URL", "GPT_SOVITS_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    for name in ("_RUNTIME_HOST", "_SPAWNED_SOVITS_PROC", "_SPAWNED_SOVITS_LAUNCH", "_SPAWNED_SOVITS_STARTED_AT",
                 "_READY_SOVITS_LAUNCH", "_WINDOWS_JOB_HANDLE"):
        monkeypatch.setattr(engine_supervisor, name, None)
    return engine_supervisor


@pytest.fixture
async def engine(monkeypatch):
    """A stand-in engine that every connection of this program reaches."""
    engine = Engine()
    client = engine_client(engine)
    transport = client._client._transport
    real_client = httpx.AsyncClient
    monkeypatch.setattr(gpt_sovits_client, "_global_gpt_sovits_client", client)
    monkeypatch.setattr(engine_state.httpx, "AsyncClient", lambda **options: real_client(
        **{"transport": transport, **{key: value for key, value in options.items() if key != "limits"}}))
    yield engine
    await client.aclose()


def own_engine(host, tmp_path, exited=None, **launch):
    process = MagicMock(pid=4242)
    process.poll.return_value = exited
    options = {"device": "cuda", "is_half": True, "started_at": time.monotonic(), **launch}
    host._SPAWNED_SOVITS_PROC = process
    host._SPAWNED_SOVITS_LAUNCH = EngineLaunch(process, "127.0.0.1", 9880, **options)
    (tmp_path / "gptsovits.pid").write_text("4242", encoding="utf-8")
    return process


async def status():
    async with api() as http:
        return (await http.get("/api/system/engine-status")).json()


ENGINE_SOURCE = '''import os, sys, tempfile
now_dir = os.getcwd()
_temp_dir = os.path.join(now_dir, "TEMP")
os.makedirs(_temp_dir, exist_ok=True)
tempfile.tempdir = _temp_dir
tempfile.TemporaryFile().close()
print("ねぇ〜♪", sys.argv[1:5], os.environ["is_half"])
import no_such_engine_part
'''


@pytest.mark.requires_process_termination
async def test_started_engine_runs_logs_and_its_crash_is_explained(host, engine, tmp_path, monkeypatch):
    monkeypatch.setenv("LC_ALL", "C")
    folder = make_engine_folder(tmp_path / "engine")
    for path in (folder / "runtime").iterdir():
        path.unlink()
    (folder / "api_v2.py").write_text(ENGINE_SOURCE, encoding="utf-8")
    (folder / "TEMP").write_text("an engine folder that refuses to hold temporary files", encoding="utf-8")
    config = (folder / "GPT_SoVITS" / "configs" / "tts_infer.yaml").read_bytes()
    process = host._spawn_sovits_process(folder, "127.0.0.1", 9880, True, "cuda", project_root=tmp_path)
    assert (tmp_path / "gptsovits.pid").read_text(encoding="utf-8") == str(process.pid)
    endpoint = parse_sovits_endpoint("http://localhost:9880", source="db")
    assert host.get_managed_engine_launch(endpoint).process is process
    await asyncio.to_thread(process.wait, 60)
    log = (tmp_path / "logs" / "gpt_sovits.log").read_text(encoding="utf-8")
    assert "ねぇ〜♪ ['-a', '127.0.0.1', '-p', '9880'] True" in log
    engine.error = httpx.ConnectError
    crashed = await status()
    assert crashed["state"] == "failed"
    assert ("运行环境不完整" if sys.platform == "win32" else "本程序自己的 Python") in crashed["message"]
    assert (folder / "api_v2.py").read_text(encoding="utf-8") == ENGINE_SOURCE
    assert (folder / "GPT_SoVITS" / "configs" / "tts_infer.yaml").read_bytes() == config


@pytest.mark.parametrize("device, half, precision", [
    ("cpu", False, "CPU"), ("cuda", True, "FP16"), ("cuda", False, "FP32"),
])
def test_engine_starts_with_own_python_and_chosen_precision(host, tmp_path, monkeypatch, device, half, precision):
    folder = make_engine_folder(tmp_path / "engine")
    config = folder / "GPT_SoVITS" / "configs" / "tts_infer.yaml"
    if precision == "FP32":
        config.unlink()
    popen = MagicMock(return_value=MagicMock(pid=77, poll=lambda: None))
    monkeypatch.setattr(host.subprocess, "Popen", popen)
    host.DefaultEngineSupervisor().spawn_process(folder, "0.0.0.0", 9881, half, device=device, project_root=tmp_path)
    command, options = popen.call_args.args[0], popen.call_args.kwargs
    assert Path(command[0]).parent == folder / "runtime" and command[4] == str(folder / "api_v2.py")
    assert (command[-1] == "GPT_SoVITS/configs/tts_infer.yaml") == (precision == "FP32")
    assert options["cwd"] == str(folder) and options["env"]["is_half"] == str(half)
    assert options["env"]["PATH"].startswith(str(folder / "runtime"))
    assert Path(options["env"]["TMPDIR"]).is_relative_to(tmp_path / "data")
    managed = [host.get_managed_engine_precision(parse_sovits_endpoint(url, source="db")) for url in (
        "http://127.0.0.1:9881", "http://127.0.0.1:9880", "http://192.168.1.5:9881")]
    assert managed == [precision, None, None]


@pytest.mark.requires_process_termination
def test_stopping_the_engine_stops_what_it_started(host, tmp_path):
    child_file = tmp_path / "child.pid"
    code = ("import pathlib, signal, subprocess, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "pathlib.Path(sys.argv[1]).write_text(str(child.pid), encoding='utf-8')\ntime.sleep(60)\n")
    parent = subprocess.Popen([sys.executable, "-c", code, str(child_file)])
    try:
        deadline = time.monotonic() + 20
        while not (child_file.exists() and child_file.read_text(encoding="utf-8")) and time.monotonic() < deadline:
            time.sleep(0.05)
        child = psutil.Process(int(child_file.read_text(encoding="utf-8")))
        host.DefaultEngineSupervisor().terminate_process_tree(parent.pid)
        parent.wait(timeout=10)
        assert not child.is_running() or child.status() == psutil.STATUS_ZOMBIE
    finally:
        parent.kill()


@pytest.mark.parametrize("platform, tool", [("win32", "taskkill"), ("linux", "pkill")])
def test_engine_that_denies_access_is_stopped_with_the_system_tool_and_own_process_never(
    host, monkeypatch, platform, tool,
):
    run, look = MagicMock(), MagicMock(side_effect=psutil.AccessDenied)
    monkeypatch.setattr(psutil, "Process", look)
    monkeypatch.setattr(host, "_RUNTIME_HOST", host)
    monkeypatch.setattr(host, "subprocess", SimpleNamespace(run=run, DEVNULL=subprocess.DEVNULL))
    monkeypatch.setattr(host, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(os, "kill", MagicMock())
    monkeypatch.setattr(os, "killpg", MagicMock(), raising=False)
    monkeypatch.setattr(os, "getpgid", lambda pid: pid, raising=False)
    monkeypatch.setattr(os, "getpgrp", lambda: 1, raising=False)
    for pid in (0, 1, os.getpid()):
        host.terminate_process_tree(pid)
    look.assert_not_called()
    host.terminate_process_tree(99999)
    assert run.call_args.args[0][0] == tool and "99999" in run.call_args.args[0]
    assert os.killpg.called == (platform == "linux")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows job objects")
@pytest.mark.requires_process_termination
def test_windows_ends_the_engine_when_the_app_goes_away(host):
    handle = host.setup_windows_job_object()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert handle and host.assign_process_to_job(child)
        assert kernel32().CloseHandle(handle)
        child.wait(timeout=10)
    finally:
        child.kill()


@pytest.mark.parametrize("env, posted, exited, stops", [
    (None, REMOTE_URL, None, True), (None, ENGINE_URL, None, False), (None, REMOTE_URL, 1, False),
    (ENGINE_URL, REMOTE_URL, None, False), (REMOTE_URL, ENGINE_URL, None, True),
])
async def test_only_a_remote_address_in_effect_stops_the_local_engine(
    host, tmp_path, monkeypatch, env, posted, exited, stops,
):
    if env:
        monkeypatch.setenv("GALGAME2VOICE_GPT_SOVITS_BASE_URL", env)
    process = own_engine(host, tmp_path, exited)
    stop = MagicMock(side_effect=lambda pid: setattr(process.poll, "return_value", 0))
    monkeypatch.setattr(host, "terminate_process_tree", stop)
    async with api() as http:
        saved = await http.post("/api/config", json={"gpt_sovits_url": posted})
    assert saved.json()["effective_sovits_url"] == (env or posted)
    assert [call.args for call in stop.call_args_list] == ([(4242,)] if stops else [])
    remote = (env or posted) == REMOTE_URL
    assert (host._SPAWNED_SOVITS_PROC is None) == remote == (not (tmp_path / "gptsovits.pid").exists())


def test_launcher_folder_and_late_remote_cleanup_are_respected(host, engine, tmp_path, monkeypatch):
    monkeypatch.delenv("GALGAME2VOICE_PROJECT_ROOT")
    get_settings.cache_clear()
    host.register_runtime_host(SimpleNamespace(PROJECT_ROOT=tmp_path, _SPAWNED_SOVITS_PROC=None))
    supervisor = host.DefaultEngineSupervisor()
    supervisor.stop_owned_local_engine_for_remote(ENGINE_URL)
    (tmp_path / "gptsovits.pid").write_text("4242", encoding="utf-8")
    supervisor.clear_owned_process()
    assert not (tmp_path / "gptsovits.pid").exists()
    host._RUNTIME_HOST = None
    process = own_engine(host, tmp_path)
    supervisor.stop_owned_local_engine_for_remote(REMOTE_URL)  # a later save went back to the local address
    assert supervisor.get_owned_process() is process and not process.wait.called


@pytest.mark.parametrize("exits_late", [True, False])
async def test_local_engine_that_will_not_stop_stays_managed(host, tmp_path, monkeypatch, exits_late):
    process = own_engine(host, tmp_path)
    process.poll.side_effect = [None, 0] if exits_late else None
    process.wait.side_effect = subprocess.TimeoutExpired("engine", 3)
    monkeypatch.setattr(host, "terminate_process_tree", MagicMock())
    async with api() as http:
        assert (await http.post("/api/config", json={"gpt_sovits_url": REMOTE_URL})).status_code == 200
    assert (host._SPAWNED_SOVITS_PROC is None) == exits_late
    assert (tmp_path / "gptsovits.pid").exists() != exits_late


@pytest.mark.parametrize("address", [ENGINE_URL, "http://127.0.0.1:9881"])
@pytest.mark.parametrize("answer, state, told", [
    (200, "ready", "已就绪"), (400, "ready", "已就绪"), (503, "unavailable", "尚未就绪"),
    (httpx.ReadTimeout, "checking", "可能正在合成较长的语音"), (httpx.ConnectError, "unavailable", "尚未就绪"),
])
async def test_status_of_an_engine_the_player_started(host, engine, address, answer, state, told):
    async def reply(*_args, **_kwargs):
        if isinstance(answer, int):
            return httpx.Response(answer, json={})
        raise answer("Synthetic")

    engine.handle_request = reply
    async with api() as http:
        await http.post("/api/config", json={"gpt_sovits_url": address})
        gpt_sovits_client._global_gpt_sovits_client.base_url = ENGINE_URL
        shown = (await http.get("/api/system/engine-status")).json()
    assert shown["state"] == state and told in shown["message"] and shown["ready"] is (state == "ready")
    assert engine.last_url.startswith(address)


async def test_status_of_the_own_engine_from_loading_to_closed(host, engine, tmp_path):
    process = own_engine(host, tmp_path)
    engine.error = httpx.ConnectError
    assert (await status())["state"] == "starting"
    own_engine(host, tmp_path, started_at=time.monotonic() - 200)
    assert (await status())["state"] == "loading_slow"
    process = own_engine(host, tmp_path)
    engine.error = None
    assert (await status())["state"] == "ready"
    engine.error = httpx.ConnectError
    assert (await status())["was_ready"] is True
    process.poll.return_value = 0
    closed = await status()
    assert closed["state"] == "unavailable" and closed["message"] == engine_recovery.ENGINE_CLOSED_MESSAGE
    with engine_supervisor.DefaultEngineSupervisor().restart_guard(ENGINE_URL):
        assert (await status())["state"] == "starting"
        assert engine_state.try_begin_engine_restart(ENGINE_URL) is None
        async with api() as http:
            assert (await http.post("/api/system/restart_sovits", json={})).status_code == 409
    lock = engine_state.try_begin_engine_restart(ENGINE_URL)
    engine_state.finish_engine_restart(lock)
    assert not engine_state.is_restarting_endpoint(parse_sovits_endpoint(ENGINE_URL, source="db"))
    assert "scheme" in (await engine_state.probe_gpt_sovits("ftp://127.0.0.1:9880")).error


@pytest.mark.parametrize("log, told", [
    ("OSError: [WinError 1455] The paging file is too small", "页面文件"),
    ("RuntimeError: DefaultCPUAllocator: not enough memory", "系统内存不足"),
    ("MemoryError", "系统内存不足"),
    ("CUDA out of memory. Tried to allocate", "显存不足"),
    (f"{engine_recovery.ENGINE_ON_HOST_PYTHON}\nModuleNotFoundError: No module named 'torch'", "本程序自己的 Python"),
    ("DLL load failed while importing _C", "运行环境不完整"),
    ("FileNotFoundError: [Errno 2] No such file or directory: 'model.pth'", "缺少模型或配置文件"),
    ("PermissionError: [Errno 13] Permission denied", "无法读写当前目录"),
    ("页面文件太小，无法完成操作。", "页面文件"),
    ("Traceback: something new", "语音引擎未能启动"),
])
def test_engine_log_becomes_advice_about_the_last_start(tmp_path, log, told):
    path = tmp_path / "gpt_sovits.log"
    assert engine_recovery.engine_failure_message(path) == engine_recovery.ENGINE_GENERIC_FAILURE_MESSAGE
    start = engine_recovery.ENGINE_LOG_START
    text = f"{start}\nCUDA out of memory\nPermission denied\n{start}\n{log}\n"
    path.write_bytes(text.encode("gb18030"))
    message = engine_recovery.engine_failure_message(path)
    assert told in message and "Traceback" not in message


def test_engine_accepts_only_this_programs_requests(tmp_path):
    guard = runpy.run_path(str(write_engine_guard(tmp_path)))["EngineGuardMiddleware"]
    app = FastAPI()
    app.add_middleware(guard)
    app.get("/control")(lambda: {})
    client = TestClient(app, base_url=ENGINE_URL)
    codes = [client.get("/control", headers=headers).status_code for headers in (
        {}, {"Sec-Fetch-Site": "none"}, {"Host": "evil.example:9880"}, {"Sec-Fetch-Site": "cross-site"})]
    assert codes == [200, 200, 403, 403]
    (tmp_path / "api_v2.py").write_text("print('modern')\n", encoding="utf-8")
    assert prepare_engine_entrypoint(tmp_path, tmp_path / "cache") == tmp_path / "api_v2.py"


def test_port_is_seen_as_taken_only_while_something_listens(host):
    supervisor = host.DefaultEngineSupervisor()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        assert supervisor.is_port_in_use(port) is True
    assert supervisor.is_port_in_use(port) is False and not supervisor.is_port_in_use(port, "no.such.host.invalid")
