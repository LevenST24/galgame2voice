"""Unit tests for scripts.desktop_entry and scripts.desktop_instance."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from scripts import desktop_entry, desktop_instance


def test_single_instance_guard_acquired_clears_stale_file_and_closes(tmp_path: Path) -> None:
    stale = tmp_path / "data" / "desktop_instance.json"
    stale.parent.mkdir(parents=True)
    stale.write_text('{"port": 8000}', encoding="utf-8")

    fake_instance = MagicMock()
    fake_instance.acquire.return_value = True
    fake_mod = SimpleNamespace(
        DesktopInstance=MagicMock(return_value=fake_instance),
        open_existing_instance=MagicMock(),
    )

    with desktop_entry.single_instance_guard(tmp_path, no_browser=True, instance_mod=fake_mod) as acquired:
        assert acquired is True
        assert not stale.exists()

    fake_instance.close.assert_called_once()
    fake_mod.open_existing_instance.assert_not_called()


def test_single_instance_guard_not_acquired_delegates_to_existing(tmp_path: Path) -> None:
    fake_instance = MagicMock()
    fake_instance.acquire.return_value = False
    fake_mod = SimpleNamespace(
        DesktopInstance=MagicMock(return_value=fake_instance),
        open_existing_instance=MagicMock(),
    )

    with desktop_entry.single_instance_guard(tmp_path, no_browser=False, instance_mod=fake_mod) as acquired:
        assert acquired is False

    fake_instance.close.assert_called_once()
    fake_mod.open_existing_instance.assert_called_once_with(tmp_path, no_browser=False)


def test_desktop_entry_main_restore_database_when_locked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.chdir(Path.cwd())
    monkeypatch.setattr(desktop_entry.os, "environ", desktop_entry.os.environ.copy())
    fake_instance = MagicMock()
    fake_instance.acquire.return_value = False
    monkeypatch.setattr(desktop_entry, "get_install_root", lambda: tmp_path)
    monkeypatch.setattr(desktop_instance, "DesktopInstance", MagicMock(return_value=fake_instance))
    monkeypatch.setattr(desktop_entry.sys, "argv", ["Galgame2Voice.exe", "--restore-database"])

    code = desktop_entry.main()
    assert code == 1
    assert "程序仍在运行" in capsys.readouterr().out
    fake_instance.close.assert_called_once()


def test_desktop_entry_main_frozen_missing_ffmpeg_writes_error_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(Path.cwd())
    monkeypatch.setattr(desktop_entry.os, "environ", desktop_entry.os.environ.copy())
    monkeypatch.setattr(desktop_entry, "get_install_root", lambda: tmp_path)
    monkeypatch.setattr(desktop_entry.sys, "frozen", True, raising=False)
    monkeypatch.setattr(desktop_entry.sys, "argv", ["Galgame2Voice.exe"])

    code = desktop_entry.main()
    assert code == 1
    log_file = tmp_path / "logs" / "launcher_error.log"
    assert log_file.is_file()
    assert "ffmpeg.exe" in log_file.read_text(encoding="utf-8")


def test_desktop_entry_main_frozen_nested_inside_old_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.chdir(Path.cwd())
    monkeypatch.setattr(desktop_entry.os, "environ", desktop_entry.os.environ.copy())
    old_root = tmp_path / "old"
    (old_root / "data").mkdir(parents=True)
    (old_root / "Galgame2Voice.exe").write_bytes(b"")
    (old_root / "data" / "galgame2voice.db").write_bytes(b"")

    new_root = old_root / "new_pkg"
    (new_root / "tools").mkdir(parents=True)
    (new_root / "tools" / "ffmpeg.exe").write_bytes(b"")

    monkeypatch.setattr(desktop_entry, "get_install_root", lambda: new_root)
    monkeypatch.setattr(desktop_entry.sys, "frozen", True, raising=False)
    monkeypatch.setattr(desktop_entry.sys, "argv", ["Galgame2Voice.exe"])

    code = desktop_entry.main()
    assert code == 1
    assert "无法启动" in capsys.readouterr().out


def test_desktop_entry_main_portable_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(Path.cwd())
    monkeypatch.setattr(desktop_entry.os, "environ", desktop_entry.os.environ.copy())
    called = []
    monkeypatch.setattr(desktop_entry, "get_install_root", lambda: tmp_path)
    monkeypatch.setattr(desktop_entry.sys, "frozen", False, raising=False)
    monkeypatch.setattr(desktop_entry.sys, "argv", ["desktop_entry.py", "--portable-check"])
    monkeypatch.setattr(desktop_entry, "verify_portable_runtime", lambda: called.append(True))

    assert desktop_entry.main() == 0
    assert called == [True]


def test_desktop_instance_windows_mutex_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_api = MagicMock()
    fake_api.CreateMutexW.return_value = 42
    monkeypatch.setattr(desktop_instance.sys, "platform", "win32")
    monkeypatch.setattr(desktop_instance, "kernel32", lambda: fake_api)
    monkeypatch.setattr(desktop_instance.ctypes, "set_last_error", lambda _err: None, raising=False)
    monkeypatch.setattr(desktop_instance.ctypes, "get_last_error", lambda: 0, raising=False)

    inst = desktop_instance.DesktopInstance(tmp_path)
    assert inst.name.startswith("Local\\Galgame2Voice-")
    assert inst.acquire() is True
    inst.close()
    fake_api.ReleaseMutex.assert_called_once_with(42)
    fake_api.CloseHandle.assert_called_once_with(42)


def test_desktop_instance_windows_mutex_already_exists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_api = MagicMock()
    fake_api.CreateMutexW.return_value = 99
    monkeypatch.setattr(desktop_instance.sys, "platform", "win32")
    monkeypatch.setattr(desktop_instance, "kernel32", lambda: fake_api)
    monkeypatch.setattr(desktop_instance.ctypes, "set_last_error", lambda _err: None, raising=False)
    monkeypatch.setattr(desktop_instance.ctypes, "get_last_error", lambda: 183, raising=False)

    inst = desktop_instance.DesktopInstance(tmp_path)
    assert inst.acquire() is False
    inst.close()
    fake_api.ReleaseMutex.assert_not_called()
    fake_api.CloseHandle.assert_called_once_with(99)


def test_write_instance_address_writes_json(tmp_path: Path) -> None:
    desktop_instance.write_instance_address(tmp_path, "127.0.0.1", 8123)
    data = json.loads((tmp_path / "data" / "desktop_instance.json").read_text(encoding="utf-8"))
    assert data["host"] == "127.0.0.1"
    assert data["port"] == 8123
    assert isinstance(data["pid"], int)


def test_open_existing_instance_opens_browser_on_valid_health(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    desktop_instance.write_instance_address(tmp_path, "127.0.0.1", 8123)

    class _FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, _n: int) -> bytes:
            return b'{"app": "galgame2voice", "status": "ok"}'

    fake_opener = MagicMock()
    fake_opener.open.return_value = _FakeResponse()
    monkeypatch.setattr(desktop_instance.urllib.request, "build_opener", lambda *_args: fake_opener)
    opened: list[str] = []
    monkeypatch.setattr(desktop_instance.webbrowser, "open", lambda url: opened.append(url) or True)

    desktop_instance.open_existing_instance(tmp_path, no_browser=False, timeout=0.5)
    assert opened == ["http://127.0.0.1:8123/"]


def test_open_existing_instance_rejects_non_loopback_and_times_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    desktop_instance.write_instance_address(tmp_path, "192.168.1.10", 8123)
    monkeypatch.setattr(desktop_instance, "sleep", lambda _s: None)
    desktop_instance.open_existing_instance(tmp_path, no_browser=True, timeout=0.05)
    assert "正在准备网页" in capsys.readouterr().out
