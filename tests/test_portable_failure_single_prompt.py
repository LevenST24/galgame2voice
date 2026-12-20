"""A failed portable start asked the player twice before the window closed.

Galgame2Voice.exe prints 「按回车关闭窗口……」 and waits; 启动.bat then runs
`if errorlevel 1 pause` and waits again with 「请按任意键继续. . .」, so pressing
Enter as told did not close the window."""

import builtins
from pathlib import Path
import re
import runpy
import subprocess
import sys

import pytest

from scripts import build_windows_portable
import galgame2voice.runtime_paths as runtime_paths

ENTRY = Path(build_windows_portable.PROJECT_ROOT) / "scripts" / "desktop_entry.py"


class _Console:
    def isatty(self):
        return True


def _staged_launcher(tmp_path, monkeypatch) -> str:
    source = tmp_path / "source"
    (source / "galgame2voice" / "static").mkdir(parents=True)
    (source / "docs").mkdir()
    (source / "galgame2voice" / "static" / "index.html").write_text("<html></html>", encoding="utf-8")
    for name in ("LICENSE", "SECURITY.md", ".env.example", "docs/WINDOWS_PORTABLE.md"):
        (source / name).write_text("doc", encoding="utf-8")
    ffmpeg = tmp_path / "ffmpeg.exe"
    ffmpeg.write_bytes(b"ffmpeg")
    staged = tmp_path / "staged"
    staged.mkdir()
    monkeypatch.setattr(build_windows_portable, "PROJECT_ROOT", source)
    build_windows_portable.assemble_portable_files(staged, ffmpeg)
    return (staged / "启动.bat").read_text(encoding="utf-8")


def test_failed_start_from_batch_asks_only_once(tmp_path, monkeypatch):
    batch = _staged_launcher(tmp_path, monkeypatch)
    assert "if errorlevel 1 pause" in batch  # the batch file pauses after any failure
    # Apply the environment the batch file sets before it runs the program.
    for name, value in re.findall(r'^set "([^=]+)=(.*)"\r?$', batch, re.MULTILINE):
        monkeypatch.setenv(name, value)

    root = tmp_path / "新建文件夹 (2)" / "Galgame2Voice"
    root.mkdir(parents=True)
    monkeypatch.setattr(runtime_paths, "get_install_root", lambda: root)
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(root))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["Galgame2Voice.exe", "--no-such-option"])
    monkeypatch.setattr(sys, "stdin", _Console())
    prompts = []
    monkeypatch.setattr(builtins, "input", lambda text="": prompts.append(text) or "")

    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(str(ENTRY), run_name="__main__")
    assert stopped.value.code == 2  # a startup failure: the batch file will pause
    assert prompts == []


@pytest.mark.parametrize("error", [EOFError, OSError])
def test_unreadable_console_preserves_original_exit_code(tmp_path, monkeypatch, error):
    def no_input(prompt):
        raise error()

    monkeypatch.delenv("GALGAME2VOICE_BATCH_PAUSES", raising=False)
    monkeypatch.setattr(runtime_paths, "get_install_root", lambda: tmp_path)
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["Galgame2Voice.exe", "--no-such-option"])
    monkeypatch.setattr(sys, "stdin", _Console())
    monkeypatch.setattr(builtins, "input", no_input)
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(str(ENTRY), run_name="__main__")
    assert stopped.value.code == 2


@pytest.mark.requires_piped_subprocess
@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch launcher")
@pytest.mark.parametrize("name", ["启动.bat", "数据恢复.bat"])
def test_batch_explains_bootloader_failure_before_python_starts(tmp_path, monkeypatch, name):
    _staged_launcher(tmp_path, monkeypatch)
    folder = tmp_path / "staged"
    (folder / "Galgame2Voice.exe").touch()
    (folder / "_internal").mkdir()
    batch = folder / name
    # PyInstaller returns -1 when it cannot load python3xx.dll. No Python
    # code gets a chance to print an explanation or wait for a key.
    script = re.sub(r'^"%~dp0Galgame2Voice.exe".*$', "cmd.exe /d /c exit /b -1",
                    batch.read_text(encoding="utf-8"), flags=re.MULTILINE)
    batch.write_text(script, encoding="utf-8", newline="\r\n")
    result = subprocess.run(
        ["cmd.exe", "/d", "/c", "call", str(batch)], cwd=folder, input="",
        capture_output=True, encoding="utf-8", errors="replace", timeout=15,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode != 0
    assert "路径" in result.stdout and "整个" in result.stdout and "data" in result.stdout
