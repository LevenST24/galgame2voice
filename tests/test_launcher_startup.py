"""What the player sees when the launcher (scripts/run_server.py) starts the app."""

import builtins
from contextlib import contextmanager
import errno
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import signal
import socket
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock
import venv

import pytest
import uvicorn

from galgame2voice import runtime_paths
from galgame2voice.config import get_settings
from galgame2voice.main import _init_logging_and_safety
from scripts import desktop_instance, launcher_address, run_server

ROOT = Path(__file__).resolve().parents[1]
HOST_KEYS = ("GALGAME2VOICE_HOST", "HOST", "GALGAME_HOST")
PORT_KEYS = ("GALGAME2VOICE_PORT", "PORT", "GALGAME_PORT")
SAFETY_STEPS = ("setup_windows_job_object", "setup_signal_handlers", "setup_console_close_handler",
                "disable_console_quick_edit")
REAL_SIGNAL_SETUP = run_server.setup_signal_handlers


def forget_env(monkeypatch, *names):
    """Unset the variables and also undo what the launcher itself writes to them."""
    for name in names:
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)


@pytest.fixture
def launch(tmp_path, monkeypatch, capsys):
    """Run the launcher on an empty install folder; only the web server behind it is replaced."""
    monkeypatch.setattr(run_server, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(run_server, "check_python_environment", lambda: True)
    monkeypatch.setattr(run_server, "run_hardware_diagnostics", dict)
    for name in SAFETY_STEPS:
        monkeypatch.setattr(run_server, name, MagicMock())
    monkeypatch.setattr(run_server, "atexit", MagicMock())
    monkeypatch.setattr(run_server, "auto_open_browser", MagicMock())
    monkeypatch.setattr(launcher_address, "_detect_lan_ipv4", lambda: ["192.168.1.23"])
    forget_env(monkeypatch, *HOST_KEYS, *PORT_KEYS, "GALGAME2VOICE_AUTH_DISABLED", "AUTH_DISABLED",
               "GALGAME2VOICE_CONSOLE_TOKEN", "CONSOLE_TOKEN", "GALGAME2VOICE_PROFILE", "GALGAME_NO_BROWSER")
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    server = MagicMock(started=True)
    monkeypatch.setattr(uvicorn, "Config", MagicMock())
    monkeypatch.setattr(uvicorn, "Server", lambda config: server)

    def run(*argv):
        with pytest.raises(SystemExit) as stopped:
            run_server.main(["--no-engine", *argv])
        return stopped.value.code, capsys.readouterr().out

    run.server, run.root = server, tmp_path
    yield run
    get_settings.cache_clear()


def test_start_takes_a_free_port_publishes_it_and_opens_the_browser(launch):
    seen = {}

    def serve(sockets):
        port = sockets[0].getsockname()[1]
        address = json.loads((launch.root / "data" / "desktop_instance.json").read_text(encoding="utf-8"))
        seen.update(port=port, published=address["port"], settings=get_settings().port)
        assert (launch.root / "data" / "active_port.txt").read_text(encoding="utf-8") == str(port)

        assert os.environ["GALGAME2VOICE_PROFILE"] == "1" and (launch.root / "logs").is_dir()
        for name in SAFETY_STEPS:
            getattr(run_server, name).assert_called_once_with()
        run_server.atexit.register.assert_called_once_with(run_server.cleanup_subprocesses)

    launch.server.run.side_effect = serve
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        wanted = busy.getsockname()[1]
        code, out = launch("--port", str(wanted), "--profile")
    assert code == 0 and "已自动切换至可用端口" in out
    assert seen["port"] != wanted and seen["port"] == seen["published"] == seen["settings"]
    run_server.auto_open_browser.assert_called_once_with(seen["port"], host="127.0.0.1")
    assert not (launch.root / "data" / "desktop_instance.json").exists()
    assert not (launch.root / "galgame2voice.pid").exists()


def test_lan_start_needs_the_token_and_shows_the_address_for_the_phone(launch, monkeypatch):
    code, out = launch("--no-browser", "--host", "0.0.0.0", "--port", "0")
    assert code == 2 and "GALGAME2VOICE_AUTH_DISABLED=0" in out and "--host" in out
    launch.server.run.assert_not_called()
    # The app has its own guard behind the launcher's.
    with pytest.raises(RuntimeError, match="configured to listen on '0.0.0.0'"):
        _init_logging_and_safety(get_settings())

    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
    code, out = launch("--no-browser", "--host", "0.0.0.0", "--port", "0")
    assert code == 0 and "http://192.168.1.23:" in out and f"data{os.sep}.console_token" in out
    monkeypatch.setenv("GALGAME2VOICE_CONSOLE_TOKEN", "my-token")
    assert ".console_token" not in launch("--no-browser", "--host", "0.0.0.0", "--port", "0")[1]


def test_a_normal_stop_is_not_reported_as_a_failed_start(launch, monkeypatch):
    handlers = {}
    monkeypatch.setattr(signal, "signal", handlers.__setitem__)
    monkeypatch.setattr(run_server, "setup_signal_handlers", REAL_SIGNAL_SETUP)
    launch.server.run.side_effect = lambda **_kwargs: handlers[signal.SIGTERM](signal.SIGTERM, None)
    code, out = launch("--no-browser", "--port", "0")
    assert code == 128 + signal.SIGTERM and "正常停止" in out and "启动失败" not in out
    launch.server.run.side_effect = KeyboardInterrupt
    code, out = launch("--no-browser", "--port", "0")
    assert code == 0 and "正常停止" in out


def test_failed_start_says_what_to_do(launch, monkeypatch):
    monkeypatch.setattr(run_server.sys, "frozen", True, raising=False)
    launch.server.started = False
    code, out = launch("--no-browser", "--port", "0")
    assert code == 3 and "[启动失败]" in out and "数据恢复.bat" in out
    launch.server.run.side_effect = RuntimeError("synthetic")
    code, out = launch("--no-browser", "--port", "0")
    assert code == 1 and "synthetic" in out

    free = 10 * 1024 * 1024
    monkeypatch.setattr(runtime_paths.shutil, "disk_usage", lambda _path: SimpleNamespace(free=free))
    full = MagicMock(side_effect=OSError(errno.ENOSPC, "full"))
    monkeypatch.setattr(desktop_instance, "write_instance_address", full)
    launch.server.run.side_effect = None
    code, out = launch("--no-browser", "--port", "0")
    assert code == 3 and "磁盘" in out and "清理" in out and "数据恢复.bat" not in out


@contextmanager
def web_server(status=200, body=b"", location=None):
    """A program on a local port that answers the health and engine checks with this status."""
    paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            self.send_response(200 if self.path == location else status)
            if location:
                self.send_header("Location", location)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield server.server_address[1], paths
        finally:
            server.shutdown()


def test_portable_start_refuses_a_port_held_by_another_copy_only(launch, monkeypatch):
    monkeypatch.setattr(run_server.sys, "frozen", True, raising=False)
    with web_server(body=b'{"status":"ok","app":"galgame2voice"}') as (port, _):
        code, out = launch("--no-browser", "--port", str(port))
    assert code == 1 and f"端口 {port} 上已经有另一个 Galgame2Voice" in out
    launch.server.run.assert_not_called()
    with web_server(body=b"not json") as (port, _):
        assert launch("--no-browser", "--port", str(port))[0] == 0


def test_second_launch_while_the_first_is_still_starting_does_not_start_twice(launch, monkeypatch):
    monkeypatch.setattr(desktop_instance, "sleep", lambda _delay: None)
    monkeypatch.setattr(desktop_instance, "monotonic", iter([0.0, 0.0, 9.0]).__next__)
    first = desktop_instance.DesktopInstance(launch.root)
    assert first.acquire()
    try:
        code, out = launch("--no-browser")
    finally:
        first.close()
    assert code == 0 and "正在准备网页" in out
    launch.server.run.assert_not_called()


@pytest.mark.parametrize("env_ok", [True, False])
def test_check_only_reports_without_starting(launch, monkeypatch, env_ok):
    monkeypatch.setattr(run_server, "check_python_environment", lambda: env_ok)
    code, out = launch("--check-only")
    assert code == (0 if env_ok else 1) and ("巡检通过" if env_ok else "巡检失败") in out
    launch.server.run.assert_not_called()


def test_port_and_help_arguments(launch, monkeypatch, capsys):
    for port in ("70000", "abc"):
        assert launch("--port", port)[0] == 2
    assert "端口应" in _stderr_of(capsys, "--port", "-1")
    monkeypatch.setenv("PORT", "70000")  # an unusable variable or .env line falls back to the default
    assert run_server.parse_args([]).port == 8080
    monkeypatch.delenv("PORT")
    monkeypatch.setattr("galgame2voice.config.get_install_root", lambda: launch.root)
    monkeypatch.chdir(launch.root)
    for line, port in (("GALGAME2VOICE_PORT=abc", 8080), ("GALGAME2VOICE_PORT=8123", 8123)):
        (launch.root / ".env").write_text(line, encoding="utf-8")
        assert run_server.parse_args([]).port == port
    code, out = launch("--help")
    assert code == 0 and out.startswith("用法：") and "GALGAME_NO_BROWSER=1" in out and "show this help" not in out


def _stderr_of(capsys, *argv):
    with pytest.raises(SystemExit):
        run_server.parse_args(list(argv))
    return capsys.readouterr().err


READY = (200, b'{"app":"galgame2voice","status":"ok"}')


@pytest.mark.parametrize(("responses", "browser_works", "opened"), [
    ([(503, b"")] * 40 + [READY], True, True),
    ([(200, b'{"app":"another-app","status":"ok"}'), (200, b"not json"), READY], False, True),
    ([(503, b"")] * 205, True, False),
], ids=["slow-start", "other-app-first-and-no-browser", "never-ready"])
def test_browser_opens_once_the_app_itself_answers(monkeypatch, capsys, responses, browser_works, opened):
    seconds, answers = [0.0], iter(responses)
    clock = SimpleNamespace(monotonic=lambda: seconds[0], sleep=lambda delay: seconds.append(seconds.pop() + delay))
    monkeypatch.setattr(run_server, "time", clock)

    def connect(*_args, **_kwargs):
        connection = MagicMock()
        response = connection.getresponse.return_value
        response.status, response.read.return_value = next(answers)
        return connection

    monkeypatch.setattr(http.client, "HTTPConnection", connect)
    monkeypatch.setattr(run_server.webbrowser, "open", browser := MagicMock(return_value=browser_works))
    monkeypatch.setattr(run_server.threading, "Thread", lambda target, **_kwargs: SimpleNamespace(start=target))
    run_server.auto_open_browser(18080, host="127.0.0.1")
    assert browser.call_args_list == ([(("http://127.0.0.1:18080/",),)] if opened else [])
    assert ("手动访问：http://127.0.0.1:18080/" in capsys.readouterr().out) is not (opened and browser_works)
    if not opened:
        assert 60 <= seconds[0] < 61


@pytest.fixture
def broken_import(monkeypatch):
    """Make importing one module fail until fix() is called."""
    real_import, state = builtins.__import__, {"broken": True}

    def install(module, message="synthetic missing dependency"):
        def fake_import(name, *args, **kwargs):
            if name == module and state["broken"]:
                raise ImportError(message)
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)
        return lambda *args, **kwargs: state.update(broken=False)

    return install


