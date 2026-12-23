"""Starting, restarting and watching the voice engine, and choosing its precision."""

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from galgame2voice.config import get_settings
from galgame2voice.main import create_app
from galgame2voice.routers import health
from galgame2voice.services import engine_supervisor
from galgame2voice.services.engine_runtime import EngineLaunch
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.telemetry_jobs import TelemetryJobs
from galgame2voice.utils import hardware
from galgame2voice.utils.precision import read_precision_cache, write_precision_cache
from scripts import run_server
from tests.helpers.audio import make_test_wav_bytes
from tests.test_launcher_startup import forget_env, web_server

NVIDIA = (True, "NVIDIA GeForce RTX 3060", 1)
REAL_SPAWN = run_server._spawn_sovits_process


class Engine:
    """An engine folder plus the pretend process, port and health check behind it."""

    def __init__(self, root, monkeypatch):
        self.root, self._patch = root, monkeypatch
        self.folder = root / "engine"
        (self.folder / "GPT_SoVITS" / "configs").mkdir(parents=True)
        (self.folder / "GPT_SoVITS" / "pretrained_models" / "chinese-hubert-base").mkdir(parents=True)
        (self.folder / "api_v2.py").write_text("# never run", encoding="utf-8")
        self.config = self.folder / "GPT_SoVITS" / "configs" / "tts_infer.yaml"
        self.config.write_text("custom:\n  device: cuda\n  is_half: true\n", encoding="utf-8")
        for name in ("data", "logs"):
            (root / name).mkdir(exist_ok=True)
        (root / "data" / "sovits_dir.txt").write_text(str(self.folder), encoding="utf-8")
        self.started, self.stopped = [], []
        self.port_open = lambda: False
        self.on_probe = lambda: None
        self.reachable = False
        self.exit_code_of_next = None
        self.address("http://127.0.0.1:19230")

    def address(self, url):
        self._patch.setenv("GALGAME2VOICE_GPT_SOVITS_BASE_URL", url)
        get_settings.cache_clear()

    def own(self, *, port=19230, is_half=True, device="cuda", age=0.0, exit_code=None):
        process = MagicMock(pid=4000 + len(self.started), returncode=exit_code)
        process.poll.side_effect = lambda: process.returncode
        launch = EngineLaunch(process, "127.0.0.1", port, device, is_half, time.monotonic() - age)
        self.process = process
        self._patch.setattr(run_server, "_SPAWNED_SOVITS_PROC", process)
        self._patch.setattr(run_server, "_SPAWNED_SOVITS_LAUNCH", launch)
        (self.root / "gptsovits.pid").write_text(str(process.pid), encoding="utf-8")
        return process

    def spawn(self, _folder, _host, port, is_half, device="cuda", **_kwargs):
        self.started.append((port, device, is_half))
        return self.own(port=port, is_half=is_half, device=device, exit_code=self.exit_code_of_next)

    def stop(self, pid, *_args, **_kwargs):
        self.stopped.append(pid)
        self.process.returncode = 1

    async def probe(self, url):
        self.on_probe()
        return health.GptSovitsTelemetry(status="reachable" if self.reachable else "unreachable", base_url=url)

    def log(self, text):
        path = self.root / "logs" / "gpt_sovits.log"
        path.write_text(f"=== Galgame2Voice engine start ===\n{text}\n", encoding="utf-8")


