"""The Windows desktop program: one copy at a time, moving in from an old version, restoring the database."""

import builtins
from collections import namedtuple
from contextlib import closing
import os
from pathlib import Path
import runpy
import sqlite3
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

from galgame2voice import runtime_paths
from galgame2voice.database.migrations import CURRENT_SCHEMA_VERSION
from galgame2voice.database.session import init_db
from galgame2voice.services.sovits_installation import read_sovits_directory, write_sovits_directory_hint
from galgame2voice.utils import audio_converter, windows_runtime
from scripts import database_recovery, desktop_entry, desktop_instance, old_install, run_server


@pytest.fixture
def desktop(tmp_path, monkeypatch, capsys):
    """Run Galgame2Voice.exe with these arguments from an unpacked folder."""
    root = tmp_path / "app"
    (root / "tools").mkdir(parents=True)
    (root / "tools" / "ffmpeg.exe").touch()
    monkeypatch.chdir(tmp_path)  # undoes the program's own chdir afterwards
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(root))
    monkeypatch.setattr(desktop_entry, "get_install_root", lambda: root)
    monkeypatch.setattr(desktop_entry.sys, "frozen", True, raising=False)
    monkeypatch.setattr(run_server, "main", MagicMock())

    def run(*argv):
        monkeypatch.setattr(desktop_entry.sys, "argv", ["Galgame2Voice.exe", *argv])
        return desktop_entry.main(), capsys.readouterr().out

    run.root = root
    return run


def test_desktop_program_starts_one_server_per_folder(desktop):
    desktop_instance.write_instance_address(desktop.root, "127.0.0.1", 18080)
    left_behind = desktop.root / "data" / "desktop_instance.json"
    run_server.main.side_effect = lambda: pytest.fail("a crashed start's address") if left_behind.exists() else None
    assert desktop()[0] == 0
    run_server.main.assert_called_once_with()
    running = desktop_instance.DesktopInstance(desktop.root)
    assert running.acquire()
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(desktop_instance, "open_existing_instance", reopen := MagicMock())
            assert desktop("--no-browser")[0] == 0
        reopen.assert_called_once_with(desktop.root, no_browser=True)
        code, out = desktop("--restore-database")
        assert code == 1 and "程序仍在运行" in out
    finally:
        running.close()
    run_server.main.assert_called_once_with()


def test_desktop_program_explains_a_broken_folder_and_keeps_a_log(desktop):
    run_server.main.side_effect = OSError("synthetic")
    code, out = desktop()
    assert code == 1 and "解压到有写入权限的目录" in out
    run_server.main.side_effect = SystemExit(3)
    assert desktop()[0] == 3
    run_server.main.side_effect = SystemExit("a setting in .env is wrong")
    assert desktop()[0] == 1
    (desktop.root / "tools" / "ffmpeg.exe").unlink()
    code, out = desktop()
    assert code == 1 and "重新完整解压" in out
    log = (desktop.root / "logs" / "launcher_error.log").read_text(encoding="utf-8")
    assert "synthetic" in log and "ffmpeg.exe" in log


def test_portable_self_check_runs_the_bundled_programs(desktop, monkeypatch):
    bundled = desktop.root / "tools" / ("ffmpeg.exe" if sys.platform == "win32" else "ffmpeg")
    tcl = MagicMock(**{"Tcl.return_value.eval.return_value": "2"})
    monkeypatch.setitem(sys.modules, "tkinter", tcl)
    monkeypatch.setattr(audio_converter, "find_ffmpeg", lambda: str(bundled))
    monkeypatch.setattr(audio_converter, "convert_wav_to_ogg", convert := AsyncMock(return_value=b"OggS"))
    assert desktop("--portable-check")[0] == 0
    assert convert.call_args.args[0].startswith(b"RIFF")
    convert.return_value = b"not audio"
    assert desktop("--portable-check")[0] == 1
    monkeypatch.setattr(audio_converter, "find_ffmpeg", lambda: "/usr/bin/ffmpeg")
    code, out = desktop("--portable-check")
    assert code == 1 and "bundled FFmpeg" in out
    run_server.main.assert_not_called()


