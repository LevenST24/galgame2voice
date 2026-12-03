"""Owned engine restart, truthful status and cancellation-safe recovery."""

import asyncio
import os
from pathlib import Path
import re
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from fastapi import HTTPException
import httpx
import pytest

from galgame2voice.config import get_settings
from galgame2voice.routers import health
from galgame2voice.services.engine_recovery import engine_failure_message
from galgame2voice.services.engine_runtime import EngineLaunch
from galgame2voice.services.sovits_endpoint import parse_sovits_endpoint
from scripts import run_server


@pytest.fixture
def engine(tmp_path, monkeypatch):
    root = tmp_path
    monkeypatch.setattr(get_settings(), "project_root", root)
    monkeypatch.setattr(run_server, "PROJECT_ROOT", root)
    (root / "data").mkdir()
    directory = root / "engine"
    directory.mkdir()
    (directory / "api_v2.py").write_text("# test marker, never run")
    (directory / "GPT_SoVITS" / "configs").mkdir(parents=True)
    (directory / "GPT_SoVITS" / "configs" / "tts_infer.yaml").write_text("custom:\n  device: cuda\n  is_half: true\n")
    (directory / "GPT_SoVITS" / "pretrained_models" / "chinese-hubert-base").mkdir(parents=True)
    (root / "data" / "sovits_dir.txt").write_text(str(directory))
    monkeypatch.setattr(run_server, "_SPAWNED_SOVITS_PROC", None)
    monkeypatch.setattr(run_server, "_SPAWNED_SOVITS_LAUNCH", None)
    monkeypatch.setattr(run_server, "is_port_in_use", lambda *args: False)
    async def resolve():
        return parse_sovits_endpoint("http://127.0.0.1:19230", source="db")
    monkeypatch.setattr(health, "resolve_effective_sovits_endpoint", resolve)
    async def precision(*args):
        return "cpu", False, "request"
    monkeypatch.setattr(health, "_apply_sovits_precision_config", precision)
    return root, directory


@pytest.mark.parametrize("log, keyword", [
    ("RuntimeError: CUDA out of memory", "CPU"),
    ("torch.cuda.OutOfMemoryError: CUDA out of memory. Tried to allocate 20.00 MiB", "CPU"),
    ("ModuleNotFoundError: no module named torch", "runtime"),
    ("DLL load failed", "runtime"),
    ("FileNotFoundError: private-file.ckpt", "角色与会话"),
    ("PermissionError: access is denied", "文档"),
    ("Unexpected internal exception sk-secret-value", "文字聊天"),
])
def test_engine_log_guidance_hides_raw_errors(tmp_path, log, keyword):
    file = tmp_path / "engine.log"
    file.write_text(log)
    message = engine_failure_message(file)
    assert keyword in message
    assert "sk-secret-value" not in message
    assert "private-file.ckpt" not in message


@pytest.mark.parametrize("log, virtual_memory", [
    ('OSError: [WinError 1455] 页面文件太小，无法完成操作。 Error loading '
     '"runtime\\lib\\site-packages\\torch\\lib\\cufft64_10.dll" or one of its dependencies.', True),
    ('OSError: [WinError 1455] The paging file is too small for this operation to complete. Error loading '
     '"runtime\\lib\\site-packages\\torch\\lib\\cufft64_10.dll" or one of its dependencies.', True),
    ("RuntimeError: [enforce fail at alloc_cpu.cpp:114] data. DefaultCPUAllocator: "
     "not enough memory: you tried to allocate 268435456 bytes.", False),
    ('  File "TTS.py", line 300, in init_vits_weights\nMemoryError', False),
], ids=["winerror-1455-zh", "winerror-1455-en", "cpu-allocator", "memory-error"])
def test_engine_memory_shortage_does_not_suggest_cpu_mode(tmp_path, log, virtual_memory):
    """A paging-file shortage hits while torch loads, whatever the device; the CPU allocator
    failure is already in CPU mode. Either way the player needs memory, not CPU mode."""
    file = tmp_path / "engine.log"
    file.write_text(f"=== Galgame2Voice engine start ===\n{log}\n", encoding="utf-8")
    message = engine_failure_message(file)
    assert "内存" in message
    assert ("虚拟内存" in message) is virtual_memory
    assert "CPU 模式" not in message