@pytest.fixture
def engine(tmp_path, monkeypatch):
    forget_env(monkeypatch, "GPT_SOVITS_PRECISION", "GPT_SOVITS_DEVICE", "GPT_SOVITS_DIR", "GPT_SOVITS_BASE_URL",
               "GALGAME2VOICE_DATA_ROOT")
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(run_server, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(run_server, "_SPAWNED_SOVITS_PROC", None)
    monkeypatch.setattr(run_server, "_SPAWNED_SOVITS_LAUNCH", None)
    monkeypatch.setattr(run_server, "_SPAWNED_SOVITS_STARTED_AT", None)
    monkeypatch.setattr(health, "_engine_restart_lock", threading.Lock())
    monkeypatch.setattr(health, "_engine_restart_target", None)
    monkeypatch.setattr(health, "_gpu_telemetry_cache", None)
    monkeypatch.setattr(health, "detect_gpu_capability", lambda **_kwargs: NVIDIA)
    monkeypatch.setattr(hardware, "detect_gpu_capability", lambda **_kwargs: NVIDIA)
    fake = Engine(tmp_path, monkeypatch)
    monkeypatch.setattr(run_server, "_spawn_sovits_process", fake.spawn)
    monkeypatch.setattr(run_server, "terminate_process_tree", fake.stop)
    monkeypatch.setattr(run_server, "is_port_in_use", lambda *_args, **_kwargs: fake.port_open())
    monkeypatch.setattr(health, "_probe_gpt_sovits", fake.probe)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(health.asyncio, "sleep", lambda delay, *args: real_sleep(0 if delay == 0.25 else delay, *args))
    yield fake
    get_settings.cache_clear()


@pytest.fixture
async def api(engine):
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        yield client


async def restart(api, precision=None):
    return await api.post("/api/system/restart_sovits", json={"precision": precision} if precision else None)


async def engine_status(api):
    return (await api.get("/api/system/engine-status")).json()


@pytest.mark.parametrize("new_port", [19230, 19231])
async def test_restart_replaces_the_engine_the_app_started(engine, api, monkeypatch, new_port):
    old = engine.own(port=19230)
    client = GptSovitsClient(base_url="http://127.0.0.1:19230")
    client.active_profile, client.current_gpt_weights = object(), "loaded.ckpt"
    monkeypatch.setattr("galgame2voice.services.gpt_sovits_client.get_gpt_sovits_client", lambda: client)
    engine.address(f"http://127.0.0.1:{new_port}")
    body = (await restart(api)).json()
    assert body["status"] == "starting" and body["ready"] is False
    assert engine.stopped == [old.pid] and engine.started == [(new_port, "cuda", True)]
    old.wait.assert_called_once_with(timeout=3)
    assert client.active_profile is None and client.current_gpt_weights is None
    assert (await engine_status(api))["state"] == "starting"


async def test_restart_uses_the_chosen_precision_and_auto_forgets_it(engine, api):
    write_precision_cache(engine.root, str(engine.folder), is_half=False, device="cuda")
    for asked, label, device, is_half, cached in (
        ("auto", "FP32", "cuda", False, False),  # auto keeps what calibration proved on this PC
        ("fp16", "FP16", "cuda", True, True),
        ("cpu", "CPU", "cpu", False, False),
        ("auto", "FP16", "cuda", True, None),  # after a manual choice it is calibrated again
        (None, "FP16", "cuda", True, None),
    ):
        body = (await restart(api, asked)).json()
        assert (body["precision"], body["device"]) == (label, device)
        assert engine.started[-1] == (19230, device, is_half)
        cache = read_precision_cache(engine.root)
        assert cached is None and cache is None or cache["is_half"] is cached
        saved = (await api.get("/api/config")).json()["settings"]["inference_precision"]
        hardware_status = (await api.get("/api/system/status")).json()["hardware"]
        assert saved == hardware_status["configured_precision"] == (asked or "auto")
        assert hardware_status["inference_precision"] == label and not hardware_status["precision_pending_restart"]


async def test_precision_from_the_command_line_holds_until_changed_in_settings(engine, api):
    for asked, options in (("auto", {"precision": "auto"}), ("fp32", {"fp32": True})):
        run_server.sync_runtime_precision(**options)
        assert (await api.get("/api/config")).json()["settings"]["inference_precision"] == asked
        assert (await api.get("/api/system/status")).json()["hardware"]["configured_precision"] == asked
    for precision, label in (("fp16", "FP16"), ("cpu", "CPU")):
        await api.post("/api/config", json={"settings": {"inference_precision": precision}})
        status = (await api.get("/api/system/status")).json()["hardware"]
        assert (status["configured_precision"], status["next_inference_precision"]) == (precision, label)


async def test_closing_the_page_does_not_stop_a_restart_halfway(engine, monkeypatch):
    old = engine.own()
    waiting, go_on = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    old.wait.side_effect = lambda timeout: loop.call_soon_threadsafe(waiting.set) and go_on.wait(10)
    request = asyncio.create_task(health.restart_sovits_endpoint(None))
    await asyncio.wait_for(waiting.wait(), 10)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert health._engine_restart_lock.locked()
    go_on.set()
    for _ in range(1000):
        if not health._engine_restart_lock.locked():
            break
        await asyncio.sleep(0.01)
    assert len(engine.started) == 1 and not health._engine_restart_lock.locked()


def forget_folder(engine):
    (engine.root / "data" / "sovits_dir.txt").unlink()


def move_folder(engine):
    engine.folder.rename(engine.root / "moved")


@pytest.mark.parametrize(("arrange", "status", "hint"), [
    (forget_folder, 400, "选择文件夹"),
    (move_folder, 400, "已移动或删除"),
    (lambda engine: (engine.folder / "api_v2.py").unlink(), 400, "重新选择"),
    (lambda engine: engine.config.unlink(), 400, "可能还没解压完"),
    (lambda engine: engine.address("127.0.0.1:9880"), 400, "http:// 或 https://"),
    (lambda engine: engine.address("http://10.0.0.20:9880"), 409, "远端主机"),
    (lambda engine: health._engine_restart_lock.acquire(), 409, "勿重复点击"),
], ids=["no-folder", "moved", "not-an-engine", "half-unpacked", "bad-address", "remote", "already-restarting"])
async def test_restart_that_cannot_work_says_why_and_leaves_the_engine_alone(engine, api, arrange, status, hint):
    engine.own()
    arrange(engine)
    response = await restart(api, "fp32")
    assert response.status_code == status and hint in str(response.json()["detail"])
    assert engine.started == engine.stopped == []


@pytest.mark.parametrize(("answer", "hint"), [(400, "已在其他窗口运行"), (404, "已被别的程序占用"), (None, "已被别的程序占用")])
async def test_restart_does_not_touch_a_port_held_by_someone_else(engine, api, answer, hint):
    engine.own(port=19230)
    engine.port_open = lambda: True
    with web_server(status=answer or 200) as (port, _):
        engine.address(f"http://127.0.0.1:{port}")
        response = await restart(api) if answer else None
    response = response or await restart(api)  # whatever held the port does not even speak HTTP
    assert response.status_code == 409 and hint in response.json()["detail"]
    assert engine.started == engine.stopped == []


@pytest.mark.parametrize(("error", "status", "hint"), [
    (None, 502, "完整解压"),
    (RuntimeError("synthetic"), 500, "重新选择"),
    (OSError(28, "No space left on device"), 507, "磁盘"),
])
async def test_engine_that_fails_to_start_is_explained(engine, api, monkeypatch, error, status, hint):
    engine.own()
    engine.log("ModuleNotFoundError: no module named torch")
    engine.exit_code_of_next = 1
    if error:
        monkeypatch.setattr(run_server, "_spawn_sovits_process", MagicMock(side_effect=error))
    response = await restart(api)
    assert response.status_code == status and hint in response.json()["detail"]
    assert (await engine_status(api))["state"] == ("unavailable" if error else "failed")
    if error:  # the same words when it already fails while getting ready
        monkeypatch.setattr(health, "missing_engine_parts", MagicMock(side_effect=error))
        response = await restart(api)
        assert response.status_code == status and hint in response.json()["detail"]


async def test_restart_waits_for_the_old_engine_to_release_the_port(engine, api):
    old = engine.own()
    old.wait.side_effect = subprocess.TimeoutExpired("engine", 3)
    engine.port_open = lambda: True
    response = await restart(api)
    assert response.json()["detail"]["code"] == "SOVITS_PORT_STILL_IN_USE" and engine.started == []
    assert run_server._SPAWNED_SOVITS_PROC is old  # still ours, so a retry can stop it again
    old.returncode = None
    checks = iter([True, True, False])
    engine.port_open = lambda: next(checks)
    assert (await restart(api)).status_code == 200 and len(engine.started) == 1
    engine.port_open = lambda: True
    assert (await restart(api)).status_code == 409
    assert run_server._SPAWNED_SOVITS_PROC is None and not (engine.root / "gptsovits.pid").exists()
    assert (await engine_status(api))["state"] == "unavailable"


@pytest.mark.parametrize(("launch", "log", "reachable", "state", "hint"), [
    (None, "", False, "unavailable", "尚未就绪"),
    (None, "", True, "ready", "已就绪"),
    ({"age": 10}, "", False, "starting", "正在加载模型"),
    ({"age": 200}, "", False, "loading_slow", "logs/gpt_sovits.log"),
    ({"exit_code": 1}, "Traceback: something broke", False, "failed", "未能启动"),
    ({"exit_code": 1}, "OSError: [WinError 1455] paging file is too small", False, "failed", "虚拟内存"),
    ({"exit_code": 1, "port": 19999}, "Traceback", False, "unavailable", "尚未就绪"),
])
async def test_engine_status_tells_the_player_where_things_stand(engine, api, launch, log, reachable, state, hint):
    if launch is not None:
        engine.own(**launch)
    engine.log(log)
    engine.reachable = reachable
    body = await engine_status(api)
    assert (body["state"], body["ready"]) == (state, state == "ready") and hint in body["message"]


async def test_engine_status_follows_changes_made_while_it_was_checking(engine, api, monkeypatch):
    engine.own(age=1000)
    engine.reachable = True
    assert (await engine_status(api))["state"] == "ready"
    engine.reachable = False
    body = await engine_status(api)  # busy with a long line, not "loading" again
    assert body["state"] == "checking" and body["was_ready"] is True
    engine.process.returncode = 0
    assert "关闭" in (await engine_status(api))["message"]  # not "failed to start"
    engine.own(exit_code=1)
    with monkeypatch.context() as patch:
        patch.setattr(health, "engine_failure_message", lambda _log: engine.own() and "old error")
        assert (await engine_status(api))["state"] == "checking"
    engine.on_probe = engine.own
    engine.reachable = True
    assert (await engine_status(api))["state"] == "checking"
    engine.on_probe = lambda: monkeypatch.setattr(health, "_restarting_endpoint", lambda _url: True)
    assert (await engine_status(api))["state"] == "starting"
    assert (await engine_status(api))["state"] == "starting"
    engine.address("not-a-url")
    assert (await api.get("/api/system/engine-status")).status_code == 400


def start_with_launcher(engine, monkeypatch, *, peaks=(), **options):
    """Run the launcher's engine step to its end; peaks are how loud each test sentence came out."""
    peaks, threads, real_thread = iter(peaks), [], threading.Thread
    monkeypatch.setattr(run_server, "_probe_synth_peak", lambda *_args: next(peaks))
    monkeypatch.setattr(run_server, "time", SimpleNamespace(sleep=lambda _seconds: None))
    monkeypatch.setattr(run_server.threading, "Thread",
                        lambda **kwargs: threads.append(real_thread(**kwargs)) or threads[-1])
    run_server.ensure_gpt_sovits_running(**options)
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()


@pytest.mark.parametrize(("peaks", "started", "cached"), [
    ((0.5,), [True], True),
    ((0.0, 0.4), [True, False], False),  # FP16 is silent on this card, FP32 is not
    ((0.0, 0.0), [True, False], None),
    ((None,), [True], None),
])
def test_first_start_checks_by_ear_which_precision_works(engine, monkeypatch, peaks, started, cached):
    # The port opens on the third look at each running engine and closes with it.
    engine.config.write_text("custom:\n", encoding="utf-8")
    looks = []

    def port_open():
        process = run_server._SPAWNED_SOVITS_PROC
        if process is None or process.returncode is not None:
            return False
        looks.append(process)
        return looks.count(process) > 2

    engine.port_open = port_open
    client = MagicMock()
    monkeypatch.setattr("galgame2voice.services.gpt_sovits_client.get_gpt_sovits_client", lambda: client)
    start_with_launcher(engine, monkeypatch, peaks=peaks)
    # A restarted engine has lost the voice it had loaded.
    assert client.invalidate_model_state.call_count == len(started) - 1
    assert [is_half for _port, _device, is_half in engine.started] == started
    cache = read_precision_cache(engine.root)
    assert cache is None if cached is None else cache["is_half"] is cached


@pytest.mark.parametrize(("port_stays_busy", "said"), [(True, "未在 10 秒内释放端口"), (False, "引擎重启失败: synthetic")])
def test_calibration_that_cannot_restart_the_engine_says_so(engine, monkeypatch, capsys, port_stays_busy, said):
    engine.config.write_text("custom:\n", encoding="utf-8")
    looks = iter([False])
    engine.port_open = lambda: next(looks, True) and (port_stays_busy or engine.process.returncode is None)

    def silent(*_args):
        monkeypatch.setattr(run_server, "_spawn_sovits_process", MagicMock(side_effect=OSError("synthetic")))
        return 0.0

    start_with_launcher(engine, monkeypatch, peaks=map(silent, [0]))
    assert len(engine.started) == 1 and said in capsys.readouterr().out
    assert read_precision_cache(engine.root) is None
    assert run_server._SPAWNED_SOVITS_LAUNCH is None and not (engine.root / "gptsovits.pid").exists()


@pytest.mark.parametrize(("options", "gpu", "started", "said"), [
    ({"cpu": True}, NVIDIA, ("cpu", False), "已指定 --cpu"),
    ({"precision": "fp16"}, NVIDIA, ("cuda", True), "已指定 --fp16"),
    ({"fp32": True}, NVIDIA, ("cuda", False), "已指定 --fp32"),
    ({}, (False, "Intel(R) UHD Graphics 620", 0), ("cpu", False), "未检测到 NVIDIA 显卡"),
])
def test_launcher_starts_the_engine_in_the_asked_mode(engine, monkeypatch, capsys, options, gpu, started, said):
    engine.config.write_text("custom:\n", encoding="utf-8")
    monkeypatch.setattr(hardware, "detect_gpu_capability", lambda **_kwargs: gpu)
    engine.exit_code_of_next = 1
    start_with_launcher(engine, monkeypatch, **options)
    assert engine.started == [(19230, *started)]
    out = capsys.readouterr().out
    assert said in out and "异常退出" in out


def test_launcher_explains_why_it_did_not_start_an_engine(engine, monkeypatch, capsys):
    def said(url, identity=None):
        engine.address(url)
        engine.port_open = lambda: identity is not None
        monkeypatch.setattr(run_server, "_probe_engine_identity", lambda *_args: identity)
        run_server.ensure_gpt_sovits_running()
        return capsys.readouterr().out

    assert "已在运行" in said("http://127.0.0.1:9880", "engine")
    assert "http://127.0.0.1:9881" in said("http://127.0.0.1:9880", "other")
    assert "改回 http://127.0.0.1:9880" in said("http://127.0.0.1:19230", "other")
    assert "没有应答" in said("http://127.0.0.1:9880", "unknown")
    assert "远端" in said("http://10.0.0.20:9880")
    monkeypatch.setattr(run_server, "find_gpt_sovits_directory", lambda: None)
    assert "未自动定位" in said("http://127.0.0.1:9880")
    assert engine.started == []


def test_busy_port_is_recognised_as_engine_or_other_program():
    for status, location, expected in ((400, None, "engine"), (404, None, "other"), (302, "/login", "other")):
        with web_server(status=status, location=location) as (port, _):
            assert run_server._probe_engine_identity(f"http://127.0.0.1:{port}") == expected
    with socket.socket() as silent:
        silent.bind(("127.0.0.1", 0))
        silent.listen(4)
        url = f"http://127.0.0.1:{silent.getsockname()[1]}"
        assert run_server._probe_engine_identity(url, timeout=0.3) == "unknown"
    assert run_server._probe_engine_identity(url) == "other"  # gone by now


def test_test_sentence_uses_the_players_own_voice(engine, monkeypatch, isolate_test_database):
    from galgame2voice.services import character_manager

    folder = engine.root / "characters"
    folder.mkdir()
    monkeypatch.setattr(character_manager, "get_character_manager",
                        lambda: character_manager.CharacterManager(folder))
    assert run_server._probe_synth_peak("127.0.0.1", 9) is None  # nothing to copy a voice from

    for name in ("first.wav", "chosen.wav"):
        (engine.root / name).write_bytes(make_test_wav_bytes(duration_sec=4.0))
    with closing(sqlite3.connect(isolate_test_database)) as conn, conn:
        conn.execute("DELETE FROM voice_profiles")
        for profile in ((1, "gone", "missing.wav", "一", 0), (2, "a", "first.wav", "二", 0),
                        (3, "b", "chosen.wav", "三", 1)):
            conn.execute("INSERT INTO voice_profiles (id, name, gpt_weights_path, sovits_weights_path, ref_audio_path,"
                         " prompt_text, is_default) VALUES (?, ?, '', '', ?, ?, ?)", profile)

    def asked_for():
        with web_server(body=make_test_wav_bytes(amplitude=8000)) as (port, paths):
            assert run_server._probe_synth_peak("127.0.0.1", port) > 0
        query = parse_qs(urlparse(paths[0]).query)
        return Path(query["ref_audio_path"][0]).name, query["prompt_text"][0]

    assert asked_for() == ("chosen.wav", "三")
    with closing(sqlite3.connect(isolate_test_database)) as conn, conn:
        conn.execute("INSERT INTO settings (id, active_voice_profile_id) VALUES (1, 2) "
                     "ON CONFLICT(id) DO UPDATE SET active_voice_profile_id = 2")
    assert asked_for() == ("first.wav", "二")

    alice = folder / "alice"
    alice.mkdir()
    (alice / "alice.wav").write_bytes(make_test_wav_bytes(duration_sec=4.0))
    clip = {"audio": "alice.wav", "text": "アリス", "lang": "ja"}
    manifest = json.dumps({"id": "alice", "name": "Alice", "emotions": {"gentle": clip}})
    (alice / "manifest.json").write_text(manifest, encoding="utf-8")
    assert asked_for() == ("alice.wav", "アリス")


def test_engine_is_found_beside_the_program_and_remembered(engine, monkeypatch):
    program = engine.root / "Galgame2Voice"
    (program / "data").mkdir(parents=True)
    monkeypatch.setattr(run_server, "PROJECT_ROOT", program)
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(program))
    get_settings.cache_clear()
    remembered = program / "data" / "sovits_dir.txt"
    remembered.write_text(str(engine.root / "gone"), encoding="utf-8")
    unpacked = engine.root / "GPT-SoVITS-v2pro" / "GPT-SoVITS-v2pro"  # unpacking adds a folder of its own
    unpacked.parent.mkdir()
    engine.folder.rename(unpacked)
    assert run_server.find_gpt_sovits_directory() == unpacked
    assert run_server.read_sovits_directory(program) == unpacked == run_server.find_gpt_sovits_directory()
    chosen = unpacked.parent.rename(engine.root / "elsewhere")
    monkeypatch.setenv("GPT_SOVITS_DIR", f'"{chosen}"')
    assert run_server.find_gpt_sovits_directory().is_relative_to(chosen)


