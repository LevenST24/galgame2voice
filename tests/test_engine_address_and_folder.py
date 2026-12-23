"""Which voice engine is used: its address, and the engine folder on this computer."""

from contextlib import closing
import errno
import os
from pathlib import Path
import shutil
import sqlite3
import sys

import pytest

from galgame2voice.routers import health, voice as voice_router
from galgame2voice.services import sovits_installation
from galgame2voice.services.sovits_endpoint import (
    _read_db_sovits_url_sync,
    parse_sovits_endpoint,
    resolve_effective_sovits_endpoint_sync,
    resolve_sovits_url,
)
from galgame2voice.services.sovits_installation import read_sovits_directory, save_sovits_directory
from galgame2voice.utils.path_guard import get_authorized_roots
from tests.voice_support import api, make_engine_folder, use_project_root

DEFAULT = "http://127.0.0.1:9880"
LAN = "http://192.168.1.20:9999"


@pytest.fixture
def root(tmp_path, monkeypatch):
    root = tmp_path / "parent" / "app"
    root.mkdir(parents=True)
    use_project_root(monkeypatch, root)
    for name in ("GALGAME2VOICE_GPT_SOVITS_BASE_URL", "GPT_SOVITS_BASE_URL", "GPT_SOVITS_DIR"):
        monkeypatch.delenv(name, raising=False)
    return root


async def choose(directory):
    async with api() as http:
        return await http.put("/api/system/sovits-directory", json={"directory": str(directory)})


@pytest.mark.parametrize("typed, address, local", [
    ("http://192.168.1.20", "http://192.168.1.20:9880", False),
    ("https://sovits.example.com/", "https://sovits.example.com:443", False),
    ("http://LOCALHOST:9999/", "http://localhost:9999", True),
    ("http://0.0.0.0:9880", DEFAULT, True),
    ("http://[::1]:9880", "http://[::1]:9880", True),
    ("https://127.0.0.1:9880", "https://127.0.0.1:9880", False),
    ("http://127.0.0.1:9880/sub", "http://127.0.0.1:9880/sub", False),
])
def test_typed_address_is_completed_and_only_a_local_engine_is_managed(typed, address, local):
    endpoint = parse_sovits_endpoint(typed, source="db")
    assert (endpoint.base_url, endpoint.is_local) == (address, local)


@pytest.mark.parametrize("typed", ["ftp://127.0.0.1:9880", "http://", "http://user:pass@127.0.0.1:9880", "  "])
def test_unusable_address_is_refused(typed):
    with pytest.raises(ValueError):
        parse_sovits_endpoint(typed, source="db")


@pytest.mark.parametrize("env, saved, dotenv, expected", [
    ("http://10.1.2.3:7777", LAN, None, ("http://10.1.2.3:7777", "env")),
    (None, LAN, "http://127.0.0.1:9999", (LAN, "db")),
    (None, DEFAULT, "http://127.0.0.1:9999", ("http://127.0.0.1:9999", "dotenv")),
    (None, " ", LAN, (LAN, "dotenv")),
    (None, DEFAULT, DEFAULT, (DEFAULT, "default")),
    (None, None, DEFAULT, (DEFAULT, "default")),
    (None, None, None, (DEFAULT, "default")),
])
def test_address_set_most_deliberately_wins(root, monkeypatch, env, saved, dotenv, expected):
    if env:
        monkeypatch.setenv("GPT_SOVITS_BASE_URL", env)
    endpoint = resolve_sovits_url(db_url=saved, settings_url=dotenv)
    assert (endpoint.base_url, endpoint.source) == expected


@pytest.mark.parametrize("network_drive", [False, True])
def test_launcher_reads_the_saved_address(root, tmp_path, monkeypatch, isolate_test_database, network_drive):
    if network_drive and os.name == "nt":
        share = Path(rf"\\127.0.0.1\{isolate_test_database[0]}$") / isolate_test_database[3:]
        if not share.is_file():
            pytest.skip("this computer does not serve its own drives")
        monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(share))
    elif network_drive:
        # A mapped drive turns into file://server/share/... on Windows; build such an address for a real file.
        as_uri = type(Path()).as_uri
        monkeypatch.setattr(type(Path()), "as_uri", lambda self: as_uri(self).replace("file:///", "file://"))
    with closing(sqlite3.connect(isolate_test_database)) as db, db:
        db.execute("UPDATE settings SET gpt_sovits_url = ?", (LAN,))
    assert resolve_effective_sovits_endpoint_sync().base_url == LAN
    old = tmp_path / "old.db"
    with closing(sqlite3.connect(old)) as db, db:
        db.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO settings VALUES ('gpt_sovits_url', ?)", (LAN,))
    assert _read_db_sovits_url_sync(str(old)) == LAN
    assert _read_db_sovits_url_sync(str(tmp_path / "missing.db")) is None