def test_missing_package_is_installed_or_explained(tmp_path, monkeypatch, capsys, broken_import):
    root = tmp_path / "project with spaces"
    root.mkdir()
    monkeypatch.setattr(run_server, "PROJECT_ROOT", root)
    monkeypatch.setattr(run_server.sys, "frozen", False, raising=False)
    fix = broken_import("cryptography")
    assert not run_server.check_python_environment()
    out = capsys.readouterr().out
    assert "请手动运行" in out and sys.executable in out and "pip install cryptography" in out

    (root / "requirements.txt").write_text("cryptography\n", encoding="utf-8")
    for outcome, message in ((OSError("no network"), "安装失败"), (None, "仍无法"), (fix, "自动安装成功")):
        monkeypatch.setattr(run_server.subprocess, "run", install := MagicMock(side_effect=outcome))
        assert run_server.check_python_environment() is (outcome is fix)
        assert message in capsys.readouterr().out
        command = [sys.executable, "-m", "pip", "install", "-r", str(root / "requirements.txt")]
        install.assert_called_once_with(command, check=True)
    assert run_server.check_python_environment()


def test_portable_copy_in_a_deep_folder_is_told_to_move(monkeypatch, capsys, broken_import):
    broken_import("psutil", "DLL load failed while importing _psutil_windows")
    monkeypatch.setattr(run_server.sys, "frozen", True, raising=False)
    monkeypatch.setattr(run_server, "PROJECT_ROOT", Path("C:/") / ("深层目录" * 51) / "Galgame2Voice")
    assert not run_server.check_python_environment()
    out = capsys.readouterr().out
    assert "psutil" in out and "路径" in out and "_internal" in out