def test_engine_is_started_with_its_address_and_its_own_python(engine, monkeypatch, capsys):
    monkeypatch.setattr(run_server.subprocess, "Popen", popen := MagicMock(return_value=MagicMock(pid=77)))
    monkeypatch.setattr(run_server, "setup_windows_job_object", lambda: None)
    monkeypatch.setattr(run_server, "assign_process_to_job", lambda _process: True)
    for name in ("PROC", "LAUNCH", "STARTED_AT"):
        monkeypatch.setattr(engine_supervisor, f"_SPAWNED_SOVITS_{name}", None)
    REAL_SPAWN(engine.folder, "127.0.0.1", 9880, False, device="cpu")
    command = [str(part) for part in popen.call_args.args[0]]
    assert command[command.index("-a") + 1] == "127.0.0.1" and command[command.index("-p") + 1] == "9880"
    assert "device: cpu" in (engine.root / "data/engine_cache/tts_infer.yaml").read_text(encoding="utf-8")
    assert "device: cuda" in engine.config.read_text(encoding="utf-8")  # the engine's own file stays as it was
    assert "PID: 77, CPU" in capsys.readouterr().out and run_server._SPAWNED_SOVITS_LAUNCH.port == 9880
    monkeypatch.setattr(run_server.sys, "frozen", True, raising=False)
    with pytest.raises(RuntimeError, match="runtime/python.exe"):
        REAL_SPAWN(engine.folder, "127.0.0.1", 9880, False)
    assert popen.call_count == 1


