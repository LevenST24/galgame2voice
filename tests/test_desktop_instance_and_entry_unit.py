from __future__ import annotations

import ctypes
import json
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from scripts import desktop_entry, desktop_instance


def _make_health_response(payload: dict) -> MagicMock:
    resp = MagicMock()
    resp.read.return_value = json.dumps(payload).encode("utf-8")
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


def test_desktop_instance_posix_flock_acquire_and_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    fake_fcntl = types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=MagicMock())
    monkeypatch.setitem(sys.modules, "fcntl", fake_fcntl)

    inst = desktop_instance.DesktopInstance(tmp_path)
    assert inst.acquire() is True
    assert inst.acquired is True
    assert (tmp_path / "data" / "instance.lock").is_file()
    fake_fcntl.flock.assert_called_once()

    inst.close()
    assert inst.handle is None
    assert inst.acquired is False


def test_desktop_instance_posix_flock_busy_returns_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    fake_fcntl = types.SimpleNamespace(
        LOCK_EX=2,
        LOCK_NB=4,
        flock=MagicMock(side_effect=OSError("Resource temporarily unavailable")),
    )
    monkeypatch.setitem(sys.modules, "fcntl", fake_fcntl)

    inst = desktop_instance.DesktopInstance(tmp_path)
    assert inst.acquire() is False
    assert inst.acquired is False
    assert inst.handle is None


def test_desktop_instance_win32_acquire_release_and_already_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    api = MagicMock()
    api.CreateMutexW.return_value = 1234
    monkeypatch.setattr(desktop_instance, "kernel32", lambda: api)
    monkeypatch.setattr(ctypes, "set_last_error", MagicMock(), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 0, raising=False)

    inst = desktop_instance.DesktopInstance(tmp_path)
    assert inst.acquire() is True
    assert inst.acquired is True
    inst.close()
    api.ReleaseMutex.assert_called_once_with(1234)
    api.CloseHandle.assert_called_once_with(1234)

    api.reset_mock()
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 183, raising=False)  # ERROR_ALREADY_EXISTS
    inst2 = desktop_instance.DesktopInstance(tmp_path)
    assert inst2.acquire() is False
    assert inst2.acquired is False
    inst2.close()
    api.ReleaseMutex.assert_not_called()
    api.CloseHandle.assert_called_once_with(1234)


