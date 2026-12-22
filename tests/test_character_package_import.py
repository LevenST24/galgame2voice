"""POST /api/characters/import: archive layouts, safety checks, conflicts, leftovers and name encodings."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import stat
import tarfile
import time
import tracemalloc
import unicodedata
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import zipfile

from fastapi import HTTPException
import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice import main as main_module
from galgame2voice.config import get_settings
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.services import character_package_import as cpi
from galgame2voice.services import package_redeem
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.character_package_import import extract_archive_safely
from galgame2voice.services.portrait_manifest import load_portrait_manifest
from scripts.g2v_dist.g2v_dist import encode_code
from tests.helpers.audio import make_test_wav_bytes, write_test_wav

BASE_URL = "http://127.0.0.1:8080"


def _wav_bytes() -> bytes:
    return make_test_wav_bytes(duration_sec=4.0, sample_rate=8000, amplitude=1)


def _archive(fmt: str, entries: dict[str, bytes], *, zip_compression=zipfile.ZIP_STORED,
             tar_format=tarfile.USTAR_FORMAT) -> bytes:
    buf = io.BytesIO()
    if fmt == "zip":
        with zipfile.ZipFile(buf, "w", compression=zip_compression) as zf:
            for path, content in entries.items():
                zf.writestr(path, content)
    else:
        with tarfile.open(fileobj=buf, mode="w", format=tar_format) as tf:
            for path, content in entries.items():
                info = tarfile.TarInfo(name=path)
                info.size, info.mode = len(content), 0o644
                tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _make_package_bytes(
    fmt: str,
    pkg_id: str,
    name: str,
    *,
    prefix: str = "",
    system_prompt: str | None = None,
    valid: bool = True,
    include_weights: bool = True,
    extra_entries: dict[str, bytes] | None = None,
    ref_text: str | None = None,
    weights: tuple[str, str] = ("gpt.ckpt", "sovits.pth"),
) -> bytes:
    manifest: dict[str, object] = {"id": pkg_id, "name": name, "system_prompt": system_prompt or f"你是{name}"}
    asset_entries: dict[str, bytes] = {}
    if valid:
        manifest.update({
            "gpt_weights": weights[0],
            "sovits_weights": weights[1],
            "emotions": {"gentle": {"audio": "refs/gentle.wav", "text": ref_text or f"{name}の優しい声。", "lang": "ja"}},
        })
        asset_entries[f"{prefix}refs/gentle.wav"] = _wav_bytes()
        if include_weights:
            asset_entries[f"{prefix}{weights[0]}"] = b"x" * 1024
            asset_entries[f"{prefix}{weights[1]}"] = b"y" * 1024
    entries: dict[str, bytes] = {
        f"{prefix}manifest.json": json.dumps(manifest, ensure_ascii=False).encode("utf-8"),
        **asset_entries,
        **(extra_entries or {}),
    }
    return _archive(fmt, entries, zip_compression=zipfile.ZIP_DEFLATED)


def _setup_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    CharacterManager.reset_instance()
    return tmp_path, create_app()


def _assert_temp_empty() -> None:
    temp_dir = get_settings().data_dir / "character_import"
    assert not temp_dir.exists() or list(temp_dir.iterdir()) == []


def _assert_no_characters(root: Path) -> None:
    assert not (root / "characters").exists() or list((root / "characters").iterdir()) == []


def _prompt_of(manifest_dir: Path) -> str:
    return json.loads((manifest_dir / "manifest.json").read_text("utf-8"))["system_prompt"]


@pytest.fixture
async def env(tmp_path, monkeypatch):
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        async def post(content: bytes, filename: str | None = None, overwrite: bool = False):
            params = {} if filename is None else {"filename": filename}
            if overwrite:
                params["overwrite"] = "1"
            return await client.post("/api/characters/import", params=params, content=content)

        yield SimpleNamespace(root=root, client=client, post=post)


async def test_import_zip_root_nested_and_ustar_tar(env):
    r1 = await env.post(_make_package_bytes("zip", "alice", "爱丽丝"), "爱丽丝.zip")
    r2 = await env.post(_make_package_bytes("zip", "natsume", "四季夏目", prefix="natsume_pkg/"), "outer.zip")
    r3 = await env.post(_make_package_bytes("tar", "yoshino", "朝武芳乃", prefix="yoshino/"), "yoshino")
    # Loose files dropped without their folder arrive with no name; the manifest id names the folder.
    r4 = await env.post(_make_package_bytes("tar", "loose", "散装角色"))
    for res, folder in ((r1, "爱丽丝"), (r2, "natsume_pkg"), (r3, "yoshino"), (r4, "loose")):
        assert res.status_code == 200, res.text
        item = res.json()["imported"][0]
        assert isinstance(item["profile_id"], int) and item["profile_id"] >= 1
        assert (env.root / "characters" / folder / "manifest.json").is_file()
    _assert_temp_empty()


async def test_import_rejects_traversal_absolute_and_symlinks(env):
    sym_zip = io.BytesIO()
    with zipfile.ZipFile(sym_zip, "w") as zf:
        zi = zipfile.ZipInfo("evil_pkg/link")
        zi.create_system = 3
        zi.external_attr = 0o120777 << 16
        zf.writestr(zi, "../outside")
    sym_tar = io.BytesIO()
    with tarfile.open(fileobj=sym_tar, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        ti = tarfile.TarInfo("evil_pkg/link")
        ti.type, ti.linkname = tarfile.SYMTYPE, "../outside"
        tf.addfile(ti)
    for payload in (
        _make_package_bytes("zip", "evil", "坏包", extra_entries={"../escaped.txt": b"boom"}),
        _make_package_bytes("zip", "evil", "坏包", extra_entries={"/etc/passwd": b"boom"}),
        sym_zip.getvalue(),
        sym_tar.getvalue(),
    ):
        res = await env.post(payload, "evil.zip")
        assert res.status_code == 400, res.text
    _assert_no_characters(env.root)
    assert not (env.root / "escaped.txt").exists()
    _assert_temp_empty()


def test_extract_rejects_names_windows_cannot_create(tmp_path):
    """A pack zipped on macOS may hold refs/x?.wav; Windows can't create that name, so say which file to rename."""
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("a/manifest.json", "{}")
        zf.writestr("a/refs/x?.wav", b"RIFF")
    with pytest.raises(HTTPException) as caught:
        cpi.extract_archive_safely(archive, "zip", tmp_path / "out")
    assert caught.value.status_code == 400
    assert "「x?.wav」" in caught.value.detail and "Windows 不允许的字符" in caught.value.detail
    # Names that are fine on Windows still extract.
    ok = tmp_path / "ok.zip"
    with zipfile.ZipFile(ok, "w") as zf:
        zf.writestr("a/refs/温柔 (1)？ボイス.wav", b"RIFF")
    cpi.extract_archive_safely(ok, "zip", tmp_path / "ok_out")
    assert (tmp_path / "ok_out" / "a" / "refs" / "温柔 (1)？ボイス.wav").is_file()


async def test_invalid_package_rolls_back_leaving_existing_intact(env):
    assert (await env.post(_make_package_bytes("zip", "alice", "爱丽丝", prefix="alice/"), "alice.zip")).status_code == 200
    bad = _make_package_bytes("zip", "broken", "坏包", prefix="broken/", valid=False)
    assert (await env.post(bad, "broken.zip")).status_code == 422
    profiles = (await env.client.get("/api/voice/profiles")).json()["profiles"]
    assert not (env.root / "characters" / "broken").exists()
    assert (env.root / "characters" / "alice" / "manifest.json").is_file()
    assert [p["name"] for p in profiles if not p.get("is_builtin")] == ["爱丽丝"]
    _assert_temp_empty()


def _natsume(prompt=None, valid=True):
    return _make_package_bytes("zip", "natsume", "夏目", prefix="natsume/", system_prompt=prompt, valid=valid)