def test_closing_the_launcher_stops_its_own_engine_only(engine):
    owner, port_file = engine.root / "galgame2voice.pid", engine.root / "data" / "active_port.txt"

    def close_window(owner_pid):
        owner.write_text(str(owner_pid), encoding="utf-8")
        port_file.write_text("8080", encoding="utf-8")
        run_server.cleanup_subprocesses()
        return owner.exists() and port_file.exists()

    process = engine.own()
    assert not close_window(os.getpid())
    assert engine.stopped == [process.pid] and not (engine.root / "gptsovits.pid").exists()
    assert close_window(os.getppid()), "another launcher is still using these files"
    assert not close_window(999_999_999)
    assert engine.stopped == [process.pid]


async def test_choosing_the_engine_folder_in_the_settings(engine, api, monkeypatch):
    async def choose(folder):
        return await api.put("/api/system/sovits-directory", json={"directory": str(folder)})

    forget_folder(engine)
    saved = await choose(f'"{engine.folder}"')
    assert saved.status_code == 200 and saved.json()["valid"] and Path(saved.json()["directory"]) == engine.folder
    assert (await api.get("/api/system/sovits-directory")).json() == saved.json()
    refused = await choose(engine.root / "data")
    assert refused.status_code == 400 and "api_v2.py" in refused.json()["detail"]
    for error, status in ((OSError(28, "full"), 507), (OSError("denied"), 500)):
        monkeypatch.setattr(health, "save_sovits_directory", MagicMock(side_effect=error))
        assert (await choose(engine.folder)).status_code == status