def test_python_39_gets_the_chinese_version_message_not_a_traceback(monkeypatch, capsys):
    monkeypatch.setattr(sys, "version_info", (3, 9, 13, "final", 0))
    monkeypatch.setattr(sys, "version", "3.9.13 (tags/v3.9.13:6de2ca5)")
    assert not run_server.check_python_environment()
    monkeypatch.setitem(sys.modules, "scripts.run_server", run_server)
    # On a real 3.9 importing this module fails, so the message has to come before it.
    monkeypatch.setitem(sys.modules, "galgame2voice.runtime_paths", None)
    with pytest.raises(SystemExit):
        runpy.run_path(run_server.__file__, run_name="__main__")
    assert capsys.readouterr().out.count("当前 Python 版本为 3.9.13，低于最低要求 (3.10+)") == 2


def test_source_start_without_its_packages_explains_the_recovery(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "scripts.run_server", run_server)
    monkeypatch.setitem(sys.modules, "pydantic_settings", None)
    monkeypatch.delitem(sys.modules, "galgame2voice.config")
    monkeypatch.setattr(run_server.subprocess, "run", MagicMock(side_effect=OSError("no network")))
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(run_server.__file__, run_name="__main__")
    out = capsys.readouterr().out
    assert stopped.value.code == 1 and "pydantic_settings" in out and "uv sync --frozen" in out