async def test_conflict_409_overwrite_backup_and_failed_overwrite_restore(env):
    pkg_dir = env.root / "characters" / "natsume"
    backups_dir = get_settings().data_dir / "replaced_characters"
    v2 = _natsume("第二版人设")
    assert (await env.post(_natsume("第一版人设"), "n.zip")).status_code == 200
    r409 = await env.post(v2, "n.zip")
    assert r409.status_code == 409
    assert r409.json()["code"] == "package_exists" and r409.json()["names"] == ["natsume"]

    assert (await env.post(v2, "n.zip", overwrite=True)).status_code == 200
    assert _prompt_of(pkg_dir) == "第二版人设"
    backups = list(backups_dir.glob("natsume-*"))
    assert len(backups) == 1
    assert _prompt_of(backups[0]) == "第一版人设"

    assert (await env.post(_natsume(valid=False), "n.zip", overwrite=True)).status_code == 422
    assert _prompt_of(pkg_dir) == "第二版人设"

    # Only the latest backup is kept, so repeated overwrites do not pile up copies of the package.
    assert (await env.post(_natsume("第三版人设"), "n.zip", overwrite=True)).status_code == 200
    backups = list(backups_dir.glob("natsume-*"))
    assert len(backups) == 1
    assert _prompt_of(backups[0]) == "第二版人设"
    _assert_temp_empty()


async def test_mixed_folder_and_display_name_conflicts_are_both_named(env):
    mixed = io.BytesIO()
    with zipfile.ZipFile(mixed, "w") as out:
        for folder, name, prompt in (("bob", "鲍勃", "新鲍勃"), ("alice-new", "爱丽丝", "新爱丽丝")):
            with zipfile.ZipFile(io.BytesIO(_make_package_bytes("zip", folder, name, prefix=f"{folder}/", system_prompt=prompt))) as src:
                for entry in src.namelist():
                    out.writestr(entry, src.read(entry))
    bob = _make_package_bytes("zip", "bob", "鲍勃", prefix="bob/", system_prompt="旧鲍勃")
    alice = _make_package_bytes("zip", "alice-old", "爱丽丝", prefix="alice-old/", system_prompt="旧爱丽丝")
    assert (await env.post(bob, "bob.zip")).status_code == 200
    assert (await env.post(alice, "alice.zip")).status_code == 200
    asked = await env.post(mixed.getvalue(), "both.zip")
    assert asked.status_code == 409 and set(asked.json()["names"]) == {"bob", "alice-old"}
    assert (await env.post(mixed.getvalue(), "both.zip", overwrite=True)).status_code == 200
    chars = env.root / "characters"
    assert not (chars / "alice-old").exists() and (chars / "alice-new" / "manifest.json").is_file()
    assert _prompt_of(chars / "bob") == "新鲍勃"


async def test_overwrite_locked_package_folder_returns_409_and_keeps_original(env, monkeypatch):
    pkg_dir = (env.root / "characters" / "natsume").resolve()
    real_rename = os.rename
    assert (await env.post(_natsume("第一版人设"), "n.zip")).status_code == 200
    before_files = sorted(p.relative_to(pkg_dir).as_posix() for p in pkg_dir.rglob("*"))

    def locked_rename(src, dst, *args, **kwargs):
        if Path(src).resolve() == pkg_dir:
            raise PermissionError(13, "Access is denied")
        return real_rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "rename", locked_rename)
    res = await env.post(_natsume("第二版人设"), "n.zip", overwrite=True)
    body = res.json()
    assert res.status_code == 409, res.text
    assert "被其他程序占用" in body["detail"]
    assert "WinError" not in body["detail"] and "Errno" not in body["detail"] and "code" not in body
    assert _prompt_of(pkg_dir) == "第一版人设"
    assert sorted(p.relative_to(pkg_dir).as_posix() for p in pkg_dir.rglob("*")) == before_files
    _assert_temp_empty()


async def test_failed_overwrite_restores_old_package_when_a_new_file_is_held(tmp_path, monkeypatch):
    """Antivirus still holds one file of the failed update while the old package is put back."""
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    v1 = _make_package_bytes("zip", "natsume", "夏目", prefix="natsume/", system_prompt="第一版人设")
    bad = _make_package_bytes(
        "zip", "natsume", "夏目", prefix="natsume/", valid=False, extra_entries={"natsume/held.pth": b"z" * 2048}
    )
    pkg_dir = root / "characters" / "natsume"
    real_unlink = os.unlink

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        assert (await client.post("/api/characters/import", params={"filename": "n.zip"}, content=v1)).status_code == 200
        before_files = sorted(p.relative_to(pkg_dir).as_posix() for p in pkg_dir.rglob("*"))

        def held_unlink(path, *args, **kwargs):
            if Path(path).name == "held.pth":
                raise PermissionError(13, "另一个程序正在使用此文件，进程无法访问。", str(path))
            return real_unlink(path, *args, **kwargs)

        monkeypatch.setattr(os, "unlink", held_unlink)
        monkeypatch.setattr(cpi.shutil, "_use_fd_functions", False)  # rmtree walks by path, as on Windows
        res = await client.post("/api/characters/import", params={"filename": "n.zip", "overwrite": "1"}, content=bad)
        monkeypatch.setattr(os, "unlink", real_unlink)

    assert res.status_code == 422, res.text
    assert json.loads((pkg_dir / "manifest.json").read_text("utf-8"))["system_prompt"] == "第一版人设"
    assert sorted(p.relative_to(pkg_dir).as_posix() for p in pkg_dir.rglob("*")) == before_files


async def test_failed_overwrite_keeps_backup_and_cleans_temp_when_folder_cannot_be_cleared(tmp_path, monkeypatch):
    """When a held file blocks both deleting and renaming the failed update folder, keep the backup and leak no imp-* dir."""
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    v1 = _make_package_bytes("zip", "natsume", "夏目", prefix="natsume/", system_prompt="第一版人设")
    bad = _make_package_bytes(
        "zip", "natsume", "夏目", prefix="natsume/", valid=False, extra_entries={"natsume/held.pth": b"z" * 2048}
    )
    pkg_dir = (root / "characters" / "natsume").resolve()
    real_unlink, real_rename = os.unlink, os.rename

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        assert (await client.post("/api/characters/import", params={"filename": "n.zip"}, content=v1)).status_code == 200

        def held_unlink(path, *args, **kwargs):
            if Path(path).name == "held.pth":
                raise PermissionError(13, "The process cannot access the file", str(path))
            return real_unlink(path, *args, **kwargs)

        def held_rename(src, dst, *args, **kwargs):
            if Path(src).resolve() == pkg_dir and Path(dst).parent.name.startswith("imp-"):
                raise PermissionError(13, "Access is denied", str(src))
            return real_rename(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "unlink", held_unlink)
        monkeypatch.setattr(os, "rename", held_rename)
        monkeypatch.setattr(cpi.shutil, "_use_fd_functions", False)
        monkeypatch.setattr(cpi.time, "sleep", lambda _: None)
        res = await client.post("/api/characters/import", params={"filename": "n.zip", "overwrite": "1"}, content=bad)
        monkeypatch.setattr(os, "unlink", real_unlink)
        monkeypatch.setattr(os, "rename", real_rename)

    assert res.status_code == 422, res.text
    backups = list((get_settings().data_dir / "replaced_characters").glob("natsume-*"))
    assert len(backups) == 1
    assert json.loads((backups[0] / "manifest.json").read_text("utf-8"))["system_prompt"] == "第一版人设"
    assert not list(pkg_dir.glob("natsume-*"))
    _assert_temp_empty()


def test_rmtree_force_keeps_directory_execute_bit_when_removal_fails(tmp_path, monkeypatch):
    """On POSIX, stripping +x from a directory that cannot be removed breaks subsequent scans with EACCES."""
    pkg_dir = tmp_path / "natsume"
    pkg_dir.mkdir()
    (pkg_dir / "held.pth").write_bytes(b"z")

    real_unlink, real_chmod = os.unlink, os.chmod
    dir_modes: list[int] = []

    def held_unlink(path, *args, **kwargs):
        if Path(path).name == "held.pth":
            raise PermissionError(13, "The process cannot access the file", str(path))
        return real_unlink(path, *args, **kwargs)

    def record_chmod(path, mode, *args, **kwargs):
        if Path(path).resolve() == pkg_dir.resolve():
            dir_modes.append(mode)
        return real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", held_unlink)
    monkeypatch.setattr(os, "chmod", record_chmod)
    monkeypatch.setattr(cpi.shutil, "_use_fd_functions", False)

    cpi._rmtree_force(pkg_dir)

    assert dir_modes and all(mode & stat.S_IRWXU == stat.S_IRWXU for mode in dir_modes)