def test_new_version_unpacked_inside_the_old_one_is_refused(desktop):
    (desktop.root.parent / "data").mkdir()
    for name in ("Galgame2Voice.exe", "data/galgame2voice.db"):
        (desktop.root.parent / name).touch()
    code, out = desktop()
    assert code == 1 and "[无法启动]" in out and "旧版文件夹外面" in out
    run_server.main.assert_not_called()


@pytest.mark.parametrize(("batch_pauses", "prompts"), [(True, 0), (False, 1)])
def test_failed_start_waits_for_a_key_only_once(tmp_path, monkeypatch, batch_pauses, prompts):
    monkeypatch.setenv("GALGAME2VOICE_BATCH_PAUSES", "1" if batch_pauses else "")
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr(runtime_paths, "get_install_root", lambda: tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["Galgame2Voice.exe", "--no-such-option"])
    monkeypatch.setattr(sys, "stdin", MagicMock(isatty=lambda: True))
    monkeypatch.setattr(builtins, "input", ask := MagicMock(side_effect=EOFError))
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(desktop_entry.__file__, run_name="__main__")
    assert stopped.value.code == 2 and ask.call_count == prompts


@pytest.fixture
def windows(monkeypatch):
    """The few Windows calls the program makes, answered by a mock on every system."""
    api = MagicMock()
    api.CreateMutexW.return_value = 42
    monkeypatch.setattr(desktop_instance.sys, "platform", "win32")
    monkeypatch.setattr(desktop_instance, "kernel32", lambda: api)
    monkeypatch.setattr(windows_runtime, "kernel32", lambda: api)
    monkeypatch.setattr(desktop_instance.ctypes, "set_last_error", lambda _error: None, raising=False)
    monkeypatch.setattr(desktop_instance.ctypes, "get_last_error", lambda: api.last_error, raising=False)
    monkeypatch.setattr(desktop_instance.ctypes, "WinError", lambda code: OSError(code, "denied"), raising=False)
    return api


def test_windows_lock_tells_the_first_copy_from_the_second(tmp_path, windows):
    for error, first in ((0, True), (183, False)):
        windows.last_error = error
        instance = desktop_instance.DesktopInstance(tmp_path)
        assert instance.name.startswith("Local\\Galgame2Voice-") and instance.acquire() is first
        instance.close()
    windows.ReleaseMutex.assert_called_once_with(42)
    assert windows.CloseHandle.call_count == 2
    windows.CreateMutexW.return_value = None
    with pytest.raises(OSError, match="denied"):
        desktop_instance.DesktopInstance(tmp_path).acquire()


def test_a_click_in_the_console_window_does_not_freeze_the_program(windows):
    def get_mode(_handle, mode):
        mode[0] = 0x0147
        return 1

    windows.GetConsoleMode.side_effect = get_mode
    windows_runtime.disable_console_quick_edit()
    assert windows.SetConsoleMode.call_args.args[1] == 0x0187
    windows.GetConsoleMode.side_effect = lambda *_args: 0  # started without a console
    windows_runtime.disable_console_quick_edit()
    assert windows.SetConsoleMode.call_count == 1


def test_windows_calls_declare_their_types_so_handles_are_not_cut_to_32_bits(monkeypatch):
    library = MagicMock()
    monkeypatch.setattr(windows_runtime.ctypes, "WinDLL", lambda *_args, **_kwargs: library, raising=False)
    windows_runtime.kernel32.cache_clear()
    try:
        assert windows_runtime.kernel32() is library
    finally:
        windows_runtime.kernel32.cache_clear()
    assert library.CreateMutexW.restype is library.GetStdHandle.restype is windows_runtime.wintypes.HANDLE
    assert library.CloseHandle.argtypes == [windows_runtime.wintypes.HANDLE]


