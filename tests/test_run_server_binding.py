"""The launcher syncs CLI host/port to every env alias and Settings, and refuses unauthenticated public binds."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import threading
from unittest.mock import MagicMock
import pytest
import uvicorn

from galgame2voice.config import get_settings
from galgame2voice.main import _init_logging_and_safety
from galgame2voice.utils import windows_runtime
from scripts import run_server
import scripts.run_server as rs


HOST_KEYS = ("GALGAME2VOICE_HOST", "HOST", "GALGAME_HOST")
PORT_KEYS = ("GALGAME2VOICE_PORT", "PORT", "GALGAME_PORT")
SERVE = ["--no-engine", "--no-browser"]


def _clear_env(monkeypatch, *keys):
    for key in keys:
        if key not in os.environ:
            monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)


def _exit_code(argv):
    with pytest.raises(SystemExit) as exc:
        run_server.main(argv)
    return exc.value.code


@pytest.fixture
def isolated_launcher_env(tmp_path, monkeypatch):
    for name in ("data", "logs", "audio"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(run_server, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(run_server, "check_python_environment", lambda: True)
    monkeypatch.setattr(run_server, "run_hardware_diagnostics", lambda: {})
    monkeypatch.setattr(run_server, "setup_windows_job_object", lambda: None)
    monkeypatch.setattr(run_server, "setup_signal_handlers", lambda: None)
    monkeypatch.setattr(run_server, "disable_console_quick_edit", lambda: None)
    monkeypatch.setattr(run_server, "cleanup_subprocesses", lambda: None)
    monkeypatch.setattr(run_server, "auto_open_browser", lambda *args, **kwargs: None)
    monkeypatch.setattr(run_server.atexit, "register", lambda *args: None)
    # setenv("") first records NOTSET, so run_server's direct os.environ writes are rolled back too.
    _clear_env(monkeypatch, *HOST_KEYS, *PORT_KEYS, "GALGAME2VOICE_AUTH_DISABLED", "AUTH_DISABLED",
               "GALGAME2VOICE_PROJECT_ROOT", "PROJECT_ROOT")
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    try:
        yield tmp_path
    finally:
        import logging
        root_logger = logging.getLogger()
        for handler in list(root_logger.handlers):
            if isinstance(handler, logging.FileHandler):
                handler.close()
                root_logger.removeHandler(handler)
        get_settings.cache_clear()


def _setup_mock_uvicorn(monkeypatch, sockname):
    """Fake the socket reservation and uvicorn.Server.run; capture the Settings the app would start with."""
    mock_socket = MagicMock()
    mock_socket.getsockname.return_value = sockname
    monkeypatch.setattr(run_server, "reserve_available_socket", lambda port, host=None: mock_socket)
    captured = {}
    def simulate_uvicorn_run(*args, **kwargs):
        settings = get_settings()
        captured["settings"] = settings
        try:
            _init_logging_and_safety(settings)
        except Exception as exc:
            captured["safety_error"] = exc
            raise
    server = MagicMock(started=True)
    server.run.side_effect = simulate_uvicorn_run
    monkeypatch.setattr(uvicorn, "Config", MagicMock())
    monkeypatch.setattr(uvicorn, "Server", lambda config: server)
    return captured


def test_public_bind_without_auth_fails_safety_guard_even_with_early_cache_warmup(
    isolated_launcher_env, monkeypatch, capsys
):
    """An early get_settings() warmup must not let 0.0.0.0 without auth past the guard."""
    assert get_settings().host == "127.0.0.1"
    captured = _setup_mock_uvicorn(monkeypatch, ("0.0.0.0", 8080))
    # Default auth_disabled=True: refused before engine or server start, in Chinese, without a traceback.
    assert _exit_code([*SERVE, "--host", "0.0.0.0", "--port", "8080"]) == 2, "Expected the launcher to refuse the public bind"
    assert "settings" not in captured, "uvicorn must not start"
    out = capsys.readouterr().out
    assert "GALGAME2VOICE_AUTH_DISABLED=0" in out
    assert "--host" in out
    assert "启动失败" not in out and "FATAL" not in out
    # The app's own guard still sees the synced host and rejects it as a backstop.
    settings = get_settings()
    assert settings.host == "0.0.0.0"
    with pytest.raises(RuntimeError, match="FATAL: Application is configured to listen on '0.0.0.0'"):
        _init_logging_and_safety(settings)


def test_cli_host_overrides_stale_high_priority_env_alias(
    isolated_launcher_env, monkeypatch
):
    """CLI --host 0.0.0.0 overrides GALGAME2VOICE_HOST=127.0.0.1 and reaches Settings."""
    for key in HOST_KEYS:
        monkeypatch.setenv(key, "127.0.0.1")
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
    captured = _setup_mock_uvicorn(monkeypatch, ("0.0.0.0", 8080))
    assert _exit_code([*SERVE, "--host", "0.0.0.0", "--port", "8080"]) == 0
    assert captured["settings"].host == "0.0.0.0"
    for key in HOST_KEYS:
        assert os.environ[key] == "0.0.0.0"


@pytest.mark.parametrize("bound_port", [8080, 8081])
def test_loopback_bind_passes_and_bound_port_reaches_settings(isolated_launcher_env, monkeypatch, bound_port):
    """Loopback with auth disabled passes the guard; a fallback port (8081) is what Settings sees."""
    captured = _setup_mock_uvicorn(monkeypatch, ("127.0.0.1", bound_port))
    assert _exit_code([*SERVE, "--host", "127.0.0.1", "--port", "8080"]) == 0
    assert captured["settings"].host == "127.0.0.1"
    assert captured["settings"].port == bound_port
    for key in PORT_KEYS:
        assert os.environ[key] == str(bound_port)


class TestServerLauncherCLI:
    @pytest.fixture(autouse=True)
    def _isolate_launcher_cli_env(self, monkeypatch):
        _clear_env(monkeypatch, *PORT_KEYS, *HOST_KEYS, "GALGAME_NO_BROWSER")

    @pytest.mark.parametrize(("argv", "host", "port", "no_browser", "check_only"), [
        pytest.param([], "127.0.0.1", 8080, False, False, id="defaults"),
        pytest.param(["--host", "0.0.0.0", "--port", "9090", "--no-browser", "--check-only"], "0.0.0.0", 9090, True, True, id="custom_values"),
    ])
    def test_parse_args_defaults_and_custom_values(self, argv, host, port, no_browser, check_only):
        args = rs.parse_args(argv)
        assert args.host == host
        assert args.port == port
        assert args.no_browser is no_browser
        assert args.check_only is check_only

    @pytest.mark.parametrize("port", ["70000", "-1", "abc"])
    def test_parse_args_rejects_a_port_outside_the_tcp_range(self, port, capsys):
        with pytest.raises(SystemExit) as exc:
            rs.parse_args(["--port", port])
        assert exc.value.code == 2
        assert "端口应" in capsys.readouterr().err

    def test_parse_args_ignores_an_out_of_range_env_port(self, monkeypatch):
        monkeypatch.setenv("PORT", "70000")
        assert rs.parse_args([]).port == 8080

    def test_parse_args_env_overrides(self, monkeypatch):
        monkeypatch.setenv("GALGAME_PORT", "9999")
        monkeypatch.setenv("GALGAME_HOST", "0.0.0.0")
        monkeypatch.setenv("GALGAME_NO_BROWSER", "1")
        args = rs.parse_args([])
        assert args.port == 9999
        assert args.host == "0.0.0.0"
        assert args.no_browser is True

    def test_parse_args_reads_host_and_port_from_dotenv(self, tmp_path, monkeypatch):
        # Settings reads GALGAME2VOICE_HOST/PORT from .env, so the launcher must bind there too.
        (tmp_path / ".env").write_text(
            "galgame2voice_port=9123\nGALGAME2VOICE_HOST=127.0.0.2\n", encoding="utf-8",
        )
        import galgame2voice.config as config_module
        monkeypatch.setattr(config_module, "get_install_root", lambda: tmp_path)
        monkeypatch.chdir(tmp_path)
        args = rs.parse_args([])
        assert args.port == 9123
        assert args.host == "127.0.0.2"
        # A real environment variable still outranks the file, as in Settings.
        monkeypatch.setenv("PORT", "9200")
        assert rs.parse_args([]).port == 9200

    def test_parse_args_ignores_unusable_dotenv_port(self, tmp_path, monkeypatch):
        (tmp_path / ".env").write_text("GALGAME2VOICE_PORT=abc\n", encoding="utf-8")
        import galgame2voice.config as config_module
        monkeypatch.setattr(config_module, "get_install_root", lambda: tmp_path)
        monkeypatch.chdir(tmp_path)
        assert rs.parse_args([]).port == 8080

    def test_parse_args_env_alias_precedence(self, monkeypatch):
        # GALGAME2VOICE_* beats the bare name, which beats GALGAME_*.
        for key, value in zip(PORT_KEYS[::-1], ("9999", "8888", "7777"), strict=True):
            monkeypatch.setenv(key, value)
        assert rs.parse_args([]).port == 7777
        monkeypatch.delenv("GALGAME2VOICE_PORT")
        assert rs.parse_args([]).port == 8888
        for key, value in zip(HOST_KEYS[::-1], ("192.168.1.1", "10.0.0.1", "172.16.0.1"), strict=True):
            monkeypatch.setenv(key, value)
        assert rs.parse_args([]).host == "172.16.0.1"
        monkeypatch.delenv("GALGAME2VOICE_HOST")
        assert rs.parse_args([]).host == "10.0.0.1"

    @pytest.mark.parametrize(("env_ok", "exit_code"), [
        pytest.param(True, 0, id="success"),
        pytest.param(False, 1, id="env_failure"),
    ])
    def test_main_check_only(self, monkeypatch, env_ok, exit_code):
        monkeypatch.setattr(rs, "check_python_environment", lambda: env_ok)
        monkeypatch.setattr(rs, "run_hardware_diagnostics", lambda: {"has_nvidia": False})
        with pytest.raises(SystemExit) as exc_info:
            rs.main(["--check-only"])
        assert exc_info.value.code == exit_code


_REAL_SETUP_SIGNAL_HANDLERS = run_server.setup_signal_handlers


def test_stop_by_signal_is_reported_as_normal_stop_not_startup_failure(
    isolated_launcher_env, monkeypatch, capsys
):
    """kill / docker stop / closing the run.sh terminal is a normal stop, not 「启动失败」."""
    import signal
    handlers = {}
    monkeypatch.setattr(signal, "signal", lambda sig, handler: handlers.__setitem__(sig, handler))
    monkeypatch.setattr(run_server, "setup_signal_handlers", _REAL_SETUP_SIGNAL_HANDLERS)
    _setup_mock_uvicorn(monkeypatch, ("127.0.0.1", 8080))
    server = uvicorn.Server(None)
    # uvicorn re-raises the signal it captured after a clean shutdown; that reaches our handler.
    server.run.side_effect = lambda *args, **kwargs: handlers[signal.SIGTERM](signal.SIGTERM, None)
    assert _exit_code([*SERVE, "--port", "8080"]) == 128 + signal.SIGTERM
    out = capsys.readouterr().out
    assert "启动失败" not in out
    assert "正常停止" in out


@pytest.mark.parametrize(("ctrl_type", "expected_waits"), [
    pytest.param(2, [rs._CONSOLE_EXIT_SAVE_SECONDS], id="ctrl_close"),
    pytest.param(5, [rs._CONSOLE_EXIT_SAVE_SECONDS], id="ctrl_logoff"),
    pytest.param(6, [rs._CONSOLE_EXIT_SAVE_SECONDS], id="ctrl_shutdown"),
    pytest.param(0, [], id="ctrl_c"),
    pytest.param(1, [], id="ctrl_break"),
])
def test_console_control_events_save_only_on_exit(monkeypatch, ctrl_type, expected_waits):
    waits = []
    monkeypatch.setattr(rs, "stop_active_turns", lambda timeout: waits.append(timeout) or True)
    # Returning False lets Windows go on ending the process after the save.
    assert rs._on_console_control(ctrl_type) is False
    assert waits == expected_waits
    assert 0 < rs._CONSOLE_EXIT_SAVE_SECONDS < 5


def test_console_handler_never_raises_into_windows(monkeypatch):
    def broken(timeout):
        raise RuntimeError("synthetic")
    monkeypatch.setattr(rs, "stop_active_turns", broken)
    assert rs._on_console_control(2) is False


@pytest.mark.skipif(os.name != "nt", reason="Windows console API")
def test_console_close_handler_is_registered_on_windows(monkeypatch):
    monkeypatch.setattr(rs, "_CONSOLE_CTRL_HANDLER", None)
    rs.setup_console_close_handler()
    routine = rs._CONSOLE_CTRL_HANDLER
    try:
        assert routine is not None
    finally:
        if routine is not None:
            rs.kernel32().SetConsoleCtrlHandler(routine, False)


@contextmanager
def _busy_port(payload: bytes | None):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if payload is not None:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(payload)
        def log_message(self, *args): return
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield server.server_address[1]
        finally:
            server.shutdown()


def test_frozen_launcher_stops_when_galgame2voice_holds_port(isolated_launcher_env, monkeypatch, capsys):
    monkeypatch.setattr(rs.sys, "frozen", True, raising=False)
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
    monkeypatch.setattr(rs, "ensure_gpt_sovits_running", engine := MagicMock())
    captured = _setup_mock_uvicorn(monkeypatch, ("0.0.0.0", 8081))
    with _busy_port(b'{"status":"ok","app":"galgame2voice"}') as port, pytest.raises(SystemExit) as exc:
        rs.main(["--no-browser", "--host", "0.0.0.0", "--port", str(port)])
    assert exc.value.code == 1 and f"端口 {port} 上已经有另一个 Galgame2Voice" in capsys.readouterr().out
    assert not engine.called and "settings" not in captured


@pytest.mark.parametrize("payload", [None, b'{"status":"ok","app":"other"}'])
def test_frozen_launcher_switches_port_when_holder_is_other(isolated_launcher_env, monkeypatch, payload):
    monkeypatch.setattr(rs.sys, "frozen", True, raising=False)
    captured = _setup_mock_uvicorn(monkeypatch, ("127.0.0.1", 8081))
    with _busy_port(payload) as port, pytest.raises(SystemExit) as exc:
        rs.main(["--no-engine", "--no-browser", "--port", str(port)])
    assert exc.value.code == 0 and captured["settings"].port == 8081


_REAL_DISABLE_CONSOLE_QUICK_EDIT = run_server.disable_console_quick_edit


def test_launcher_disables_console_quick_edit_before_serving(isolated_launcher_env, monkeypatch):
    events = []
    def get_mode(handle, mode_ptr):
        assert handle == 0x1_0000_0054
        mode_ptr[0] = 0x0147
        return 1
    api = MagicMock(
        GetStdHandle=MagicMock(side_effect=lambda std_id: 0x1_0000_0054 if std_id == -10 else None),
        GetConsoleMode=get_mode,
        SetConsoleMode=lambda handle, mode: events.append(("set_mode", handle, mode)) or 1,
    )
    monkeypatch.setattr(windows_runtime.sys, "platform", "win32")
    monkeypatch.setattr(windows_runtime, "kernel32", lambda: api)
    monkeypatch.setattr(run_server.desktop_instance, "DesktopInstance", lambda root: MagicMock(acquire=lambda: True))
    monkeypatch.setattr(run_server, "setup_console_close_handler", lambda: None)
    monkeypatch.setattr(run_server, "disable_console_quick_edit", _REAL_DISABLE_CONSOLE_QUICK_EDIT)
    _setup_mock_uvicorn(monkeypatch, ("127.0.0.1", 8080))
    uvicorn.Server(None).run.side_effect = lambda **kwargs: events.append(("serve",))
    assert _exit_code([*SERVE, "--host", "127.0.0.1", "--port", "8080"]) == 0
    assert events == [("set_mode", 0x1_0000_0054, 0x0187), ("serve",)]


def test_disable_console_quick_edit_skips_non_console_stdin(monkeypatch):
    api = MagicMock(GetStdHandle=MagicMock(return_value=0x54), GetConsoleMode=MagicMock(return_value=0))
    monkeypatch.setattr(windows_runtime.sys, "platform", "win32")
    monkeypatch.setattr(windows_runtime, "kernel32", lambda: api)
    windows_runtime.disable_console_quick_edit()
    api.GetStdHandle.assert_called_once_with(-10)
    api.SetConsoleMode.assert_not_called()