async def test_update_under_another_file_name_asks_to_overwrite_the_installed_character(env):
    """A browser saves a second download as 「爱丽丝 (1).zip」; that is still an update of 爱丽丝."""
    v2 = _make_package_bytes("zip", "alice", "爱丽丝", system_prompt="第二版人设")
    first = await env.post(_make_package_bytes("zip", "alice", "爱丽丝", system_prompt="第一版人设"), "爱丽丝.zip")
    assert first.status_code == 200, first.text
    asked = await env.post(v2, "爱丽丝 (1).zip")
    assert asked.status_code == 409, asked.text
    assert asked.json()["code"] == "package_exists" and asked.json()["names"] == ["爱丽丝"]
    replaced = await env.post(v2, "爱丽丝 (1).zip", overwrite=True)
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["imported"][0]["profile_id"] == first.json()["imported"][0]["profile_id"]
    assert sorted(p.name for p in (env.root / "characters").iterdir()) == ["爱丽丝"]
    assert _prompt_of(env.root / "characters" / "爱丽丝") == "第二版人设"
    _assert_temp_empty()


async def test_update_under_another_file_name_replaces_invalid_package(env):
    broken_dir = env.root / "characters" / "爱丽丝"
    broken_dir.mkdir(parents=True)
    (broken_dir / "manifest.json").write_text(json.dumps({"id": "alice", "name": "爱丽丝"}), encoding="utf-8")
    CharacterManager.get_instance().discover_characters()
    fixed = _make_package_bytes("zip", "alice", "爱丽丝", system_prompt="修复版人设")
    asked = await env.post(fixed, "爱丽丝 (1).zip")
    assert asked.status_code == 409 and asked.json()["names"] == ["爱丽丝"]
    replaced = await env.post(fixed, "爱丽丝 (1).zip", overwrite=True)
    assert replaced.status_code == 200, replaced.text
    assert sorted(p.name for p in (env.root / "characters").iterdir()) == ["爱丽丝"]
    assert _prompt_of(broken_dir) == "修复版人设"


async def test_update_follows_disk_when_folder_changed_without_rescan(env):
    v1 = _make_package_bytes("zip", "alice", "爱丽丝")
    assert (await env.post(v1, "爱丽丝.zip")).status_code == 200
    manifest_path = env.root / "characters" / "爱丽丝" / "manifest.json"
    data = json.loads(manifest_path.read_text("utf-8"))
    manifest_path.write_text(json.dumps({**data, "id": "bob", "name": "鲍勃"}), encoding="utf-8")
    res = await env.post(v1, "alice_v2.zip")
    assert res.status_code == 200, res.text
    assert sorted(p.name for p in (env.root / "characters").iterdir()) == ["alice_v2", "爱丽丝"]
    assert json.loads(manifest_path.read_text("utf-8"))["id"] == "bob"


async def test_package_update_refreshes_the_reference_transcript(env):
    """An update that keeps refs/gentle.wav but changes its text must not leave the old transcript."""
    from galgame2voice.database import crud
    from galgame2voice.database.session import get_db

    old = _make_package_bytes("zip", "alice", "爱丽丝", prefix="alice/", ref_text="古い文章です。")
    new = _make_package_bytes("zip", "alice", "爱丽丝", prefix="alice/", ref_text="新しい文章です。")
    assert (await env.post(old, "a.zip")).status_code == 200
    updated = await env.post(new, "a.zip", overwrite=True)
    assert updated.status_code == 200, updated.text
    async with get_db() as conn:
        (profile,) = [p for p in await crud.list_voice_profiles(conn) if p.name == "爱丽丝"]
    assert profile.ref_audio_path.endswith("refs/gentle.wav")
    assert profile.prompt_text == "新しい文章です。"


async def test_missing_manifest_names_zip_and_folder(env):
    zipped = await env.post(_archive("zip", {"readme.txt": b"no manifest"}), "bad.zip")
    folder = await env.post(_archive("tar", {"角色文件夹/readme.txt": b"no"}), "角色文件夹")
    assert zipped.status_code == 422 and zipped.json()["detail"].startswith("这个压缩包里没有角色包（找不到 manifest.json）")
    folder_detail = folder.json()["detail"]
    assert folder.status_code == 422 and "文件夹" in folder_detail and "压缩包" not in folder_detail


async def test_import_without_voice_weights_succeeds_and_marks_them_missing(env):
    """A package whose manifest names weights it does not contain still imports, flagged as not usable."""
    weightless = _make_package_bytes("zip", "walk_noweight", "缺权重小灯", prefix="walk_noweight/", include_weights=False)
    ready = _make_package_bytes("zip", "walk_alice", "星野爱丽丝", prefix="walk_alice/")
    gpt_only = _make_package_bytes(
        "zip", "walk_gpt_only", "只有一半", prefix="walk_gpt_only/", include_weights=False,
        extra_entries={"walk_gpt_only/gpt.ckpt": b"x" * 1024},
    )
    missing_res = await env.post(weightless, "walk_noweight.zip")
    ready_res = await env.post(ready, "walk_alice.zip")
    half_res = await env.post(gpt_only, "walk_gpt_only.zip")
    profiles = (await env.client.get("/api/voice/profiles")).json()["profiles"]
    for res in (missing_res, ready_res, half_res):
        assert res.status_code == 200, res.text
    missing_item = missing_res.json()["imported"][0]
    assert missing_item["name"] == "缺权重小灯"
    assert missing_item["missing_voice_weights"] is True
    pkg_dir = env.root / "characters" / "walk_noweight"
    assert (pkg_dir / "manifest.json").is_file()
    assert (pkg_dir / "refs" / "gentle.wav").is_file()
    assert not (pkg_dir / "gpt.ckpt").exists()
    assert not (pkg_dir / "sovits.pth").exists()
    assert ready_res.json()["imported"][0]["missing_voice_weights"] is False
    assert half_res.json()["imported"][0]["missing_voice_weights"] is True
    assert [p["name"] for p in profiles if not p.get("is_builtin")] == ["缺权重小灯", "星野爱丽丝", "只有一半"]
    _assert_temp_empty()


async def test_update_without_weights_keeps_the_installed_weights(tmp_path, monkeypatch):
    """An update that leaves out the large model files keeps the ones already installed."""
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    pkg_dir = root / "characters" / "爱丽丝"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        r = await client.post(
            "/api/characters/import", params={"filename": "爱丽丝.zip"}, content=_make_package_bytes("zip", "alice", "爱丽丝")
        )
        assert r.status_code == 200 and r.json()["imported"][0]["missing_voice_weights"] is False
        upd = _make_package_bytes("zip", "alice", "爱丽丝", system_prompt="新版人设", include_weights=False)
        r = await client.post("/api/characters/import", params={"filename": "爱丽丝.zip", "overwrite": "1"}, content=upd)
        prof = (await client.get("/api/voice/profiles")).json()["profiles"][0]
    assert r.status_code == 200, r.text
    assert r.json()["imported"][0]["missing_voice_weights"] is False
    assert (prof["gpt_weights_path"], prof["sovits_weights_path"]) == (
        "characters/爱丽丝/gpt.ckpt", "characters/爱丽丝/sovits.pth"
    )
    assert prof["system_prompt"] == "新版人设"
    assert (pkg_dir / "gpt.ckpt").read_bytes() == b"x" * 1024
    # The backup stays whole, so the next rollback or a manual restore still has everything.
    (backup,) = (get_settings().data_dir / "replaced_characters").iterdir()
    assert (backup / "gpt.ckpt").is_file() and (backup / "sovits.pth").is_file()


async def _custom_voice_from(client: AsyncClient, root: Path, gpt: str, sovits: str) -> int:
    """新建自定义音色 offers the files under characters/, so a voice can use a package's model."""
    own_ref = write_test_wav(root / "audio" / "mine.wav", duration_sec=4.0, sample_rate=8000, amplitude=3)
    made = await client.post(
        "/api/voice/profiles",
        json={
            "name": "爱丽丝 撒娇版",
            "gpt_weights_path": str(root / "characters" / "爱丽丝" / gpt),
            "sovits_weights_path": str(root / "characters" / "爱丽丝" / sovits),
            "ref_audio_path": str(own_ref),
            "prompt_text": "甘えた声。",
        },
    )
    assert made.status_code in (200, 201), made.text
    return made.json()["id"]


