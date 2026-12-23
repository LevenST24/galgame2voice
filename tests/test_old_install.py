"""The first start of a new version brings over the data of the version unpacked beside it."""

from collections import namedtuple
from contextlib import closing
import os
import sqlite3

import pytest

from galgame2voice.database.migrations import CURRENT_SCHEMA_VERSION
from galgame2voice.database.session import init_db
from galgame2voice.services.sovits_installation import read_sovits_directory, write_sovits_directory_hint
from scripts import desktop_instance, old_install


def _database(path, chat, version=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO sessions (id, title) VALUES (?, ?)", (chat, chat))
    if version is not None:
        conn.execute(f"PRAGMA user_version = {version}")
    conn.commit()
    conn.close()


async def _install(folder, chat, *, used, version=None):
    folder.mkdir(parents=True)
    (folder / "Galgame2Voice.exe").write_bytes(b"exe")
    database = folder / "data" / "galgame2voice.db"
    database.parent.mkdir()
    await init_db(database)
    _database(database, chat, version)
    for name, content in {
        "data/.master_key": "key", "data/desktop_instance.json": "{}", "data/engine_cache/big.bin": "x",
        "data/backups/galgame2voice.db.bak_1": "b", "characters/栞/manifest.json": "{}", "audio/cache/a.wav": "wav", ".env": "A=1",
    }.items():
        file = folder / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")
    for file in database.parent.glob("galgame2voice.db*"):
        os.utime(file, (used, used))
    return folder


def _chats(root):
    with closing(sqlite3.connect(root / "data" / "galgame2voice.db")) as conn:
        return [row[0] for row in conn.execute("SELECT id FROM sessions")]


@pytest.fixture
def new(tmp_path, monkeypatch):
    """A freshly unpacked version, in a folder named after its zip."""
    root = tmp_path / "apps" / "galgame2voice-new" / "Galgame2Voice"
    for name in ("data", "audio", "characters", "backgrounds"):
        (root / name).mkdir(parents=True)
    (root / "Galgame2Voice.exe").write_bytes(b"new exe")
    monkeypatch.setattr(old_install.sys, "stdin", type("Keyboard", (), {"isatty": lambda self: True})())
    return root


@pytest.fixture
def answer(monkeypatch):
    asked, answers = [], []

    def reply(prompt=""):
        asked.append(prompt)
        if not answers:
            raise EOFError
        return answers.pop(0)

    monkeypatch.setattr("builtins.input", reply)
    reply.asked, reply.answers = asked, answers
    return reply


async def test_the_version_used_last_is_copied_and_left_as_it_was(new, answer, capsys):
    apps = new.parent.parent
    await _install(apps / "Galgame2Voice", "older", used=1_700_000_000)
    old = await _install(apps / "galgame2voice-old" / "Galgame2Voice", "latest", used=1_760_000_000)
    before = {file.relative_to(old): file.read_bytes() for file in old.rglob("*") if file.is_file()}
    answer.answers[:] = [""]

    assert old_install.offer_old_install(new) is True
    assert _chats(new) == ["latest"]
    copied = {file.relative_to(new).as_posix() for file in new.rglob("*") if file.is_file()}
    assert {"data/.master_key", "data/backups/galgame2voice.db.bak_1", "characters/栞/manifest.json", "audio/cache/a.wav", ".env"} <= copied
    assert not {"data/desktop_instance.json", "data/engine_cache/big.bin", "data/.old_install.db"} & copied
    assert (new / "Galgame2Voice.exe").read_bytes() == b"new exe"
    # Reading a database, and holding the lock outside Windows, leave these behind.
    traces = {"instance.lock", "galgame2voice.db-shm", "galgame2voice.db-wal"}
    after = {file.relative_to(old): file.read_bytes() for file in old.rglob("*") if file.is_file() and file.name not in traces}
    assert after == before
    said = capsys.readouterr().out
    assert str(old) in said and "2025年10月9日" in said

    assert old_install.offer_old_install(new) is True
    assert len(answer.asked) == 1, "asked only while there is no database"


async def test_the_engine_beside_the_old_version_is_still_found(new, answer):
    apps = new.parent.parent
    engine = apps / "GPT-SoVITS"
    engine.mkdir()
    old = await _install(apps / "Galgame2Voice", "latest", used=1_760_000_000)
    write_sovits_directory_hint(old, engine)
    assert not (old / "data" / "sovits_dir.txt").read_text(encoding="utf-8").startswith(str(apps))
    answer.answers[:] = [""]
    assert old_install.offer_old_install(new) is True
    assert read_sovits_directory(new) == engine.resolve()


async def test_nothing_is_copied_when_the_player_starts_over_or_cannot_be_asked(new, answer, monkeypatch):
    await _install(new.parent.parent / "old", "latest", used=1_760_000_000)
    for replies in (["n"], []):
        answer.answers[:] = replies
        assert old_install.offer_old_install(new) is True
    monkeypatch.setattr(old_install.sys, "stdin", None)
    assert old_install.offer_old_install(new) is True
    assert list((new / "data").iterdir()) == []


async def test_a_database_of_a_newer_version_or_a_broken_one_is_not_offered(new, answer):
    apps = new.parent.parent
    await _install(apps / "newer", "newer", used=1_760_000_000, version=CURRENT_SCHEMA_VERSION + 1)
    broken = await _install(apps / "broken", "broken", used=1_750_000_000)
    (broken / "data" / "galgame2voice.db").write_bytes(b"not a database")
    assert old_install.offer_old_install(new) is True
    assert answer.asked == []


async def test_a_copy_that_fails_or_has_no_room_is_offered_again(new, answer, monkeypatch, capsys):
    await _install(new.parent.parent / "old", "latest", used=1_760_000_000)
    usage = namedtuple("usage", "total used free")
    with monkeypatch.context() as full:
        full.setattr(old_install.shutil, "disk_usage", lambda _path: usage(1, 1, 1024))
        answer.answers[:] = [""]
        assert old_install.offer_old_install(new) is False
    with monkeypatch.context() as failing:
        def fail(*_args, **_kwargs):
            raise OSError("拒绝访问")
        failing.setattr(old_install.shutil, "copytree", fail)
        answer.answers[:] = [""]
        assert old_install.offer_old_install(new) is False
    assert "拒绝访问" in capsys.readouterr().out
    assert not (new / "data" / "galgame2voice.db").exists()
    answer.answers[:] = [""]
    assert old_install.offer_old_install(new) is True
    assert _chats(new) == ["latest"]


async def test_it_waits_until_the_old_version_is_closed(new, answer, monkeypatch):
    await _install(new.parent.parent / "old", "latest", used=1_760_000_000)
    running = [False, False, True]
    monkeypatch.setattr(desktop_instance.DesktopInstance, "acquire", lambda self: running.pop(0))
    answer.answers[:] = ["", "", ""]
    assert old_install.offer_old_install(new) is True
    assert "旧版本还开着" in answer.asked[1] and "旧版本还开着" in answer.asked[2]
    assert _chats(new) == ["latest"]