def test_engine_gbk_paging_file_dll_load_error_reports_virtual_memory(tmp_path):
    """Engine subprocesses run with `python -I`, which ignores PYTHONIOENCODING on Windows
    and writes localized DLL load errors (without '[WinError 1455]') in GBK."""
    file = tmp_path / "engine.log"
    file.write_bytes(
        b"=== Galgame2Voice engine start ===\n"
        + "ImportError: DLL load failed while importing _C: 页面文件太小，无法完成操作。\n".encode("gbk")
    )
    message = engine_failure_message(file)
    assert "虚拟内存" in message
    assert "运行环境不完整" not in message
    assert "CPU 模式" not in message


def test_engine_failure_ignores_errors_from_previous_launch(tmp_path):
    log = tmp_path / "engine.log"
    log.write_text("CUDA out of memory\n=== Galgame2Voice engine start ===\nFileNotFoundError: missing.ckpt\n")
    assert "缺少模型或配置文件" in engine_failure_message(log) and "导入角色包" in engine_failure_message(log)


@pytest.mark.asyncio
async def test_restart_starts_without_trusting_a_stale_pid(engine, monkeypatch):
    root, directory = engine
    (root / "gptsovits.pid").write_text("7777")
    terminate = MagicMock()
    monkeypatch.setattr(run_server, "terminate_process_tree", terminate)
    proc = MagicMock(pid=12345)
    proc.poll.return_value = None
    monkeypatch.setattr(run_server, "_spawn_sovits_process", MagicMock(return_value=proc))
    result = await health.restart_sovits_endpoint(None)
    assert result["status"] == "starting" and result["ready"] is False
    terminate.assert_not_called()


@pytest.mark.asyncio
async def test_restart_does_not_touch_external_process_or_config(engine, monkeypatch):
    monkeypatch.setattr(run_server, "is_port_in_use", lambda *args: True)
    monkeypatch.setattr(health, "_answers_like_sovits", AsyncMock(return_value=True))
    spawn = MagicMock()
    monkeypatch.setattr(run_server, "_spawn_sovits_process", spawn)
    changed = False
    async def precision(*args):
        nonlocal changed
        changed = True
    monkeypatch.setattr(health, "_apply_sovits_precision_config", precision)
    with pytest.raises(HTTPException) as error:
        await health.restart_sovits_endpoint(None)
    assert error.value.status_code == 409 and "其他窗口" in error.value.detail
    assert not changed
    spawn.assert_not_called()


@pytest.mark.asyncio
async def test_restart_stops_only_owned_live_tree(engine, monkeypatch):
    proc = MagicMock(pid=1234)
    proc.poll.return_value = None
    monkeypatch.setattr(run_server, "_SPAWNED_SOVITS_PROC", proc)
    terminate = MagicMock()
    monkeypatch.setattr(run_server, "terminate_process_tree", terminate)
    next_proc = MagicMock(pid=1235)
    next_proc.poll.return_value = None
    monkeypatch.setattr(run_server, "_spawn_sovits_process", MagicMock(return_value=next_proc))
    await health.restart_sovits_endpoint(None)
    terminate.assert_called_once_with(1234)
    proc.wait.assert_called_once_with(timeout=3)


@pytest.mark.asyncio
@pytest.mark.parametrize(("rel", "keyword"), [("api_v2.py", "重新选择"), ("GPT_SoVITS/configs/tts_infer.yaml", "可能还没解压完")])
async def test_invalid_directory_preserves_running_engine(engine, monkeypatch, rel, keyword):
    root, directory = engine
    (directory / rel).unlink()
    terminate = MagicMock()
    monkeypatch.setattr(run_server, "terminate_process_tree", terminate)
    monkeypatch.setattr(run_server, "_spawn_sovits_process", MagicMock(return_value=MagicMock(poll=lambda: None)))
    with pytest.raises(HTTPException) as error:
        await health.restart_sovits_endpoint(None)
    assert error.value.status_code == 400 and keyword in error.value.detail
    terminate.assert_not_called()


@pytest.mark.asyncio
async def test_early_engine_exit_is_reported_as_failure(engine, monkeypatch):
    root, directory = engine
    (root / "logs").mkdir()
    (root / "logs" / "gpt_sovits.log").write_text("ModuleNotFoundError: no module named torch")
    proc = MagicMock(pid=1234)
    proc.poll.return_value = 1
    monkeypatch.setattr(run_server, "_spawn_sovits_process", MagicMock(return_value=proc))
    with pytest.raises(HTTPException) as error:
        await health.restart_sovits_endpoint(None)
    assert error.value.status_code == 502 and "完整解压" in error.value.detail