async def test_a_shared_measurement_survives_one_reader_and_ends_with_the_app():
    jobs, release, runs = TelemetryJobs(), asyncio.Event(), []

    async def measure():
        runs.append("run")
        await release.wait()
        return "done"

    first, second = (asyncio.create_task(jobs.run("gpu", measure)) for _ in range(2))
    await asyncio.sleep(0)
    first.cancel()
    release.set()
    assert await second == "done" and runs == ["run"]
    release.clear()
    waiting = asyncio.create_task(jobs.run("gpu", measure))
    await asyncio.sleep(0)
    await jobs.aclose()
    for reader in (waiting, jobs.run("gpu", measure)):
        with pytest.raises(asyncio.CancelledError):
            await reader


async def test_closing_the_page_stops_its_status_check(engine, api, monkeypatch):
    started, finished, disconnected = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def slow_probe(_url):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    monkeypatch.setattr(health, "_probe_gpt_sovits", slow_probe)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()),
                              is_disconnected=AsyncMock(side_effect=lambda: disconnected.is_set()))
    reading = asyncio.create_task(health.system_status(request))
    await asyncio.wait_for(started.wait(), 5)
    disconnected.set()
    with pytest.raises(health.HTTPException) as stopped:
        await asyncio.wait_for(reading, 5)
    assert stopped.value.status_code == 499 and finished.is_set()