@pytest.mark.parametrize(("host", "port", "app", "url", "opens"), [
    ("127.0.0.1", 18080, "galgame2voice", "http://127.0.0.1:18080/", {"return_value": True}),
    ("::", 18080, "galgame2voice", "http://[::1]:18080/", {"return_value": False}),
    ("0.0.0.0", 18080, "galgame2voice", "http://127.0.0.1:18080/", {"side_effect": OSError("no browser")}),
    ("192.168.1.10", 18080, "galgame2voice", None, {}),
    ("127.0.0.1", 99999, "galgame2voice", None, {}),
    ("127.0.0.1", 18080, "another-app", None, {}),
])
def test_second_start_opens_only_the_running_copy(tmp_path, monkeypatch, capsys, host, port, app, url, opens):
    desktop_instance.write_instance_address(tmp_path, host, port)
    opener = MagicMock()
    answer = opener.open.return_value.__enter__.return_value
    answer.read.return_value = f'{{"app": "{app}", "status": "ok"}}'.encode()
    monkeypatch.setattr(desktop_instance.urllib.request, "build_opener", lambda *_args: opener)
    monkeypatch.setattr(desktop_instance, "sleep", lambda _seconds: None)
    monkeypatch.setattr(desktop_instance, "monotonic", iter([0.0, 0.0, 9.0]).__next__)
    monkeypatch.setattr(desktop_instance.webbrowser, "open", browser := MagicMock(**opens))
    desktop_instance.open_existing_instance(tmp_path, no_browser=False)
    out = capsys.readouterr().out
    if url:
        browser.assert_called_once_with(url)
        assert f"访问地址：{url}" in out and (f"手动访问：{url}" in out) is not opens.get("return_value", False)
    else:
        browser.assert_not_called()
        assert "正在准备网页" in out


def add_chat(path, chat, version=None):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("INSERT INTO sessions (id, title) VALUES (?, ?)", (chat, chat))
        if version is not None:
            conn.execute(f"PRAGMA user_version = {version}")


def chats(path):
    with closing(sqlite3.connect(path)) as conn:
        return [row[0] for row in conn.execute("SELECT id FROM sessions")]


async def install(folder, chat, *, used, version=None):
    database = folder / "data" / "galgame2voice.db"
    database.parent.mkdir(parents=True)
    await init_db(database)
    add_chat(database, chat, version)
    for name in ("Galgame2Voice.exe", "data/.master_key", "data/desktop_instance.json", "data/engine_cache/big.bin",
                 "characters/栞/manifest.json", "audio/cache/a.wav", ".env"):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(chat, encoding="utf-8")
    for file in database.parent.glob("galgame2voice.db*"):
        os.utime(file, (used, used))
    return folder


@pytest.fixture
def new(tmp_path, monkeypatch):
    """A freshly unpacked version, in a folder named after its zip."""
    root = tmp_path / "apps" / "galgame2voice-new" / "Galgame2Voice"
    (root / "data").mkdir(parents=True)
    (root / "Galgame2Voice.exe").write_bytes(b"new exe")
    monkeypatch.setattr(old_install.sys, "stdin", MagicMock(isatty=lambda: True))
    return root


@pytest.fixture
def answers(monkeypatch):
    """What the player types, in order; asked holds the questions."""
    class Answers(list):
        asked = []

    typed = Answers()
    typed.asked = []

    def reply(prompt=""):
        typed.asked.append(prompt)
        if not typed:
            raise EOFError
        return typed.pop(0)

    monkeypatch.setattr(builtins, "input", reply)
    return typed


async def test_first_start_brings_over_the_version_used_last(new, answers, capsys):
    apps = new.parent.parent
    await install(apps / "Galgame2Voice", "older", used=1_700_000_000)
    old = await install(apps / "galgame2voice-old" / "Galgame2Voice", "latest", used=1_760_000_000)
    engine = apps / "GPT-SoVITS"
    engine.mkdir()
    write_sovits_directory_hint(old, engine)
    before = {file: file.read_bytes() for file in old.rglob("*") if file.is_file()}
    answers.append("")
    assert old_install.offer_old_install(new) is True
    assert chats(new / "data" / "galgame2voice.db") == ["latest"]
    copied = {file.relative_to(new).as_posix() for file in new.rglob("*") if file.is_file()}
    assert {"data/.master_key", "characters/栞/manifest.json", "audio/cache/a.wav", ".env"} <= copied
    assert not {"data/desktop_instance.json", "data/engine_cache/big.bin", "data/.old_install.db"} & copied
    assert (new / "Galgame2Voice.exe").read_bytes() == b"new exe"
    assert read_sovits_directory(new) == engine.resolve()
    assert all(file.read_bytes() == content for file, content in before.items()), "the old folder is only read"
    assert str(old) in capsys.readouterr().out
    assert old_install.offer_old_install(new) is True and len(answers.asked) == 1