async def test_update_with_renamed_weights_keeps_a_custom_voice_built_from_the_old_ones(tmp_path, monkeypatch):
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    v1 = _make_package_bytes("zip", "alice", "爱丽丝", weights=("alice-e10.ckpt", "alice_e10_s200.pth"))
    v2 = _make_package_bytes("zip", "alice", "爱丽丝", weights=("alice-e15.ckpt", "alice_e15_s300.pth"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        assert (await client.post("/api/characters/import", params={"filename": "爱丽丝.zip"}, content=v1)).status_code == 200
        own_id = await _custom_voice_from(client, root, "alice-e10.ckpt", "alice_e10_s200.pth")
        r = await client.post("/api/characters/import", params={"filename": "爱丽丝.zip", "overwrite": "1"}, content=v2)
        assert r.status_code == 200, r.text
        own = (await client.get(f"/api/voice/profiles/{own_id}")).json()["profile"]
        pkg = next(p for p in (await client.get("/api/voice/profiles")).json()["profiles"] if p["name"] == "爱丽丝")
    for key in ("gpt_weights_path", "sovits_weights_path"):
        assert (root / own[key]).is_file(), own[key]
    assert own["gpt_weights_path"].endswith("alice-e10.ckpt")
    # The character itself moves to the new model.
    assert (pkg["gpt_weights_path"], pkg["sovits_weights_path"]) == (
        "characters/爱丽丝/alice-e15.ckpt", "characters/爱丽丝/alice_e15_s300.pth"
    )
    (backup,) = (get_settings().data_dir / "replaced_characters").iterdir()
    assert (backup / "alice-e10.ckpt").is_file() and (backup / "alice_e10_s200.pth").is_file()


async def test_failed_update_restores_the_old_folder_after_keeping_a_custom_voices_files(tmp_path, monkeypatch):
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    pkg_dir = root / "characters" / "爱丽丝"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        v1 = _make_package_bytes("zip", "alice", "爱丽丝", system_prompt="第一版人设")
        assert (await client.post("/api/characters/import", params={"filename": "爱丽丝.zip"}, content=v1)).status_code == 200
        await _custom_voice_from(client, root, "gpt.ckpt", "sovits.pth")
        before = {p.relative_to(pkg_dir).as_posix(): p.read_bytes() for p in pkg_dir.rglob("*") if p.is_file()}
        bad = _make_package_bytes("zip", "alice", "爱丽丝", valid=False)
        r = await client.post("/api/characters/import", params={"filename": "爱丽丝.zip", "overwrite": "1"}, content=bad)
    assert r.status_code == 422, r.text
    assert {p.relative_to(pkg_dir).as_posix(): p.read_bytes() for p in pkg_dir.rglob("*") if p.is_file()} == before
    assert json.loads((pkg_dir / "manifest.json").read_text("utf-8"))["system_prompt"] == "第一版人设"
    _assert_temp_empty()


async def test_overwrite_with_escaped_or_unc_weight_paths_does_not_probe_fs(tmp_path, monkeypatch):
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        v1 = _make_package_bytes("zip", "alice", "爱丽丝", system_prompt="第一版人设")
        assert (await client.post("/api/characters/import", params={"filename": "爱丽丝.zip"}, content=v1)).status_code == 200
        touched: list[str] = []
        for method in ("is_file", "exists", "resolve"):
            orig = getattr(Path, method)
            def _spy(self, *a, _m=method, _orig=orig, **kw):
                if any(tok in str(self).lower() for tok in ("attacker", "win.ini", "external_secret")):
                    touched.append(f"{_m}:{self}")
                    return self if _m == "resolve" else False
                return _orig(self, *a, **kw)
            monkeypatch.setattr(Path, method, _spy)

        for bad_gpt in (r" \\attacker\share\x.ckpt", '"\\\\attacker\\share\\x.ckpt"', r"C:\Windows\win.ini", "../external_secret/evil.pth"):
            upd = _make_package_bytes("zip", "alice", "爱丽丝", include_weights=False, weights=(bad_gpt, "sovits.pth"))
            res = await client.post("/api/characters/import", params={"filename": "爱丽丝.zip", "overwrite": "1"}, content=upd)
            assert res.status_code == 422, res.text
        assert touched == []
    assert json.loads((root / "characters" / "爱丽丝" / "manifest.json").read_text("utf-8"))["system_prompt"] == "第一版人设"


async def test_batch_update_keeps_other_packages_voice_on_carried_weights(tmp_path, monkeypatch):
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    alice_v1 = _make_package_bytes("zip", "alice", "爱丽丝", prefix="alice/", weights=("alice-e10.ckpt", "alice-e10.pth"))
    bob_v1 = _make_package_bytes("zip", "bob", "鲍勃", prefix="bob/", weights=("bob.ckpt", "bob.pth"))
    batch = io.BytesIO()
    with zipfile.ZipFile(batch, "w") as out:
        for payload in (
            _make_package_bytes("zip", "alice", "爱丽丝", prefix="alice/", weights=("alice-e15.ckpt", "alice-e15.pth")),
            _make_package_bytes("zip", "bob", "鲍勃", prefix="bob/", system_prompt="新版鲍勃", weights=("bob.ckpt", "bob.pth")),
        ):
            with zipfile.ZipFile(io.BytesIO(payload)) as src:
                for entry in src.namelist():
                    out.writestr(entry, src.read(entry))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        assert (await client.post("/api/characters/import", params={"filename": "alice.zip"}, content=alice_v1)).status_code == 200
        assert (await client.post("/api/characters/import", params={"filename": "bob.zip"}, content=bob_v1)).status_code == 200
        profiles = (await client.get("/api/voice/profiles")).json()["profiles"]
        bob_id = next(p["id"] for p in profiles if p["name"] == "鲍勃")
        put = await client.put(
            f"/api/voice/profiles/{bob_id}",
            json={
                "gpt_weights_path": str(root / "characters" / "alice" / "alice-e10.ckpt"),
                "sovits_weights_path": str(root / "characters" / "alice" / "alice-e10.pth"),
            },
        )
        assert put.status_code == 200, put.text
        res = await client.post("/api/characters/import", params={"filename": "both.zip", "overwrite": "1"}, content=batch.getvalue())
        assert res.status_code == 200, res.text
        profiles = {p["name"]: p for p in (await client.get("/api/voice/profiles")).json()["profiles"]}

    assert (profiles["爱丽丝"]["gpt_weights_path"], profiles["爱丽丝"]["sovits_weights_path"]) == (
        "characters/alice/alice-e15.ckpt", "characters/alice/alice-e15.pth",
    )
    assert (profiles["鲍勃"]["gpt_weights_path"], profiles["鲍勃"]["sovits_weights_path"]) == (
        "characters/alice/alice-e10.ckpt", "characters/alice/alice-e10.pth",
    )
    assert (root / "characters" / "alice" / "alice-e10.ckpt").is_file()
    assert (root / "characters" / "alice" / "alice-e10.pth").is_file()


async def test_import_exceeding_size_limit_returns_413(env, monkeypatch):
    monkeypatch.setattr(cpi, "MAX_IMPORT_BYTES", 512)
    payload = _make_package_bytes("zip", "alice", "爱丽丝")
    assert len(payload) > 512
    assert (await env.post(payload, "alice.zip")).status_code == 413
    _assert_temp_empty()


async def test_import_corrupt_deflate_zip_returns_400_chinese(env):
    corrupted = bytearray(_archive("zip", {"manifest.json": b"{\"id\": \"alice\", \"name\": \"Alice\"}" * 20},
                                   zip_compression=zipfile.ZIP_DEFLATED))
    # Corrupt compressed payload right after the 30-byte local header + filename
    corrupted[43:53] = b"\xff" * 10
    res = await env.post(bytes(corrupted), "corrupt.zip")
    assert res.status_code == 400, res.text
    detail = res.json()["detail"]
    assert "压缩包已损坏" in detail
    assert "decompressing" not in detail.lower()
    _assert_temp_empty()


@pytest.mark.parametrize(
    ("filename", "entry", "manifest_text", "expected"),
    [
        ("bad_schema.zip", "bad_schema/manifest.json", '{"emotions": ["bad"]}', ("缺少 id、name", "emotions 的格式不对")),
        ("bad_json.zip", "bad_json/manifest.json", '{\n  "id": "x",\n  invalid\n}', ("manifest.json 不是有效的 JSON（第 3 行附近）",)),
        (
            "cafe_bg.zip",
            "cafe/manifest.json",
            '{"version": 1, "work": "cafe", "backgrounds": [{"id": "room", "name": "房间", "variants": {}}]}',
            ("这是背景包，不是角色包", "backgrounds"),
        ),
    ],
    ids=["schema_error", "json_syntax_error", "background_pack"],
)
async def test_import_reports_bad_manifest_and_background_pack_in_chinese(env, filename, entry, manifest_text, expected):
    res = await env.post(_archive("zip", {entry: manifest_text.encode("utf-8")}), filename)
    assert res.status_code == 422, res.text
    detail = res.json()["detail"]
    for phrase in expected:
        assert phrase in detail
    for leak in ("validation error", "Field required", "Expecting", "JSONDecodeError", "http://", "https://"):
        assert leak.lower() not in detail.lower()
    _assert_no_characters(env.root)
    _assert_temp_empty()


async def test_import_program_folder_zip_skips_background_pack(tmp_path, monkeypatch):
    """A zip laid out like the program folder holds characters/ and backgrounds/ side by side.

    The background pack used to refuse the whole import, so the character in it was never added.
    """
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    bg_manifest = {"version": 1, "work": "senren", "backgrounds": [{"id": "room", "name": "房间", "variants": {}}]}
    payload = _make_package_bytes(
        "zip",
        "yoshino",
        "芳乃",
        prefix="characters/芳乃/",
        extra_entries={"backgrounds/senren/manifest.json": json.dumps(bg_manifest, ensure_ascii=False).encode("utf-8")},
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        res = await client.post("/api/characters/import", params={"filename": "senren_pack.zip"}, content=payload)
    assert res.status_code == 200, res.text
    assert [item["name"] for item in res.json()["imported"]] == ["芳乃"]
    assert (root / "characters" / "芳乃" / "manifest.json").is_file()
    assert not (root / "characters" / "senren").exists()
    _assert_temp_empty()


@pytest.mark.parametrize(("exc", "code", "msg"), [
    pytest.param(OSError(errno.ENOSPC, "No space left on device"), 507, "磁盘空间不足", id="disk_full"),
    pytest.param(PermissionError(errno.EACCES, "Permission denied"), 403, "数据目录没有写入权限，角色包未能导入。请把程序文件夹移到有写入权限的位置后重试。", id="permission_denied"),
    pytest.param(OSError(errno.ENAMETOOLONG, "File name too long", "extracted/manifest.json"), 409, "路径太长", id="long_path"),
])
async def test_import_extract_disk_permission_and_long_path_errors(env, monkeypatch, exc, code, msg):
    real_open = Path.open

    def fake_open(self, *a, **kw):
        if "extracted" in self.parts:
            raise exc
        return real_open(self, *a, **kw)

    monkeypatch.setattr(Path, "open", fake_open)
    res = await env.post(_make_package_bytes("zip", "a", "甲"), "a.zip")
    detail = res.json()["detail"]
    assert res.status_code == code and msg in detail and "压缩包已损坏" not in detail
    _assert_temp_empty()


@pytest.mark.parametrize("fmt", ["zip", "tar"])
async def test_import_skips_files_macos_and_windows_add(env, fmt):
    """Finder's __MACOSX folder, .DS_Store and "Icon\\r" are not package files; "Icon\\r" used to fail the import."""
    junk = {
        "__MACOSX/._manifest.json": b"\x00\x05\x16\x07",
        "__MACOSX/refs/._gentle.wav": b"\x00\x05\x16\x07",
        ".DS_Store": b"Bud1",
        "refs/.DS_Store": b"Bud1",
        "Icon\r": b"",
        "Thumbs.db": b"\xd0\xcf",
    }
    res = await env.post(_make_package_bytes(fmt, "mika", "美嘉", extra_entries=junk), f"mika.{fmt}")
    assert res.status_code == 200, res.text
    installed = env.root / "characters" / "mika"
    names = sorted(p.relative_to(installed).as_posix() for p in installed.rglob("*"))
    assert names == ["gpt.ckpt", "manifest.json", "refs", "refs/gentle.wav", "sovits.pth"]
    _assert_temp_empty()


async def test_import_rejects_escaped_or_unc_weight_paths_without_fs_probe(tmp_path, monkeypatch):
    proj, outside = tmp_path / "proj", tmp_path / "external_secret" / "evil.pth"
    proj.mkdir()
    outside.parent.mkdir()
    outside.write_bytes(b"evil")
    root, app = _setup_app(proj, monkeypatch)
    await init_db()
    touched: list[str] = []
    for method in ("is_file", "exists", "resolve"):
        orig = getattr(Path, method)

        def _spy(self, *a, _m=method, _orig=orig, **kw):
            if any(tok in str(self).lower() for tok in ("attacker", "win.ini", "external_secret")):
                touched.append(f"{_m}:{self}")
                return self if _m == "resolve" else False
            return _orig(self, *a, **kw)
        monkeypatch.setattr(Path, method, _spy)

    def _pkg(pid: str, name: str, gpt: str = "gpt.ckpt", sovits: str = "sovits.pth", extra: dict[str, bytes] | None = None) -> bytes:
        manifest = {"id": pid, "name": name, "gpt_weights": gpt, "sovits_weights": sovits,
                    "emotions": {"gentle": {"audio": "refs/gentle.wav", "text": "優しい声。", "lang": "ja"}}}
        return _make_package_bytes("zip", pid, name, include_weights=(gpt == "gpt.ckpt"),
                                   extra_entries={"manifest.json": json.dumps(manifest, ensure_ascii=False).encode(), **(extra or {})})

    bad_cases = [
        _pkg("unc_sp", "空格网络", gpt=r" \\attacker\share\x.ckpt"),
        _pkg("unc_qt", "引号网络", gpt='"\\\\attacker\\share\\x.ckpt"'),
        _pkg("abs_out", "包外绝对", gpt=r"C:\Windows\win.ini"),
        _pkg("ptr_unc", "指针网络", extra={"sovits.pth": b'"\\\\attacker\\share\\x.pth'}),
        _pkg("ptr_out", "指针包外", extra={"sovits.pth": str(outside).encode()}),
    ]
    shared_pth = root / "models" / "共享模型.pth"
    shared_pth.parent.mkdir(parents=True)
    shared_pth.write_bytes(b"y" * 4096)
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        for idx, payload in enumerate(bad_cases):
            assert (await client.post("/api/characters/import", params={"filename": f"b{idx}.zip"}, content=payload)).status_code == 422
        assert touched == []
        assert [p for p in (await client.get("/api/voice/profiles")).json()["profiles"] if not p.get("is_builtin")] == []
        ok_cn = _pkg("cn_ok", "中文角色", gpt="权重/模型.ckpt", sovits="权重/模型.pth",
                     extra={"权重/模型.ckpt": b"x" * 1024, "权重/模型.pth": b"y" * 1024})
        ok_ptr = _pkg("ptr_ok", "指针角色", extra={"sovits.pth": str(shared_pth).encode()})
        for fname, payload in (("cn.zip", ok_cn), ("ptr.zip", ok_ptr)):
            res = await client.post("/api/characters/import", params={"filename": fname}, content=payload)
            assert res.status_code == 200 and res.json()["imported"][0]["missing_voice_weights"] is False


@pytest.mark.parametrize("fmt", ["zip", "tar"])
async def test_import_rejects_archive_exceeding_member_limit(env, monkeypatch, fmt):
    monkeypatch.setattr(cpi, "MAX_IMPORT_MEMBERS", 5)
    names = [f"pack/empty_{i}.txt" for i in range(5)] + ["__MACOSX/._empty_0.txt"]
    payload = _archive(fmt, {name: b"" for name in names}, tar_format=tarfile.DEFAULT_FORMAT)
    res = await env.post(payload, f"many.{fmt}")
    assert res.status_code == 413, res.text
    assert res.json()["detail"] == "角色包里的文件太多（超过 50000 个），已停止导入。请确认选对了文件。"
    _assert_no_characters(env.root)
    _assert_temp_empty()


async def test_import_rejects_oversized_manifest_without_reading_it(env, monkeypatch):
    base = json.dumps({"id": "huge", "name": "大清单", "gpt_weights": "gpt.ckpt", "sovits_weights": "sovits.pth", "emotions": {"gentle": {"audio": "refs/gentle.wav", "text": "声。", "lang": "ja"}}}).encode("utf-8")
    oversized = base + b" " * (1024 * 1024 + 1 - len(base))
    assert len(oversized) == 1024 * 1024 + 1
    payload = _make_package_bytes("zip", "huge", "大清单", extra_entries={"manifest.json": oversized})
    read_manifests: list[Path] = []
    real_read_text = Path.read_text

    def _spy_read_text(self, *args, **kwargs):
        if self.name == "manifest.json":
            read_manifests.append(self)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _spy_read_text)
    res = await env.post(payload, "huge.zip")
    assert res.status_code == 422, res.text
    assert "manifest.json 太大" in res.json()["detail"]
    assert read_manifests == []
    _assert_no_characters(env.root)
    _assert_temp_empty()


async def test_windows_style_paths_in_manifest_import_and_resolve(env):
    """A package written on Windows may use "refs\\gentle.wav" in manifest.json; it must import on Linux too."""
    manifest = {
        "id": "yuzu", "name": "柚子", "system_prompt": "你是柚子",
        "gpt_weights": "weights\\gpt.ckpt", "sovits_weights": "weights\\sovits.pth",
        "emotions": {"gentle": {"audio": "refs\\gentle.wav", "text": "優しい声。", "lang": "ja"}},
    }
    response = await env.post(_archive("zip", {
        "yuzu/manifest.json": json.dumps(manifest, ensure_ascii=False).encode(),
        "yuzu/refs/gentle.wav": _wav_bytes(),
        "yuzu/weights/gpt.ckpt": b"x" * 1024,
        "yuzu/weights/sovits.pth": b"y" * 1024,
    }), "yuzu.zip")
    assert response.status_code == 200, response.text
    package = CharacterManager.get_instance().get_character("yuzu")
    assert package.resolve_audio_path(package.manifest.emotions["gentle"].audio).is_file()
    for field in ("gpt_weights", "sovits_weights"):
        assert (env.root / package.resolve_weight_path(field)).is_file()


@pytest.mark.parametrize("fmt", ["zip", "tar"])
async def test_package_with_decomposed_names_imports(env, fmt):
    """Packages zipped on macOS store names decomposed (NFD) while manifest.json is typed composed (NFC)."""
    audio = "refs/がっかり.wav"
    manifest = {
        "id": "yuzu", "name": "柚子", "system_prompt": "你是柚子",
        "gpt_weights": "gpt.ckpt", "sovits_weights": "sovits.pth",
        "emotions": {"gentle": {"audio": audio, "text": "優しい声。", "lang": "ja"}},
    }
    payload = _archive(fmt, {
        "yuzu/manifest.json": json.dumps(manifest, ensure_ascii=False).encode(),
        unicodedata.normalize("NFD", f"yuzu/{audio}"): _wav_bytes(),
        "yuzu/gpt.ckpt": b"x" * 1024,
        "yuzu/sovits.pth": b"y" * 1024,
    }, tar_format=tarfile.PAX_FORMAT)
    response = await env.post(payload, f"yuzu.{fmt}")
    assert response.status_code == 200, response.text
    assert (env.root / "characters" / "yuzu" / audio).is_file()


# A server that stops mid-import leaves its upload (up-*.bin) and staging folder (imp-*) behind.
def _leftovers(data_dir, age_seconds, *, part_bytes: bytes = b"PK\0"):
    temp_root = data_dir / "character_import"
    staging = temp_root / "imp-abc123" / "extracted" / "yuzu"
    staging.mkdir(parents=True)
    (staging / "gpt.ckpt").write_bytes(b"x" * 1024)
    upload = temp_root / "up-def456.bin"
    upload.write_bytes(b"PK" + b"\0" * 1024)
    redeem = temp_root / "dl-other.zip.import"
    redeem.write_bytes(b"PK" + b"\0" * 1024)
    part = temp_root / "dl-alice.zip.part"
    part.write_bytes(part_bytes)
    unrelated = temp_root / "notes.txt"
    unrelated.write_text("keep")
    old = time.time() - age_seconds
    for path in (temp_root / "imp-abc123", upload, redeem, part):
        os.utime(path, (old, old))
    return temp_root / "imp-abc123", upload, redeem, part, unrelated


@pytest.mark.parametrize("via_redeem", [False, True])
async def test_import_time_sweep_removes_only_stale_leftovers(tmp_path, monkeypatch, via_redeem):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    CharacterManager.reset_instance()
    pkg = _make_package_bytes("zip", "alice", "爱丽丝")
    data_dir = get_settings().data_dir
    stale_dir, stale_upload, stale_redeem, kept_part, unrelated = _leftovers(data_dir, 2 * 86400, part_bytes=pkg)
    fresh_upload = data_dir / "character_import" / "up-running.bin"
    fresh_upload.write_bytes(b"PK")  # another import still streaming
    await init_db()
    async with AsyncClient(transport=ASGITransport(app=main_module.create_app()), base_url=BASE_URL) as c:
        if via_redeem:
            pkg_info = {"id": "alice", "name": "爱丽丝", "size": len(pkg), "sha256": hashlib.sha256(pkg).hexdigest(), "remaining": 1}
            monkeypatch.setattr(package_redeem, "_packages", AsyncMock(return_value=[pkg_info]))
            res = await c.post("/api/characters/redeem/download", json={"code": encode_code("https://dist.example.com", b"x" * 32), "package_id": "alice"})
        else:
            res = await c.post("/api/characters/import", params={"filename": "alice.zip"}, content=pkg)
    assert res.status_code == 200, res.text
    assert not stale_dir.exists() and not stale_upload.exists() and not stale_redeem.exists()
    assert fresh_upload.exists() and unrelated.exists() and (via_redeem or kept_part.exists())


async def test_startup_removes_every_leftover(tmp_path, monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    staging, upload, redeem, kept_part, unrelated = _leftovers(get_settings().data_dir, 60)
    monkeypatch.setattr(main_module, "_init_database_and_characters", AsyncMock())
    monkeypatch.setattr(main_module, "_init_gpt_sovits_client", AsyncMock())

    async def cleanup_loop(**kwargs):
        await asyncio.Event().wait()

    async def shutdown(settings, cleanup_task):
        cleanup_task.cancel()
        await asyncio.gather(cleanup_task, return_exceptions=True)

    monkeypatch.setattr(main_module, "_audio_cleanup_loop", cleanup_loop)
    monkeypatch.setattr(main_module, "_shutdown_services", shutdown)
    async with main_module.lifespan(MagicMock()):
        assert not staging.exists() and not upload.exists() and not redeem.exists()
        assert kept_part.exists() and unrelated.exists()


# Zips made by Windows Explorer store names in the local code page without the UTF-8 flag. A cp932 zip used
# to be decoded as GBK, and on Windows zipfile turns every 0x5C byte of such a name (the second byte of 黒
# in GBK and ソ in cp932) into "/".
def _legacy_zip(entries: dict[str, bytes], enc: str) -> bytes:
    buf = io.BytesIO()
    swaps = []
    with zipfile.ZipFile(buf, "w") as zf:
        for i, (name, data) in enumerate(entries.items()):
            raw = name.encode(enc)
            placeholder = (f"{i:02d}" + "q" * len(raw))[: len(raw)]
            swaps.append((placeholder.encode(), raw))
            zf.writestr(placeholder, data)
    blob = buf.getvalue()
    for placeholder, raw in swaps:
        blob = blob.replace(placeholder, raw)
    return blob


def _legacy_manifest(audio: str) -> bytes:
    return json.dumps({
        "id": "yuzu", "name": "柚子",
        "emotions": {"gentle": {"audio": audio, "text": "声。", "lang": "ja"}},
    }, ensure_ascii=False).encode()


@pytest.mark.parametrize(("enc", "audio", "windows"), [
    *[(enc, audio, windows) for windows in (False, True) for enc, audio in (
        ("cp932", "refs/通常ボイス.wav"),
        ("cp932", "refs/ソフト.wav"),
        ("gbk", "refs/温柔语气.wav"),
        ("gbk", "refs/黒猫.wav"),
        ("cp950", "refs/溫柔語氣.wav"),
        ("cp950", "參考音頻/平靜.wav"),
        ("cp950", "refs/許願.wav"),
    )],
    ("utf-8", "refs/通常ボイス.wav", False),
])
def test_legacy_zip_names_extract_under_their_real_name(tmp_path, monkeypatch, enc, audio, windows):
    blob = _legacy_zip({"yuzu/manifest.json": _legacy_manifest(audio), f"yuzu/{audio}": b"RIFF"}, enc)
    if windows:
        monkeypatch.setattr(zipfile.os, "sep", "\\")  # what zipfile sees on Windows
    archive = tmp_path / "a.zip"
    archive.write_bytes(blob)
    out = tmp_path / "out"
    extract_archive_safely(archive, "zip", out)
    monkeypatch.undo()
    names = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())
    assert names == sorted(["yuzu/manifest.json", f"yuzu/{audio}"])


async def test_traditional_chinese_windows_zip_imports(env):
    """Explorer / 7-Zip on Traditional Chinese Windows store names in cp950 (Big5)."""
    audio = "refs/溫柔語氣.wav"
    manifest = {
        "id": "yuzu", "name": "柚子", "system_prompt": "你是柚子",
        "gpt_weights": "gpt.ckpt", "sovits_weights": "sovits.pth",
        "emotions": {"gentle": {"audio": audio, "text": "溫柔的聲音。", "lang": "zh"}},
    }
    blob = _legacy_zip({
        "yuzu/manifest.json": json.dumps(manifest, ensure_ascii=False).encode(),
        f"yuzu/{audio}": _wav_bytes(), "yuzu/gpt.ckpt": b"x" * 1024, "yuzu/sovits.pth": b"y" * 1024,
    }, "cp950")
    response = await env.post(blob, "yuzu.zip")
    assert response.status_code == 200, response.text
    assert (env.root / "characters" / "yuzu" / audio).is_file()


# v2 portraits: with ASCII audio names, only expressions.json (costume folder keys, sprite files) tells cp932 from GBK.
@pytest.mark.parametrize(("folder", "enc", "costume_name", "sprite", "file"), [
    ("四季ナツメ", "cp932", None, "smile", "笑顔.png"),
    ("四季ナツメ", "cp932", "学校の制服", "01", "01.png"),
    ("四季夏目", "gbk", "校服", "01", "01.png"),
])
def test_portrait_names_pick_the_zip_name_encoding(tmp_path, folder, enc, costume_name, sprite, file):
    costume = {"sprites": {sprite: {"file": file}}, **({"name": costume_name} if costume_name else {})}
    expressions = json.dumps({
        "costumes": {"制服": costume}, "faces": {sprite: {"label": "笑"}}, "expression_sets": {"happy": [{"id": sprite}]},
    }, ensure_ascii=False).encode()
    png = b"\x89PNG\r\n\x1a\n" + b"\0" * 8 + (10).to_bytes(4, "big") * 2
    entries = {
        f"{folder}/manifest.json": _legacy_manifest("refs/gentle.wav"),
        f"{folder}/refs/gentle.wav": b"RIFF",
        f"{folder}/portrait/expressions.json": expressions,
        f"{folder}/portrait/制服/{file}": png,
    }
    archive = tmp_path / "a.zip"
    archive.write_bytes(_legacy_zip(entries, enc))
    out = tmp_path / "out"
    extract_archive_safely(archive, "zip", out)
    assert sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()) == sorted(entries)
    assert load_portrait_manifest(out / folder / "portrait") is not None


def test_manifest_probe_bounds_forged_size_and_manifest_count(monkeypatch):
    big = b'{"x":"' + b"a" * (16 * 1024 * 1024) + b'"}'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("yuzu/manifest.json", big)
        raw = "refs/温柔语气.wav".encode("gbk")
        zf.writestr("q" * len(raw), b"RIFF")
    blob = buf.getvalue().replace(b"q" * len(raw), raw)
    real_size = struct.pack("<I", len(big))
    assert blob.count(real_size) == 2
    blob = blob.replace(real_size, struct.pack("<I", 64))

    tracemalloc.start()
    try:
        with zipfile.ZipFile(io.BytesIO(blob), "r") as zf:
            assert zf.getinfo("yuzu/manifest.json").file_size == 64
            cpi._choose_zip_name_encoding(zf)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 4 * cpi._MAX_MANIFEST_PROBE_BYTES

    many = {f"p{i}/manifest.json": _legacy_manifest("refs/温柔语气.wav") for i in range(15)}
    many["refs/温柔语气.wav"] = b"RIFF"
    orig_probe = cpi._manifest_strings
    calls = []
    monkeypatch.setattr(cpi, "_manifest_strings", lambda zf, info: calls.append(info.filename) or orig_probe(zf, info))
    with zipfile.ZipFile(io.BytesIO(_legacy_zip(many, "gbk")), "r") as zf:
        cpi._choose_zip_name_encoding(zf)
    assert len(calls) <= 8


# A character package named like a voice the user made asks before taking that voice over.
def _own_voice_files(root: Path, name: str = "爱丽丝") -> dict[str, str]:
    own = root / "my"
    own.mkdir(exist_ok=True)
    (own / "g.ckpt").write_bytes(b"g" * 1024)
    (own / "s.pth").write_bytes(b"s" * 1024)
    write_test_wav(own / "ref.wav", duration_sec=5.0, sample_rate=8000, amplitude=2)
    return {
        "name": name,
        "gpt_weights_path": str(own / "g.ckpt"),
        "sovits_weights_path": str(own / "s.pth"),
        "ref_audio_path": str(own / "ref.wav"),
        "prompt_text": "自作の声です。",
        "system_prompt": "我自己写的人设",
    }


async def _create_own_voice(env, name: str = "爱丽丝") -> int:
    created = await env.client.post("/api/voice/profiles", json=_own_voice_files(env.root, name))
    assert created.status_code in (200, 201), created.text
    return created.json()["id"]


async def _voice_profiles(env) -> dict[int, dict]:
    return {p["id"]: p for p in (await env.client.get("/api/voice/profiles")).json()["profiles"]}


def _import_alice(env, **params):
    return env.client.post(
        "/api/characters/import",
        params={"filename": "a.zip", **params},
        content=_make_package_bytes("zip", "alice", "爱丽丝", system_prompt="角色包的人设"),
    )


async def test_import_asks_before_taking_over_an_own_voice_of_the_same_name(env):
    own_id = await _create_own_voice(env)
    res = await _import_alice(env)
    assert res.status_code == 409
    assert res.json()["code"] == "own_voice_same_name" and res.json()["names"] == ["爱丽丝"]
    assert not (env.root / "characters" / "alice").exists()
    own = (await _voice_profiles(env))[own_id]
    assert own["name"] == "爱丽丝" and own["system_prompt"] == "我自己写的人设"


async def test_keep_both_renames_the_own_voice_and_leaves_its_persona(env):
    own_id = await _create_own_voice(env)
    res = await _import_alice(env, same_name="keep_both")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["kept_own_voices"] == [{"name": "爱丽丝", "renamed_to": "爱丽丝（自建）"}]
    profiles = await _voice_profiles(env)
    own = profiles[own_id]
    assert own["name"] == "爱丽丝（自建）"
    assert own["system_prompt"] == "我自己写的人设" and own["prompt_text"] == "自作の声です。"
    package_id = body["imported"][0]["profile_id"]
    assert package_id != own_id
    assert profiles[package_id]["name"] == "爱丽丝" and profiles[package_id]["system_prompt"] == "角色包的人设"


async def test_replace_lets_the_package_take_over_the_own_voice(env):
    own_id = await _create_own_voice(env)
    res = await _import_alice(env, same_name="replace")
    assert res.status_code == 200, res.text
    assert res.json()["imported"][0]["profile_id"] == own_id
    own = (await _voice_profiles(env))[own_id]
    assert own["system_prompt"] == "角色包的人设" and own["prompt_text"] == "爱丽丝の優しい声。"
    assert own["gpt_weights_path"] == "characters/a/gpt.ckpt" and own["sovits_weights_path"] == "characters/a/sovits.pth"
    assert own["ref_audio_path"] == "characters/a/refs/gentle.wav"


async def test_failed_replace_gives_the_own_voice_back(env, monkeypatch):
    own_id = await _create_own_voice(env)

    def fail_after_takeover(_pkg):
        raise cpi._ImportValidationError("导入中途失败")

    monkeypatch.setattr(cpi, "_package_missing_voice_weights", fail_after_takeover)
    res = await _import_alice(env, same_name="replace")
    assert res.status_code == 422, res.text
    own = (await _voice_profiles(env))[own_id]
    assert own["name"] == "爱丽丝" and own["system_prompt"] == "我自己写的人设"
    async with get_db() as conn:
        row = await (await conn.execute("SELECT package_id FROM voice_profiles WHERE id = ?;", (own_id,))).fetchone()
    assert row["package_id"] is None


async def test_keep_both_renames_name_and_alias_own_voices(env):
    id_name = await _create_own_voice(env, "爱丽丝")
    id_alias = await _create_own_voice(env, "alice")
    res = await _import_alice(env)
    assert res.status_code == 409 and res.json()["names"] == ["爱丽丝", "alice"]
    res = await _import_alice(env, same_name="keep_both")
    assert res.status_code == 200, res.text
    profiles = await _voice_profiles(env)
    assert profiles[id_name]["name"] == "爱丽丝（自建）" and profiles[id_alias]["name"] == "alice（自建）"
    assert profiles[id_alias]["system_prompt"] == "我自己写的人设"
    assert res.json()["imported"][0]["profile_id"] not in (id_name, id_alias)


async def test_non_list_aliases_returns_422_instead_of_500_or_char_clash(env):
    await _create_own_voice(env, "小")
    for bad_aliases in (123, "小爱"):
        bad = {"manifest.json": json.dumps({"id": "alice", "name": "爱丽丝", "aliases": bad_aliases}).encode()}
        res = await env.post(_make_package_bytes("zip", "alice", "爱丽丝", extra_entries=bad), "a.zip")
        assert res.status_code == 422, res.text


async def test_reimporting_an_installed_package_does_not_ask(env):
    assert (await _import_alice(env)).status_code == 200
    res = await _import_alice(env, overwrite="1")
    assert res.status_code == 200, res.text


async def test_rescan_of_a_hand_copied_package_keeps_the_own_voice(env):
    own_id = await _create_own_voice(env)
    # The README also lets players unzip a package into characters/ and click 扫描.
    pkg = _make_package_bytes("zip", "alice", "爱丽丝", system_prompt="角色包的人设")
    with zipfile.ZipFile(io.BytesIO(pkg)) as zf:
        zf.extractall(env.root / "characters" / "爱丽丝")
    res = await env.client.post("/api/characters/rescan")
    assert res.status_code == 200, res.text
    profiles = await _voice_profiles(env)
    own = profiles[own_id]
    assert own["name"] == "爱丽丝（自建）" and own["system_prompt"] == "我自己写的人设"
    package_rows = [p for p in profiles.values() if p["name"] == "爱丽丝"]
    assert len(package_rows) == 1 and package_rows[0]["id"] != own_id
    assert package_rows[0]["system_prompt"] == "角色包的人设"
    saved = await env.client.put(f"/api/characters/{own_id}/system-prompt", json={"system_prompt": "再改一次"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["manifest_path"] is None


async def test_replace_only_marks_the_replaced_voice_not_other_alias_own_voices(env):
    id_name = await _create_own_voice(env, "爱丽丝")
    id_alias = await _create_own_voice(env, "alice")
    res = await _import_alice(env, same_name="replace")
    assert res.status_code == 200, res.text
    assert res.json()["imported"][0]["profile_id"] == id_name
    async with get_db() as conn:
        alias_row = await (await conn.execute("SELECT package_id FROM voice_profiles WHERE id = ?;", (id_alias,))).fetchone()
    assert alias_row["package_id"] is None

    # When the package later renames itself, the untouched alias own voice must not be overwritten as the package's row.
    manifest_path = env.root / "characters" / "a" / "manifest.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["name"] = "爱丽丝·新"
    manifest_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    rescan = await env.client.post("/api/characters/rescan")
    assert rescan.status_code == 200, rescan.text
    profiles = await _voice_profiles(env)
    assert profiles[id_name]["name"] == "爱丽丝·新"
    assert profiles[id_alias]["name"] == "alice（自建）"
    assert profiles[id_alias]["system_prompt"] == "我自己写的人设"
class SharingViolation(PermissionError):
    """What Windows raises while antivirus or OneDrive still holds a file (WinError 32)."""

    def __init__(self, filename):
        super().__init__(13, "另一个程序正在使用此文件，进程无法访问。", str(filename))
        self.winerror = 32


@pytest.mark.parametrize("held_attempts", [1, 10**6])
async def test_import_succeeds_when_upload_is_briefly_or_stubbornly_held(tmp_path, monkeypatch, held_attempts):
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    monkeypatch.setattr(cpi, "TEMP_FILE_DELETE_WAIT_SECONDS", 0.2, raising=False)
    real_unlink, held = Path.unlink, {"left": held_attempts}

    def unlink(self, missing_ok=False):
        if self.name.startswith("up-") and self.name.endswith(".bin") and self.exists() and held["left"] > 0:
            held["left"] -= 1
            raise SharingViolation(self)
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        res = await client.post(
            "/api/characters/import",
            params={"filename": "alice.zip"},
            content=_make_package_bytes("zip", "alice", "爱丽丝", prefix="alice/"),
        )
        profiles = (await client.get("/api/voice/profiles")).json()["profiles"]
    assert res.status_code == 200, res.text
    assert (root / "characters" / "alice" / "manifest.json").is_file()
    assert "爱丽丝" in [p["name"] for p in profiles]


async def test_a_different_character_in_a_same_named_archive_gets_its_own_folder(env):
    """Two authors both send 「角色包.zip」: the second character must not ask to replace the first."""
    assert (await env.post(_make_package_bytes("zip", "alice", "爱丽丝"), "角色包.zip")).status_code == 200
    second = await env.post(_make_package_bytes("zip", "natsume", "夏目"), "角色包.zip")
    assert second.status_code == 200, second.text
    assert second.json()["imported"][0]["folder"] == "角色包 (2)"
    third = await env.post(_make_package_bytes("zip", "yoshino", "芳乃"), "角色包.zip")
    assert third.json()["imported"][0]["folder"] == "角色包 (3)"
    names = {p["name"] for p in (await env.client.get("/api/voice/profiles")).json()["profiles"]}
    assert {"爱丽丝", "夏目", "芳乃"} <= names
    # The same character again is still an update of its own folder.
    again = await env.post(_make_package_bytes("zip", "natsume", "夏目"), "角色包.zip")
    assert again.status_code == 409 and again.json()["names"] == ["角色包 (2)"]


async def test_import_errors_say_what_to_do_next(env):
    """What people really end up with: a cut-off download, a login page, an empty file, an archive in an archive."""
    good = _make_package_bytes("zip", "alice", "爱丽丝")
    for content, expected in (
        (good[: len(good) // 2], "重新下载"),
        (b"\n<!DOCTYPE html><html>login</html>", "其实是一个网页"),
        (b"", "重新下载"),
        (_archive("zip", {"readme.txt": b"hi", "in/爱丽丝.zip": good}), "再导入里面的「爱丽丝.zip」"),
    ):
        res = await env.post(content, "包.zip")
        assert res.status_code in (400, 422) and expected in res.json()["detail"], res.text


async def test_overwrite_question_carries_the_characters_name(env):
    pack = _make_package_bytes("zip", "alice", "爱丽丝")
    assert (await env.post(pack, "下载 (3).zip")).status_code == 200
    body = (await env.post(pack, "下载 (3).zip")).json()
    assert body["names"] == ["下载 (3)"] and body["display_names"] == ["爱丽丝"]
