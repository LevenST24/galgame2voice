"""An install on a mapped network drive or a \\\\NAS\\share folder must keep starting.

On Windows, Path.resolve() turns a mapped drive (Z:\\games\\g2v) into its UNC form
(\\\\nas\\games\\g2v), and pathlib writes that as file://nas/games/... . SQLite
rejects any URI host but localhost ("invalid uri authority: nas"), so every start
after the first one, which only then has a database to check, failed.

These tests run on any OS: they hand SQLite the host-style URI pathlib gives on
Windows, pointed at a real file (the first folder of its path plays the server).
"""

import asyncio
import sqlite3
from pathlib import Path, PureWindowsPath

import pytest


@pytest.fixture
def network_drive_uris(monkeypatch):
    """Database paths turn into file://<server>/... URIs, as for a UNC path on Windows."""
    real_as_uri = type(Path()).as_uri

    def as_uri_like_unc(self):
        uri = real_as_uri(self)
        if self.suffix == ".db":
            # file:///tmp/x/data/galgame2voice.db -> file://tmp/x/data/galgame2voice.db
            return "file://" + uri.removeprefix("file:///")
        return uri

    monkeypatch.setattr(type(Path()), "as_uri", as_uri_like_unc)


def test_unc_path_puts_the_server_in_the_uri_path():
    from galgame2voice.database.backups import sqlite_readonly_uri

    unc = PureWindowsPath(r"\\nas\games\g2v\data\galgame2voice.db")
    assert sqlite_readonly_uri(unc) == "file:////nas/games/g2v/data/galgame2voice.db?mode=ro"
    with pytest.raises(sqlite3.OperationalError) as excinfo:
        sqlite3.connect(sqlite_readonly_uri(unc), uri=True)
    # SQLite takes the URI (and only fails because this machine has no such share).
    assert "authority" not in str(excinfo.value)


def test_drive_and_posix_paths_are_unchanged():
    from galgame2voice.database.backups import sqlite_readonly_uri

    assert (
        sqlite_readonly_uri(PureWindowsPath(r"Z:\games\g2v\data\galgame2voice.db"))
        == "file:///Z:/games/g2v/data/galgame2voice.db?mode=ro"
    )
    assert (
        sqlite_readonly_uri(PureWindowsPath(r"C:\游戏 存档\galgame2voice.db"))
        == PureWindowsPath(r"C:\游戏 存档\galgame2voice.db").as_uri() + "?mode=ro"
    )
    posix = Path("/srv/g2v/data/galgame2voice.db")
    assert sqlite_readonly_uri(posix) == posix.as_uri() + "?mode=ro"


def test_second_start_on_network_drive_succeeds_and_backs_up(tmp_path, monkeypatch, network_drive_uris):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("PROJECT_ROOT", str(tmp_path))
    from galgame2voice.database.session import init_db

    db = tmp_path / "data" / "galgame2voice.db"
    db.parent.mkdir()
    asyncio.run(init_db(db))  # first start: nothing to check yet
    assert db.is_file()
    asyncio.run(init_db(db))  # every later start checks and backs up the database first

    assert list((db.parent / "backups").glob("galgame2voice.db.bak_*"))


def test_engine_address_is_read_from_a_network_drive_database(tmp_path, network_drive_uris):
    from galgame2voice.services.sovits_endpoint import _read_db_sovits_url_sync

    db = tmp_path / "galgame2voice.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY, gpt_sovits_url TEXT)")
        conn.execute("INSERT INTO settings VALUES (1, 'http://127.0.0.1:9881')")
    conn.close()

    assert _read_db_sovits_url_sync(str(db)) == "http://127.0.0.1:9881"


def test_doctor_reads_a_network_drive_database(tmp_path, monkeypatch, network_drive_uris):
    from galgame2voice import doctor
    from galgame2voice.config import get_settings

    db = tmp_path / "galgame2voice.db"
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY)")
    conn.close()
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(db))
    monkeypatch.setenv("GALGAME_DB_PATH", str(db))

    (check,) = doctor.check_database(get_settings())

    assert check.status == doctor.OK, check.detail