@pytest.mark.asyncio
async def test_restarts_are_serial_even_after_browser_disconnect(engine, monkeypatch):
    entered = asyncio.Event()
    complete = asyncio.Event()
    async def restart(*args):
        entered.set()
        # Bare wait: `complete` is always set in `finally`, and a wait_for task here would
        # need more loop turns on Python 3.10 than the release check below allows.
        await complete.wait()
        return {"status": "starting"}
    monkeypatch.setattr(health, "_restart_local_engine", restart)
    first = asyncio.create_task(health.restart_sovits_endpoint(None))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10.0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        with pytest.raises(HTTPException) as error:
            await health.restart_sovits_endpoint(None)
        assert error.value.status_code == 409
    finally:
        complete.set()
        # Let the shielded operation and its release callback finish.
        for _ in range(3):
            await asyncio.sleep(0)
    assert not health._engine_restart_lock.locked()
    assert (await health.restart_sovits_endpoint(None))["status"] == "starting"


@pytest.mark.asyncio
@pytest.mark.parametrize("poll, reachable, state", [(None, False, "starting"), (1, False, "failed"), (None, True, "ready")])
async def test_status_uses_reachability_and_process_liveness(engine, monkeypatch, poll, reachable, state):
    proc = MagicMock()
    proc.poll.return_value = poll
    monkeypatch.setattr(run_server, "_SPAWNED_SOVITS_PROC", proc)
    monkeypatch.setattr(run_server, "_SPAWNED_SOVITS_LAUNCH", EngineLaunch(proc, "127.0.0.1", 19230, "cpu", False))
    async def probe(*args):
        return SimpleNamespace(status="reachable" if reachable else "unreachable")
    monkeypatch.setattr(health, "_probe_gpt_sovits", probe)
    result = await health.engine_status_endpoint()
    assert result["state"] == state
    assert result["ready"] == reachable


@pytest.mark.asyncio
async def test_live_but_unresponsive_engine_does_not_claim_loading_forever(engine, monkeypatch):
    proc = MagicMock()
    proc.poll.return_value = None
    monkeypatch.setattr(run_server, "_SPAWNED_SOVITS_PROC", proc)
    monkeypatch.setattr(run_server, "_SPAWNED_SOVITS_LAUNCH", EngineLaunch(proc, "127.0.0.1", 19230, "cpu", False, 10.0))
    monkeypatch.setattr(run_server, "_SPAWNED_SOVITS_STARTED_AT", 10.0, raising=False)
    monkeypatch.setattr(run_server.time, "monotonic", lambda: 250.0)

    async def probe(*args):
        return SimpleNamespace(status="unreachable")

    monkeypatch.setattr(health, "_probe_gpt_sovits", probe)
    result = await health.engine_status_endpoint()
    assert result["state"] == "loading_slow"
    assert result["ready"] is False
    assert "尚未确认就绪" in result["message"]
    assert "gpt_sovits.log" in result["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["health", "request", "stream"])
async def test_engine_ready_via_client_traffic_is_not_called_loading_slow(engine, monkeypatch, via):
    import httpx
    from galgame2voice.services.gpt_sovits_client import GptSovitsClient
    proc = MagicMock(); proc.poll.return_value = None
    monkeypatch.setattr(run_server, "_SPAWNED_SOVITS_PROC", proc)
    monkeypatch.setattr(run_server, "_SPAWNED_SOVITS_LAUNCH", EngineLaunch(proc, "127.0.0.1", 19230, "cpu", False, 10.0))
    monkeypatch.setattr(run_server.time, "monotonic", lambda: 250.0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True}))) as hc:
        client = GptSovitsClient(base_url="http://127.0.0.1:19230", client=hc)
        if via == "health": assert (await client.check_health())["connected"] is True
        elif via == "request": assert await client.control("status") == {"ok": True}
        else: await client._produce_stream_tts_chunks(hc, "http://127.0.0.1:19230/tts", {}, asyncio.Queue(), object(), None, 4096)
    monkeypatch.setattr(health, "_probe_gpt_sovits", lambda *a: asyncio.sleep(0, SimpleNamespace(status="unreachable")))
    result = await health.engine_status_endpoint()
    assert result["state"] == "checking" and result["ready"] is False and result["was_ready"] is True
    assert "此前已就绪" in result["message"]