@pytest.mark.requires_piped_subprocess
@pytest.mark.skipif(sys.platform != "win32", reason="Windows launcher")
def test_start_bat_prefers_the_project_python_and_passes_the_arguments_on(tmp_path):
    folder = tmp_path / "launch ! folder"
    (folder / "scripts").mkdir(parents=True)
    shutil.copy2(ROOT / "启动.bat", folder / "启动.bat")
    report = "import json, sys\nprint('STARTED', json.dumps([sys.prefix != sys.base_prefix, *sys.argv[1:]]))\n"
    (folder / "scripts" / "run_server.py").write_text(report, encoding="utf-8")
    system32 = str(Path(os.environ["SYSTEMROOT"]) / "System32")
    for has_venv, path in ((False, f"{Path(sys.base_prefix)}{os.pathsep}{system32}"), (True, system32)):
        if has_venv:
            venv.EnvBuilder(with_pip=False).create(folder / ".venv")
        arguments = ["--gpt-sovits-dir", "with spaces"]
        result = subprocess.run(["cmd.exe", "/d", "/c", "call", str(folder / "启动.bat"), *arguments],
                                cwd=tmp_path, env={**os.environ, "PATH": path}, input="", capture_output=True,
                                encoding="utf-8", errors="replace", timeout=60)
        assert "STARTED " + json.dumps([has_venv, *arguments]) in result.stdout, result.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="Linux and macOS launcher")