async def test_status_page_counts_storage_once_for_requests_at_the_same_time(engine, api, monkeypatch):
    (get_settings().audio_dir / "line.wav").write_bytes(b"x" * 2048)
    health._dir_metrics_cache.clear()
    monkeypatch.setattr(health, "_scan_dir_sync", scan := MagicMock(side_effect=health._scan_dir_sync))
    monkeypatch.setattr(health, "detect_gpu_capability", detect := MagicMock(return_value=NVIDIA))
    engine.reachable = True
    answers = await asyncio.gather(*(api.get("/api/system/status") for _ in range(3)))
    assert [answer.json()["status"] for answer in answers] == ["healthy"] * 3
    body = answers[0].json()
    assert body["storage"]["audio_files_count"] == 1 and body["hardware"]["gpu_name"] == NVIDIA[1]
    assert str(engine.root) not in body["database"]["path"]
    assert body["app"]["pid"] == os.getpid() and body["database"]["status"] == "connected"
    assert body["gpt_sovits"]["base_url"] == "http://127.0.0.1:19230"
    await api.get("/api/system/status")
    assert scan.call_count == 2  # the audio and the data folder
    detect.assert_called_once_with(allow_torch_import=False)  # loading torch here would freeze the page
    monkeypatch.setattr(health, "_gpu_telemetry_cache", None)
    detect.return_value = (False, None, None)
    engine.config.write_text("custom:\n", encoding="utf-8")
    card = (await api.get("/api/system/status")).json()["hardware"]
    assert card["gpu_name"] == "N/A" and card["next_inference_precision"] is None  # not known, so not "CPU"