async def test_nothing_is_brought_over_unasked_or_from_an_unreadable_version(new, answers, monkeypatch):
    apps = new.parent.parent
    await install(apps / "newer", "newer", used=1_760_000_000, version=CURRENT_SCHEMA_VERSION + 1)
    broken = await install(apps / "broken", "broken", used=1_750_000_000)
    (broken / "data" / "galgame2voice.db").write_bytes(b"not a database")
    assert old_install.offer_old_install(new) is True and answers.asked == []
    await install(apps / "old", "old", used=1_740_000_000)
    for typed in (["n"], []):
        answers[:] = typed
        assert old_install.offer_old_install(new) is True and len(answers.asked) > 0
    monkeypatch.setattr(old_install.sys, "stdin", None)
    assert old_install.offer_old_install(new) is True
    assert list((new / "data").iterdir()) == []


async def test_a_copy_that_could_not_finish_is_offered_again(new, answers, monkeypatch, capsys):
    await install(new.parent.parent / "old", "latest", used=1_760_000_000)
    usage = namedtuple("usage", "total used free")(1, 1, 1024)
    for name, outcome, said in (("disk_usage", {"return_value": usage}, "磁盘空间不够"),
                                ("copytree", {"side_effect": OSError("拒绝访问")}, "拒绝访问")):
        with monkeypatch.context() as patch:
            patch.setattr(old_install.shutil, name, MagicMock(**outcome))
            answers.append("")
            assert old_install.offer_old_install(new) is False
        assert said in capsys.readouterr().out
        assert not (new / "data" / "galgame2voice.db").exists()
    running = [False, True]  # the old version is still open at first
    monkeypatch.setattr(desktop_instance.DesktopInstance, "acquire", lambda self: running.pop(0))
    answers[:] = ["", ""]
    assert old_install.offer_old_install(new) is True
    assert "旧版本还开着" in answers.asked[-1]
    assert chats(new / "data" / "galgame2voice.db") == ["latest"]


async def test_database_can_be_restored_from_a_chosen_backup(tmp_path, monkeypatch, answers, capsys):
    database = tmp_path / "galgame2voice.db"
    monkeypatch.setattr(database_recovery, "get_database_path", lambda: str(database))
    assert database_recovery.recover_interactively() == 1
    assert "没有可用的数据库备份" in capsys.readouterr().out
    good, newer, broken = (tmp_path / "backups" / f"galgame2voice.db.bak_20261125_10223{n}_123456" for n in range(3))
    good.parent.mkdir()
    for path, chat, version in ((good, "saved", None), (newer, "newer", CURRENT_SCHEMA_VERSION + 1)):
        await init_db(path)
        add_chat(path, chat, version)
    broken.write_bytes(b"not a database")
    database.write_bytes(b"damaged")
    for typed, code, said in (([""], 0, "已取消"), (["2"], 1, "序号无效"), (["1", "no"], 0, "已取消")):
        answers[:] = typed
        assert database_recovery.recover_interactively() == code
        out = capsys.readouterr().out
        assert said in out and "1. 2026年11月25日 10:22:30" in out and "2. " not in out
        assert database.read_bytes() == b"damaged"
    answers[:] = ["1", "恢复"]
    assert database_recovery.recover_interactively() == 0
    assert "恢复完成" in capsys.readouterr().out and chats(database) == ["saved"]
    assert any(file.is_file() and file.read_bytes() == b"damaged" for file in tmp_path.rglob("*"))
    monkeypatch.setattr(database_recovery, "restore_database", MagicMock(side_effect=OSError("disk full")))
    answers[:] = ["1", "恢复"]
    assert database_recovery.recover_interactively() == 1 and "恢复未完成：disk full" in capsys.readouterr().out
    assert database_recovery.describe_backup(Path("manual_backup.db")) == "manual_backup.db"