@pytest.mark.parametrize("has_uv", [True, False])
def test_run_sh_repairs_its_environment_or_says_how(tmp_path, has_uv):
    system_path = f"/usr/bin{os.pathsep}/bin"
    if not has_uv and shutil.which("uv", path=system_path):
        pytest.skip("a system-wide uv would repair the environment")
    folder, tools = tmp_path / "checkout", tmp_path / "tools"
    (folder / ".venv" / "bin").mkdir(parents=True)
    tools.mkdir()
    shutil.copy2(ROOT / "run.sh", folder / "run.sh")
    os.symlink(sys.executable, tools / "python3")
    # An environment with neither the packages nor pip, as on Debian without python3-venv.
    commands = {folder / ".venv" / "bin" / "python": '[ "$1" = scripts/run_server.py ] && echo "STARTED $2"'}
    if has_uv:
        commands[tools / "uv"] = 'echo "uv $*"'
    for path, command in commands.items():
        path.write_text(f"#!/bin/sh\n{command}\n", encoding="utf-8")
        path.chmod(0o755)
    environment = {"PATH": f"{tools}{os.pathsep}{system_path}", "HOME": str(folder)}
    result = subprocess.run(["bash", str(folder / "run.sh"), "--cpu"], cwd=folder, env=environment,
                            capture_output=True, encoding="utf-8", timeout=60)
    if has_uv:
        assert result.returncode == 0 and "uv pip install -r" in result.stdout and "STARTED --cpu" in result.stdout
    else:
        assert result.returncode == 1 and "请删除 .venv" in result.stdout


def test_lan_address_lookup(monkeypatch):
    route = MagicMock()
    route.__enter__.return_value.getsockname.return_value = ("192.168.1.23", 50000)
    # Clash and sing-box put their adapter on 198.18.x.x; a phone cannot open that.
    names = [(0, 0, 6, "", (address, 0)) for address in ("198.18.0.1", "not-an-address", "192.168.3.4")]
    lookup = SimpleNamespace(AF_INET=socket.AF_INET, SOCK_DGRAM=socket.SOCK_DGRAM, SOCK_STREAM=socket.SOCK_STREAM,
                             socket=MagicMock(return_value=route), gethostname=lambda: "player-pc",
                             getaddrinfo=lambda *_args, **_kwargs: names)
    monkeypatch.setattr(launcher_address, "socket", lookup)
    assert launcher_address.lan_urls("0.0.0.0", 8080) == ["http://192.168.1.23:8080/", "http://192.168.3.4:8080/"]
    lookup.socket.side_effect = OSError("network unreachable")
    assert launcher_address.lan_urls("0.0.0.0", 8080) == ["http://192.168.3.4:8080/"]
    lookup.gethostname = MagicMock(side_effect=OSError("no name"))
    assert launcher_address.lan_urls("0.0.0.0", 8080) == []
    for host in ("127.0.0.1", "LOCALHOST", "::", "  "):
        assert launcher_address.lan_urls(host, 8080) == []
    for host, shown in (("192.168.1.50", "192.168.1.50"), ("2001:db8::1", "[2001:db8::1]"), ("my-pc", "my-pc")):
        assert launcher_address.lan_urls(host, 8080) == [f"http://{shown}:8080/"]


def test_low_vram_card_is_pointed_to_cpu_mode(monkeypatch, capsys):
    monkeypatch.setattr(run_server, "read_precision_cache", lambda root: None)
    monkeypatch.setattr(run_server, "detect_gpu_capability", lambda: (True, "NVIDIA GeForce GTX 1650", 1))
    monkeypatch.setattr(run_server, "get_gpu_vram_status", lambda: (4.0, 2.5))
    assert run_server.run_hardware_diagnostics()["has_nvidia"]
    out = capsys.readouterr().out
    assert "GTX 1650" in out and "设置中心 → 语音服务 → 计算方式" in out and "CPU 模式" in out


def test_launcher_window_can_print_any_character(monkeypatch):
    window = io.TextIOWrapper(io.BytesIO(), encoding="cp936")
    monkeypatch.setattr(run_server.sys, "platform", "win32")
    monkeypatch.setattr(run_server.sys, "stdout", window)
    run_server.configure_windows_console()
    window.write("栞 ♥")
    window.flush()
    assert window.buffer.getvalue().decode("utf-8") == "栞 ♥"


def test_closing_the_console_window_saves_the_replies_in_progress(monkeypatch):
    monkeypatch.setattr(run_server, "stop_active_turns", stop := MagicMock(side_effect=RuntimeError("synthetic")))
    assert run_server._on_console_control(0) is False  # Ctrl+C is left to Python
    stop.assert_not_called()
    assert run_server._on_console_control(2) is False
    stop.assert_called_once()
