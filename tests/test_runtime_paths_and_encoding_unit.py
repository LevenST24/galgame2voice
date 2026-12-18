from __future__ import annotations

import codecs
import ctypes
import shutil
import sys
from collections import namedtuple
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from galgame2voice import runtime_paths, text_encoding
from galgame2voice.utils import windows_runtime

_DiskUsage = namedtuple("usage", ["total", "used", "free"])


def test_get_install_root_source_vs_frozen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    root = runtime_paths.get_install_root()
    assert root == Path(runtime_paths.__file__).resolve().parents[1]

    fake_exe = tmp_path / "portable" / "Galgame2Voice.exe"
    fake_exe.parent.mkdir(parents=True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    assert runtime_paths.get_install_root() == fake_exe.parent.resolve()


@pytest.mark.parametrize(
    ("free_bytes", "expect_hint"),
    [
        (50 * 1024 * 1024, True),
        (200 * 1024 * 1024 - 1, True),
        (200 * 1024 * 1024, False),
        (500 * 1024 * 1024, False),
    ],
)
def test_low_disk_hint_thresholds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free_bytes: int, expect_hint: bool
) -> None:
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: _DiskUsage(10**12, 0, free_bytes))
    hint = runtime_paths.low_disk_hint(tmp_path)
    if expect_hint:
        assert hint is not None
        assert f"{free_bytes // (1024 * 1024)} MB" in hint
    else:
        assert hint is None


def test_low_disk_hint_oserror_returns_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "disk_usage", MagicMock(side_effect=OSError("no device")))
    assert runtime_paths.low_disk_hint(tmp_path) is None


@pytest.mark.parametrize(
    ("raw", "expected_enc", "expected_text"),
    [
        ("你好, Galgame2Voice".encode("utf-8"), "utf-8-sig", "你好, Galgame2Voice"),
        (codecs.BOM_UTF8 + "带BOM的UTF8".encode("utf-8"), "utf-8-sig", "带BOM的UTF8"),
        (codecs.BOM_UTF16_LE + "UTF16LE文本".encode("utf-16-le"), "utf-16", "UTF16LE文本"),
        (codecs.BOM_UTF16_BE + "UTF16BE文本".encode("utf-16-be"), "utf-16", "UTF16BE文本"),
        ("简体中文GB18030".encode("gb18030"), "gb18030", "简体中文GB18030"),
    ],
)
def test_detect_and_decode_text_encodings(
    raw: bytes, expected_enc: str, expected_text: str
) -> None:
    assert text_encoding.detect_text_encoding(raw) == expected_enc
    assert text_encoding.decode_text(raw) == expected_text


def test_detect_and_decode_text_undecodable_bytes() -> None:
    # Invalid in UTF-8, no UTF-16 BOM, and invalid single/incomplete byte in GB18030
    bad = b"\x81\x30\x81"
    assert text_encoding.detect_text_encoding(bad) is None
    with pytest.raises(UnicodeDecodeError):
        text_encoding.decode_text(bad)


def test_disable_console_quick_edit_non_win32_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    mock_k32 = MagicMock()
    monkeypatch.setattr(windows_runtime, "kernel32", mock_k32)
    windows_runtime.disable_console_quick_edit()
    mock_k32.assert_not_called()


def test_disable_console_quick_edit_win32_bitmask(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    api = MagicMock()
    api.GetStdHandle.return_value = 77

    def fake_get_console_mode(_handle: int, mode_ptr: object) -> int:
        # Simulate ctypes.pointer(mode) by setting contents.value
        mode_ptr.contents.value = 0x0040 | 0x0007  # type: ignore[attr-defined]
        return 1

    api.GetConsoleMode.side_effect = fake_get_console_mode
    monkeypatch.setattr(windows_runtime, "kernel32", lambda: api)

    # Ensure ctypes.pointer works even if wintypes.DWORD is used on Linux
    class FakeDWORD:
        def __init__(self, value: int = 0) -> None:
            self.value = value

    monkeypatch.setattr(windows_runtime.wintypes, "DWORD", FakeDWORD, raising=False)
    monkeypatch.setattr(
        ctypes,
        "pointer",
        lambda obj: type("Ptr", (), {"contents": obj})(),
        raising=False,
    )

    windows_runtime.disable_console_quick_edit()
    api.GetStdHandle.assert_called_once_with(-10)
    api.SetConsoleMode.assert_called_once_with(77, ((0x0040 | 0x0007) & ~0x0040) | 0x0080)