@pytest.mark.requires_piped_subprocess
def test_engine_startup_output_is_visible_before_process_exit(engine, monkeypatch):
    root, directory = engine
    (root / "logs").mkdir()
    (directory / "api_v2.py").write_text("import time\nprint('engine-started')\ntime.sleep(20)\n")
    monkeypatch.setattr(run_server, "PROJECT_ROOT", root)
    monkeypatch.setattr(run_server, "find_engine_python", lambda _: Path(sys.executable))
    monkeypatch.setattr(run_server, "write_sovits_yaml_config", lambda *args, **kwargs: None)
    monkeypatch.setattr(run_server, "build_gpt_sovits_env", lambda *args, **kwargs: os.environ.copy())
    monkeypatch.setattr(run_server, "setup_windows_job_object", lambda: None)
    monkeypatch.setattr(run_server, "assign_process_to_job", lambda _: False)
    monkeypatch.setattr(run_server, "_SPAWNED_SOVITS_STARTED_AT", None)
    proc = run_server._spawn_sovits_process(directory, "127.0.0.1", 19230, False)
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if "engine-started" in (root / "logs/gpt_sovits.log").read_text(encoding="utf-8"):
                break
            time.sleep(0.05)
        else:
            pytest.fail("Engine startup output stayed buffered while the process was alive")
        assert proc.poll() is None
        assert run_server._SPAWNED_SOVITS_STARTED_AT is not None
        assert run_server._SPAWNED_SOVITS_LAUNCH.process is proc
        assert run_server._SPAWNED_SOVITS_LAUNCH.port == 19230
        assert run_server._SPAWNED_SOVITS_LAUNCH.started_at == run_server._SPAWNED_SOVITS_STARTED_AT
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_engine_numba_cache_uses_writable_application_data(engine, monkeypatch):
    root, directory = engine
    monkeypatch.setattr(run_server, "PROJECT_ROOT", root)
    monkeypatch.delenv("NUMBA_CACHE_DIR", raising=False)
    environment = run_server.build_gpt_sovits_env(directory)
    cache = Path(environment["NUMBA_CACHE_DIR"])
    assert cache.is_relative_to(root / "data")
    assert not cache.is_relative_to(directory)
    assert cache.is_dir()
    (cache / "write-probe").write_text("ok")
    for key in ("TEMP", "TMP", "TMPDIR"):
        temporary = Path(environment[key])
        assert temporary.is_relative_to(root / "data")
        assert not temporary.is_relative_to(directory)
        assert temporary.is_dir()


def test_failed_application_startup_keeps_nonzero_exit(engine, monkeypatch):
    import uvicorn
    root, directory = engine
    monkeypatch.setattr(run_server, "PROJECT_ROOT", root)
    monkeypatch.setattr(run_server, "_WINDOWS_JOB_HANDLE", None)
    monkeypatch.setattr(run_server, "setup_windows_job_object", lambda: None)
    monkeypatch.setattr(run_server, "setup_signal_handlers", lambda: None)
    monkeypatch.setattr(run_server.atexit, "register", lambda *args: None)
    monkeypatch.setattr(run_server, "check_python_environment", lambda: True)
    monkeypatch.setattr(run_server, "run_hardware_diagnostics", lambda: {})
    for key in (
        "GALGAME2VOICE_PORT", "PORT", "GALGAME_PORT",
        "GALGAME2VOICE_HOST", "HOST", "GALGAME_HOST",
    ):
        if key not in os.environ:
            monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)
    def failed(*args, **kwargs):
        raise SystemExit(3)
    monkeypatch.setattr(uvicorn, "Config", MagicMock())
    server = MagicMock()
    server.run.side_effect = failed
    monkeypatch.setattr(uvicorn, "Server", lambda config: server)
    with pytest.raises(SystemExit) as error:
        run_server.main(["--no-engine", "--no-browser", "--host", "127.0.0.1", "--port", "0"])
    assert error.value.code == 3


