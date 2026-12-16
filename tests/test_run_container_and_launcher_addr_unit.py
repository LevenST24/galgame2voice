"""Unit tests for scripts/run_container.py and scripts/launcher_address.py."""

import os
import socket
import sys
import types

import pytest

from scripts import launcher_address, run_container


class TestRunContainer:
    """Tests for container entrypoint authentication enforcement."""

    def test_main_enforces_auth_enabled_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("GALGAME2VOICE_AUTH_DISABLED", raising=False)
        observed_env: dict[str, str | None] = {}

        fake_main = types.ModuleType("galgame2voice.main")

        def fake_run() -> None:
            observed_env["auth_disabled"] = os.environ.get("GALGAME2VOICE_AUTH_DISABLED")

        fake_main.run = fake_run  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "galgame2voice.main", fake_main)

        run_container.main()

        assert observed_env["auth_disabled"] == "0"
        assert os.environ["GALGAME2VOICE_AUTH_DISABLED"] == "0"

    def test_main_preserves_explicit_auth_disabled_setting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "1")
        observed_env: dict[str, str | None] = {}

        fake_main = types.ModuleType("galgame2voice.main")

        def fake_run() -> None:
            observed_env["auth_disabled"] = os.environ.get("GALGAME2VOICE_AUTH_DISABLED")

        fake_main.run = fake_run  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "galgame2voice.main", fake_main)

        run_container.main()

        assert observed_env["auth_disabled"] == "1"


class TestLauncherAddress:
    """Tests for bind address, loopback, and LAN URL normalization."""

    @pytest.mark.parametrize(
        ("bind_host", "expected"),
        [
            ("0.0.0.0", ("127.0.0.1", "127.0.0.1")),
            ("::", ("::1", "[::1]")),
            ("127.0.0.1", ("127.0.0.1", "127.0.0.1")),
            ("::1", ("::1", "[::1]")),
            ("localhost", ("localhost", "localhost")),
            ("192.168.1.10", ("192.168.1.10", "192.168.1.10")),
        ],
    )
    def test_browser_hosts(self, bind_host: str, expected: tuple[str, str]) -> None:
        assert launcher_address.browser_hosts(bind_host) == expected

    @pytest.mark.parametrize(
        ("address", "expected"),
        [
            ("192.168.1.10", True),
            ("10.0.0.5", True),
            ("172.16.0.1", True),
            ("127.0.0.1", False),
            ("169.254.1.1", False),
            ("0.0.0.0", False),
            ("224.0.0.1", False),
            ("198.18.0.1", False),
            ("198.19.255.254", False),
            ("not-an-ip", False),
            ("::1", False),
        ],
    )
    def test_usable_ipv4(self, address: str, expected: bool) -> None:
        assert launcher_address._usable_ipv4(address) is expected

    def test_detect_lan_ipv4_deduplicates_filters_and_caps(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class FakeSocket:
            def __enter__(self) -> "FakeSocket":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def connect(self, target: tuple[str, int]) -> None:
                return None

            def getsockname(self) -> tuple[str, int]:
                return ("192.168.1.20", 12345)

        monkeypatch.setattr(socket, "socket", lambda *args, **kwargs: FakeSocket())
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda *args, **kwargs: [
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("198.18.0.2", 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.168.1.20", 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("10.0.0.2", 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("172.16.0.3", 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.168.2.4", 0)),
            ],
        )

        assert launcher_address._detect_lan_ipv4() == ["192.168.1.20", "10.0.0.2", "172.16.0.3"]

    def test_detect_lan_ipv4_handles_socket_errors(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def raise_oserror(*args: object, **kwargs: object) -> object:
            raise OSError("network unreachable")

        monkeypatch.setattr(socket, "socket", raise_oserror)
        monkeypatch.setattr(socket, "getaddrinfo", raise_oserror)

        assert launcher_address._detect_lan_ipv4() == []

    @pytest.mark.parametrize(
        ("bind_host", "port", "expected"),
        [
            ("localhost", 8080, []),
            ("LOCALHOST", 8080, []),
            ("", 8080, []),
            ("127.0.0.1", 8080, []),
            ("::1", 8080, []),
            ("::", 8080, []),
            ("myhost.local", 9000, ["http://myhost.local:9000/"]),
            ("192.168.1.50", 8080, ["http://192.168.1.50:8080/"]),
            ("2001:db8::1", 8080, ["http://[2001:db8::1]:8080/"]),
        ],
    )
    def test_lan_urls_static_hosts(self, bind_host: str, port: int, expected: list[str]) -> None:
        assert launcher_address.lan_urls(bind_host, port) == expected

    def test_lan_urls_unspecified_ipv4_uses_detected_addresses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(launcher_address, "_detect_lan_ipv4", lambda: ["192.168.1.20", "10.0.0.2"])
        assert launcher_address.lan_urls("0.0.0.0", 7860) == [
            "http://192.168.1.20:7860/",
            "http://10.0.0.2:7860/",
        ]