def test_desktop_instance_win32_create_mutex_failure_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    api = MagicMock()
    api.CreateMutexW.return_value = 0
    monkeypatch.setattr(desktop_instance, "kernel32", lambda: api)
    monkeypatch.setattr(ctypes, "set_last_error", MagicMock(), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
    monkeypatch.setattr(ctypes, "WinError", lambda err=0: OSError(f"winerr {err}"), raising=False)

    inst = desktop_instance.DesktopInstance(tmp_path)
    with pytest.raises(OSError, match="winerr 5"):
        inst.acquire()


def test_write_instance_address_atomic_and_cleanup_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    desktop_instance.write_instance_address(tmp_path, "127.0.0.1", 8123)
    target = tmp_path / "data" / "desktop_instance.json"
    assert target.is_file()
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["host"] == "127.0.0.1"
    assert data["port"] == 8123
    assert isinstance(data["pid"], int)
    assert list((tmp_path / "data").iterdir()) == [target]

    # Failure during replace must clean up temporary file
    target.unlink()
    monkeypatch.setattr(Path, "replace", MagicMock(side_effect=OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        desktop_instance.write_instance_address(tmp_path, "127.0.0.1", 8124)
    assert list((tmp_path / "data").iterdir()) == []


@pytest.mark.parametrize(
    "payload",
    [
        {"host": "192.168.1.50", "port": 8080},
        {"host": "evil.example.com", "port": 8080},
        {"host": "127.0.0.1", "port": True},
        {"host": "127.0.0.1", "port": False},
        {"host": "127.0.0.1", "port": 0},
        {"host": "127.0.0.1", "port": 65536},
        {"host": "127.0.0.1", "port": "8080"},
    ],
)
def test_open_existing_instance_rejects_invalid_host_or_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: dict
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    (data_dir / "desktop_instance.json").write_text(json.dumps(payload), encoding="utf-8")

    opener = MagicMock()
    monkeypatch.setattr(desktop_instance.urllib.request, "build_opener", lambda *a, **kw: opener)
    monkeypatch.setattr(desktop_instance, "sleep", lambda *_: None)
    open_browser = MagicMock()
    monkeypatch.setattr(desktop_instance.webbrowser, "open", open_browser)

    # Advance monotonic past deadline after first iteration
    times = iter([0.0, 0.1, 10.0])
    monkeypatch.setattr(desktop_instance, "monotonic", lambda: next(times, 10.0))

    desktop_instance.open_existing_instance(tmp_path, no_browser=False, timeout=1.0)
    opener.open.assert_not_called()
    open_browser.assert_not_called()


def test_open_existing_instance_rejects_non_galgame2voice_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    (data_dir / "desktop_instance.json").write_text(
        json.dumps({"host": "127.0.0.1", "port": 8080}), encoding="utf-8"
    )

    opener = MagicMock()
    opener.open.return_value = _make_health_response({"app": "other-app", "status": "ok"})
    monkeypatch.setattr(desktop_instance.urllib.request, "build_opener", lambda *a, **kw: opener)
    monkeypatch.setattr(desktop_instance, "sleep", lambda *_: None)
    open_browser = MagicMock()
    monkeypatch.setattr(desktop_instance.webbrowser, "open", open_browser)

    times = iter([0.0, 0.1, 10.0])
    monkeypatch.setattr(desktop_instance, "monotonic", lambda: next(times, 10.0))

    desktop_instance.open_existing_instance(tmp_path, no_browser=False, timeout=1.0)
    opener.open.assert_called_once()
    open_browser.assert_not_called()


def test_open_existing_instance_reuses_verified_loopback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    (data_dir / "desktop_instance.json").write_text(
        json.dumps({"host": "localhost", "port": 8123}), encoding="utf-8"
    )

    opener = MagicMock()
    opener.open.return_value = _make_health_response({"app": "galgame2voice", "status": "ok"})
    monkeypatch.setattr(desktop_instance.urllib.request, "build_opener", lambda *a, **kw: opener)
    open_browser = MagicMock(return_value=True)
    monkeypatch.setattr(desktop_instance.webbrowser, "open", open_browser)

    desktop_instance.open_existing_instance(tmp_path, no_browser=False, timeout=1.0)
    opener.open.assert_called_once_with("http://127.0.0.1:8123/api/health", timeout=0.5)
    open_browser.assert_called_once_with("http://127.0.0.1:8123/")

    open_browser.reset_mock()
    desktop_instance.open_existing_instance(tmp_path, no_browser=True, timeout=1.0)
    open_browser.assert_not_called()


def test_single_instance_guard_acquired_and_delegated(tmp_path: Path) -> None:
    addr_file = tmp_path / "data" / "desktop_instance.json"
    addr_file.parent.mkdir(parents=True)
    addr_file.write_text("{}", encoding="utf-8")

    inst_acquired = MagicMock()
    inst_acquired.acquire.return_value = True
    mod_acquired = types.SimpleNamespace(
        DesktopInstance=lambda root: inst_acquired,
        open_existing_instance=MagicMock(),
    )

    with desktop_entry.single_instance_guard(tmp_path, no_browser=True, instance_mod=mod_acquired) as own:
        assert own is True
        assert not addr_file.exists()
    inst_acquired.close.assert_called_once()
    mod_acquired.open_existing_instance.assert_not_called()

    inst_busy = MagicMock()
    inst_busy.acquire.return_value = False
    mod_busy = types.SimpleNamespace(
        DesktopInstance=lambda root: inst_busy,
        open_existing_instance=MagicMock(),
    )

    with desktop_entry.single_instance_guard(tmp_path, no_browser=False, instance_mod=mod_busy) as own:
        assert own is False
    inst_busy.close.assert_called_once()
    mod_busy.open_existing_instance.assert_called_once_with(tmp_path, no_browser=False)


def test_verify_portable_runtime_success_and_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tkinter
    from galgame2voice.utils import audio_converter

    exe_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    expected_ffmpeg = tmp_path / "tools" / exe_name

    monkeypatch.setattr(desktop_entry, "get_install_root", lambda: tmp_path)
    monkeypatch.setattr(tkinter, "Tcl", lambda: types.SimpleNamespace(eval=lambda expr: "2"))
    monkeypatch.setattr(audio_converter, "find_ffmpeg", lambda: str(expected_ffmpeg))

    async def fake_convert(wav_bytes: bytes) -> bytes:
        assert wav_bytes.startswith(b"RIFF")
        return b"OggS\x00\x02"

    monkeypatch.setattr(audio_converter, "convert_wav_to_ogg", fake_convert)
    desktop_entry.verify_portable_runtime()

    # Wrong ffmpeg path
    monkeypatch.setattr(audio_converter, "find_ffmpeg", lambda: "/usr/bin/ffmpeg")
    with pytest.raises(RuntimeError, match="bundled FFmpeg"):
        desktop_entry.verify_portable_runtime()

    # Invalid OGG output
    monkeypatch.setattr(audio_converter, "find_ffmpeg", lambda: str(expected_ffmpeg))

    async def bad_convert(_wav_bytes: bytes) -> bytes:
        return b"NOT_OGG"

    monkeypatch.setattr(audio_converter, "convert_wav_to_ogg", bad_convert)
    with pytest.raises(RuntimeError, match="valid OGG"):
        desktop_entry.verify_portable_runtime()