def test_engine_guidance_quotes_only_names_the_settings_page_shows():
    """Guidance tells the user which tab, button or option to use, quoting its name in 「」.

    The tab was renamed from 语音与推理 to 语音服务, and messages kept the old name. Each
    quoted name (each step of 「设置中心 → 语音服务」) must be text the page shows.
    """
    repo = Path(__file__).resolve().parents[1]
    page = re.sub(r"<!--.*?-->", " ", (repo / "frontend" / "index.html").read_text(encoding="utf-8"), flags=re.S)
    visible = re.sub(r"<[^>]+>", " ", page)
    sources = [repo / "galgame2voice" / "routers" / "health.py", repo / "galgame2voice" / "routers" / "common.py",
               repo / "galgame2voice" / "services" / "engine_recovery.py",
               repo / "galgame2voice" / "services" / "sovits_installation.py"]
    quoted = {step.strip() for source in sources
              for name in re.findall(r"「([^」]+)」", source.read_text(encoding="utf-8"))
              for step in name.split("→")}
    # 「文档」 is the Windows Documents folder, not part of the page; the other is a command to run.
    assert sorted(name for name in quoted - {"文档", "python api_v2.py -a 127.0.0.1 -p 9880"} if name not in visible) == []


@pytest.mark.asyncio
async def test_restart_invalid_sovits_url_returns_chinese_guidance(monkeypatch):
    async def bad_resolve():
        raise ValueError("invalid GPT-SoVITS URL scheme '' (source: env): must be http or https")

    monkeypatch.setattr(health, "resolve_effective_sovits_endpoint", bad_resolve)
    with pytest.raises(HTTPException) as exc_info:
        await health.restart_sovits_endpoint(None)
    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "语音引擎服务地址无效。请在「语音服务」填写以 http:// 或 https:// 开头的完整地址并保存。"
    assert "invalid GPT-SoVITS URL" not in exc_info.value.detail


@pytest.mark.asyncio
@pytest.mark.parametrize(("port", "expected", "forbidden"), [(9880, "9881", "改回"), (19230, "改回 http://127.0.0.1:9880", "9881")])
async def test_restart_on_a_port_held_by_another_program_does_not_call_it_an_engine(engine, monkeypatch, port, expected, forbidden):
    """A busy port whose server does not answer like api_v2 must not be reported as a running engine."""
    monkeypatch.setattr(health, "resolve_effective_sovits_endpoint", AsyncMock(return_value=parse_sovits_endpoint(f"http://127.0.0.1:{port}", source="db")))
    monkeypatch.setattr(run_server, "is_port_in_use", lambda *args: True)
    monkeypatch.setattr(health, "_answers_like_sovits", AsyncMock(return_value=False))
    spawn = MagicMock()
    monkeypatch.setattr(run_server, "_spawn_sovits_process", spawn)
    with pytest.raises(HTTPException) as error:
        await health.restart_sovits_endpoint(None)
    assert error.value.status_code == 409
    assert "不是语音引擎" in error.value.detail and "保存全局配置" in error.value.detail
    assert expected in error.value.detail and forbidden not in error.value.detail and "其他窗口" not in error.value.detail
    spawn.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("status_code", "expected"), [(400, True), (200, True), (404, False)])
async def test_answers_like_sovits_reads_the_control_endpoint(monkeypatch, status_code, expected):
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(status_code)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(health.httpx, "AsyncClient",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    assert await health._answers_like_sovits("http://127.0.0.1:8080/") is expected
    assert seen == ["/control"]



@pytest.mark.skipif(sys.platform == "win32", reason="Windows players are pointed at the runtime package")
def test_source_engine_on_host_python_is_not_told_to_get_the_windows_package(engine, monkeypatch, capsys):
    # GPT-SoVITS cloned from git with its own conda/venv outside the folder, started from the settings page.
    from galgame2voice.services import engine_supervisor
    root, directory = engine
    (directory / "api_v2.py").write_text("import g2v_missing_engine_dependency\n")
    for module in (run_server, engine_supervisor):
        for name in ("_SPAWNED_SOVITS_PROC", "_SPAWNED_SOVITS_STARTED_AT", "_SPAWNED_SOVITS_LAUNCH"):
            monkeypatch.setattr(module, name, None, raising=False)
    proc, _ = engine_supervisor._launch_sovits_process(
        directory, "127.0.0.1", 19881, False, device="cpu", project_root=root, warn_missing_runtime=True
    )
    proc.wait(timeout=60)
    console = capsys.readouterr().out
    assert "runtime" not in console and "集成包" not in console, console
    assert "「python api_v2.py -a 127.0.0.1 -p 9880」" in console
    log = root / "logs" / "gpt_sovits.log"
    assert "g2v_missing_engine_dependency" in log.read_text(encoding="utf-8")
    message = engine_failure_message(log)
    assert "runtime" not in message and "集成包" not in message, message
    assert "「python api_v2.py -a 127.0.0.1 -p 9880」" in message and "语音服务地址" in message