@pytest.mark.parametrize("picked", ["{engine}", '"{engine}"', "../wrap/engine", "{engine}/../", "{engine}/api_v2.py"])
async def test_engine_folder_is_found_from_what_the_player_picks(root, picked):
    engine = make_engine_folder(root.parent / "wrap" / "engine")
    (engine / "GPT_weights").mkdir()
    (engine / "GPT_weights" / "user.ckpt").write_bytes(b"x")
    async with api() as http:
        assert (await http.get("/api/system/sovits-directory")).json()["directory"] == ""
    voice_router._scan_cache["result"] = (9999999999, {"stale": True})
    chosen = (await choose(picked.replace("{engine}", str(engine)))).json()
    assert (chosen["directory"], chosen["valid"], chosen["runtime_available"]) == (str(engine), True, True)
    assert "「运行状态」" in chosen["message"]
    assert read_sovits_directory(root) == engine and engine in get_authorized_roots()
    async with api() as http:
        found = (await http.get("/api/voice/scan-models")).json()
    assert str(engine / "GPT_weights" / "user.ckpt") in [item["path"] for item in found["gpt_weights"]]


@pytest.mark.parametrize("picked, told", [
    (" ", "请选择有效的引擎文件夹"), ("missing", "需包含 api_v2.py"), ("several", "需包含 api_v2.py"),
    ("engine/GPT_SoVITS", "请改选它的上一级文件夹"), ("engine/GPT_SoVITS/pretrained_models", "请改选引擎文件夹"),
    ("half", "引擎文件夹不完整，缺少 GPT_SoVITS/configs/tts_infer.yaml、GPT_SoVITS/pretrained_models"),
    ("locked", "无法打开所选文件夹"),
])
async def test_wrong_folder_is_explained_and_keeps_the_saved_one(root, monkeypatch, picked, told):
    engine = make_engine_folder(root / "engine")
    for name in ("several/v2", "several/v4", "half"):
        make_engine_folder(root / name)
    shutil.rmtree(root / "half" / "GPT_SoVITS")
    (root / "half" / "GPT_SoVITS" / "pretrained_models").mkdir(parents=True)
    save_sovits_directory(root, "engine")
    is_dir = Path.is_dir

    def refuse(self, *args, **kwargs):
        if self.name == "locked":
            raise PermissionError(errno.EACCES, "Permission denied")
        return is_dir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_dir", refuse)
    response = await choose(root / picked if picked.strip() else picked)
    assert response.status_code == 400 and told in response.json()["detail"]
    assert read_sovits_directory(root) == engine


@pytest.mark.parametrize("platform, advice", [("win32", "包含 runtime 的完整集成包"), ("linux", ".venv 或 venv")])
def test_saved_folder_that_was_emptied_or_moved_is_reported(root, monkeypatch, platform, advice):
    engine = make_engine_folder(root / "engine")
    save_sovits_directory(root, "engine")
    shutil.rmtree(engine / "runtime")
    monkeypatch.setattr(sys, "platform", platform)
    assert advice in sovits_installation.inspect_sovits_directory(root)["message"]
    shutil.rmtree(engine / "GPT_SoVITS")
    emptied = sovits_installation.inspect_sovits_directory(root)
    assert emptied["valid"] is False and "可能还没解压完" in emptied["message"]
    shutil.rmtree(engine)
    assert "目录已失效" in sovits_installation.inspect_sovits_directory(root)["message"]


def test_app_and_engine_moved_together_still_find_each_other(root, tmp_path, monkeypatch):
    make_engine_folder(root.parent / "语音引擎 !")
    save_sovits_directory(root, str(root.parent / "语音引擎 !"))
    moved = shutil.copytree(root.parent, tmp_path / "moved 中文")
    monkeypatch.chdir(tmp_path)
    assert read_sovits_directory(moved / "app") == moved / "语音引擎 !"
    outside = make_engine_folder(tmp_path / "elsewhere" / "引擎")
    save_sovits_directory(root, str(outside))
    hint = root / "data" / "sovits_dir.txt"
    assert Path(hint.read_text(encoding="utf-8")) == outside
    for encoding in ("gb18030", "utf-8-sig"):
        hint.write_bytes(f' "{outside}" \n'.encode(encoding))
        assert read_sovits_directory(root) == outside


def test_portable_app_needs_an_engine_with_its_own_python(root, monkeypatch):
    shutil.rmtree(make_engine_folder(root / "engine") / "runtime")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    with pytest.raises(ValueError, match="runtime"):
        save_sovits_directory(root, "engine")
    assert read_sovits_directory(root) is None


@pytest.mark.parametrize("error, status, told", [
    (OSError(errno.ENOSPC, "No space left on device"), 507, "磁盘空间不足"),
    (PermissionError(errno.EACCES, "denied"), 500, "写入权限"),
])
async def test_choice_that_cannot_be_written_is_explained(root, monkeypatch, error, status, told):
    engine = make_engine_folder(root / "engine")
    save_sovits_directory(root, "engine")
    other = make_engine_folder(root / "other")

    def fail(*_args):
        raise error

    monkeypatch.setattr(sovits_installation.os, "replace", fail)
    response = await choose(other)
    assert response.status_code == status and told in response.json()["detail"]
    assert read_sovits_directory(root) == engine and os.listdir(root / "data") == ["sovits_dir.txt"]


async def test_status_page_opens_when_the_saved_folder_cannot_be_read(root, monkeypatch):
    monkeypatch.setattr(health, "read_sovits_directory", lambda *_args: (_ for _ in ()).throw(PermissionError(13, "x")))
    async with api() as http:
        assert (await http.get("/api/system/status")).status_code == 200
