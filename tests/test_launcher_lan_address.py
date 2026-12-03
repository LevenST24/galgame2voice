"""LAN addresses the launcher prints so a phone on the same Wi-Fi can open the app."""

import os
import socket
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import uvicorn

from galgame2voice.config import get_settings
from scripts import launcher_address, run_server
from scripts.launcher_address import lan_urls


class FakeProbe:
    def __init__(self, address=None, error=None):
        self.address = address
        self.error = error
        self.target = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def connect(self, target):
        self.target = target
        if self.error:
            raise self.error

    def getsockname(self):
        return (self.address, 50000)


def _mock_network(monkeypatch, route_ip=None, route_error=None, host_ips=(), host_error=None):
    probes = []

    def fake_socket(family, kind):
        assert (family, kind) == (socket.AF_INET, socket.SOCK_DGRAM)
        probe = FakeProbe(route_ip, route_error)
        probes.append(probe)
        return probe

    def fake_getaddrinfo(host, port, family=0, *args, **kwargs):
        if host_error:
            raise host_error
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in host_ips]

    monkeypatch.setattr(
        launcher_address,
        "socket",
        SimpleNamespace(
            AF_INET=socket.AF_INET,
            SOCK_DGRAM=socket.SOCK_DGRAM,
            SOCK_STREAM=socket.SOCK_STREAM,
            socket=fake_socket,
            gethostname=lambda: "player-pc",
            getaddrinfo=fake_getaddrinfo,
        ),
    )
    return probes


def test_all_interfaces_bind_lists_the_pc_lan_address(monkeypatch):
    probes = _mock_network(monkeypatch, route_ip="192.168.1.23")
    assert lan_urls("0.0.0.0", 18932) == ["http://192.168.1.23:18932/"]
    # connect() on a UDP socket only picks a route; it sends nothing.
    assert probes[0].target[0] == "10.255.255.255"


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", " 127.0.0.1 "])
def test_loopback_bind_prints_no_lan_address(monkeypatch, host):
    _mock_network(monkeypatch, route_ip="192.168.1.23", host_ips=["192.168.1.23"])
    assert lan_urls(host, 18932) == []


def test_loopback_and_link_local_addresses_are_skipped(monkeypatch):
    _mock_network(
        monkeypatch,
        route_ip="127.0.1.1",
        host_ips=["127.0.0.1", "169.254.10.20", "10.0.0.5", "10.0.0.5", "192.168.0.8"],
    )
    assert lan_urls("0.0.0.0", 8080) == ["http://10.0.0.5:8080/", "http://192.168.0.8:8080/"]


def test_route_address_comes_first_and_list_is_capped(monkeypatch):
    _mock_network(
        monkeypatch,
        route_ip="192.168.1.23",
        host_ips=["172.16.0.2", "172.16.0.3", "172.16.0.4", "172.16.0.5"],
    )
    urls = lan_urls("0.0.0.0", 8080)
    assert urls[0] == "http://192.168.1.23:8080/"
    assert len(urls) == 3


@pytest.mark.parametrize(
    "route_error,host_error",
    [(OSError("network unreachable"), OSError("no such host")), (TimeoutError(), UnicodeError())],
)
def test_detection_failure_prints_nothing_instead_of_crashing(monkeypatch, route_error, host_error):
    _mock_network(monkeypatch, route_error=route_error, host_error=host_error)
    assert lan_urls("0.0.0.0", 8080) == []


def test_hostname_lookup_still_finds_address_when_route_probe_fails(monkeypatch):
    _mock_network(monkeypatch, route_error=OSError("network unreachable"), host_ips=["192.168.3.4"])
    assert lan_urls("0.0.0.0", 8080) == ["http://192.168.3.4:8080/"]


def test_specific_lan_bind_prints_that_address_without_probing(monkeypatch):
    probes = _mock_network(monkeypatch, route_ip="10.0.0.9")
    assert lan_urls("192.168.1.50", 18932) == ["http://192.168.1.50:18932/"]
    assert probes == []


def test_ipv6_any_bind_does_not_claim_ipv4_reachability(monkeypatch):
    # "::" is IPv6-only on Windows, so an IPv4 address would not open from the phone.
    _mock_network(monkeypatch, route_ip="192.168.1.23")
    assert lan_urls("::", 18932) == []


def _run_launcher_lan_output(tmp_path, monkeypatch, capsys, *, console_token=None):
    for name in ("data", "logs", "audio"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(run_server, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(run_server, "check_python_environment", lambda: True)
    monkeypatch.setattr(run_server, "run_hardware_diagnostics", lambda: {})
    monkeypatch.setattr(run_server, "setup_windows_job_object", lambda: None)
    monkeypatch.setattr(run_server, "setup_signal_handlers", lambda: None)
    monkeypatch.setattr(run_server, "setup_console_close_handler", lambda: None)
    monkeypatch.setattr(run_server, "disable_console_quick_edit", lambda: None)
    monkeypatch.setattr(run_server, "cleanup_subprocesses", lambda: None)
    monkeypatch.setattr(run_server, "auto_open_browser", lambda *args, **kwargs: None)
    monkeypatch.setattr(run_server.atexit, "register", lambda *args: None)
    monkeypatch.setattr(
        run_server.desktop_instance,
        "DesktopInstance",
        lambda root: MagicMock(acquire=lambda: True),
    )

    mock_socket = MagicMock()
    mock_socket.getsockname.return_value = ("0.0.0.0", 18932)
    monkeypatch.setattr(run_server, "reserve_available_socket", lambda port, host=None: mock_socket)
    server = MagicMock(started=True)
    monkeypatch.setattr(uvicorn, "Config", MagicMock())
    monkeypatch.setattr(uvicorn, "Server", lambda config: server)
    monkeypatch.setattr(launcher_address, "_detect_lan_ipv4", lambda: ["192.168.1.23"])

    for key in (
        "GALGAME2VOICE_HOST",
        "HOST",
        "GALGAME_HOST",
        "GALGAME2VOICE_PORT",
        "PORT",
        "GALGAME_PORT",
        "GALGAME2VOICE_AUTH_DISABLED",
        "AUTH_DISABLED",
        "GALGAME2VOICE_CONSOLE_TOKEN",
        "CONSOLE_TOKEN",
        "GALGAME2VOICE_PROJECT_ROOT",
        "PROJECT_ROOT",
    ):
        if key not in os.environ:
            monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)

    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
    if console_token is not None:
        monkeypatch.setenv("GALGAME2VOICE_CONSOLE_TOKEN", console_token)
    get_settings.cache_clear()
    try:
        with pytest.raises(SystemExit) as exc:
            run_server.main(["--no-engine", "--no-browser", "--host", "0.0.0.0", "--port", "18932"])
        assert exc.value.code == 0
    finally:
        get_settings.cache_clear()
    return capsys.readouterr().out


def test_launcher_prints_lan_address_with_token_file_hint(tmp_path, monkeypatch, capsys):
    out = _run_launcher_lan_output(tmp_path, monkeypatch, capsys)
    assert "http://192.168.1.23:18932/" in out
    assert f"data{os.sep}.console_token" in out


def test_launcher_points_to_env_console_token_when_set(tmp_path, monkeypatch, capsys):
    secret = "custom-lan-secret-9876"
    out = _run_launcher_lan_output(tmp_path, monkeypatch, capsys, console_token=secret)
    assert "http://192.168.1.23:18932/" in out
    assert "GALGAME2VOICE_CONSOLE_TOKEN" in out
    assert ".console_token" not in out
    assert secret not in out
