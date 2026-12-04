"""Focused integration and security tests for POST /api/characters/import."""

from __future__ import annotations

import errno
import io
import json
import os
from pathlib import Path
import stat
import tarfile
import wave
import zipfile

from fastapi import HTTPException
import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.config import get_settings
from galgame2voice.database.session import init_db
from galgame2voice.main import create_app
from galgame2voice.services import character_package_import as cpi
from galgame2voice.services.character_manager import CharacterManager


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
    wav_buf = io.BytesIO()
    with wave.open(wav_buf, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\x01\x00" * 8000 * 4)
    manifest: dict[str, object] = {"id": pkg_id, "name": name, "system_prompt": system_prompt or f"你是{name}"}
    if valid:
        manifest.update(
            {
                "gpt_weights": weights[0],
                "sovits_weights": weights[1],
                "emotions": {"gentle": {"audio": "refs/gentle.wav", "text": ref_text or f"{name}の優しい声。", "lang": "ja"}},
            }
        )
    asset_entries: dict[str, bytes] = {}
    if valid:
        asset_entries[f"{prefix}refs/gentle.wav"] = wav_buf.getvalue()
        if include_weights:
            asset_entries[f"{prefix}{weights[0]}"] = b"x" * 1024
            asset_entries[f"{prefix}{weights[1]}"] = b"y" * 1024
    entries: dict[str, bytes] = {
        f"{prefix}manifest.json": json.dumps(manifest, ensure_ascii=False).encode("utf-8"),
        **asset_entries,
        **(extra_entries or {}),
    }
    buf = io.BytesIO()
    if fmt == "zip":
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for path, content in entries.items():
                zf.writestr(path, content)
    else:
        with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
            for path, content in entries.items():
                info = tarfile.TarInfo(name=path)
                info.size, info.mode = len(content), 0o644
                tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _setup_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    CharacterManager.reset_instance()
    return tmp_path, create_app()


def _assert_temp_empty() -> None:
    temp_dir = get_settings().data_dir / "character_import"
    assert not temp_dir.exists() or list(temp_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_import_zip_root_nested_and_ustar_tar(tmp_path, monkeypatch):
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        r1 = await client.post(
            "/api/characters/import",
            params={"filename": "爱丽丝.zip"},
            content=_make_package_bytes("zip", "alice", "爱丽丝"),
        )
        r2 = await client.post(
            "/api/characters/import",
            params={"filename": "outer.zip"},
            content=_make_package_bytes("zip", "natsume", "四季夏目", prefix="natsume_pkg/"),
        )
        r3 = await client.post(
            "/api/characters/import",
            params={"filename": "yoshino"},
            content=_make_package_bytes("tar", "yoshino", "朝武芳乃", prefix="yoshino/"),
        )
        # Loose files dropped without their folder arrive with no name; the manifest id names the folder.
        r4 = await client.post("/api/characters/import", content=_make_package_bytes("tar", "loose", "散装角色"))
    for res, folder in ((r1, "爱丽丝"), (r2, "natsume_pkg"), (r3, "yoshino"), (r4, "loose")):
        assert res.status_code == 200, res.text
        item = res.json()["imported"][0]
        assert isinstance(item["profile_id"], int) and item["profile_id"] >= 1
        assert (root / "characters" / folder / "manifest.json").is_file()
    _assert_temp_empty()


@pytest.mark.asyncio
async def test_import_rejects_traversal_absolute_and_symlinks(tmp_path, monkeypatch):
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()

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

    payloads = [
        _make_package_bytes("zip", "evil", "坏包", extra_entries={"../escaped.txt": b"boom"}),
        _make_package_bytes("zip", "evil", "坏包", extra_entries={"/etc/passwd": b"boom"}),
        sym_zip.getvalue(),
        sym_tar.getvalue(),
    ]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        for payload in payloads:
            res = await client.post("/api/characters/import", params={"filename": "evil.zip"}, content=payload)
            assert res.status_code == 400, res.text
    assert not (root / "characters").exists() or list((root / "characters").iterdir()) == []
    assert not (root / "escaped.txt").exists()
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


@pytest.mark.asyncio
async def test_invalid_package_rolls_back_leaving_existing_intact(tmp_path, monkeypatch):
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        ok_res = await client.post(
            "/api/characters/import",
            params={"filename": "alice.zip"},
            content=_make_package_bytes("zip", "alice", "爱丽丝", prefix="alice/"),
        )
        assert ok_res.status_code == 200
        bad_res = await client.post(
            "/api/characters/import",
            params={"filename": "broken.zip"},
            content=_make_package_bytes("zip", "broken", "坏包", prefix="broken/", valid=False),
        )
        assert bad_res.status_code == 422
        profiles = (await client.get("/api/voice/profiles")).json()["profiles"]
    assert not (root / "characters" / "broken").exists()
    assert (root / "characters" / "alice" / "manifest.json").is_file()
    assert [p["name"] for p in profiles] == ["爱丽丝"]
    _assert_temp_empty()


@pytest.mark.asyncio
async def test_conflict_409_overwrite_backup_and_failed_overwrite_restore(tmp_path, monkeypatch):
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    v1 = _make_package_bytes("zip", "natsume", "夏目", prefix="natsume/", system_prompt="第一版人设")
    v2 = _make_package_bytes("zip", "natsume", "夏目", prefix="natsume/", system_prompt="第二版人设")
    bad_v3 = _make_package_bytes("zip", "natsume", "夏目", prefix="natsume/", valid=False)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        assert (
            await client.post("/api/characters/import", params={"filename": "n.zip"}, content=v1)
        ).status_code == 200
        r409 = await client.post("/api/characters/import", params={"filename": "n.zip"}, content=v2)
        assert r409.status_code == 409
        assert r409.json()["code"] == "package_exists" and r409.json()["names"] == ["natsume"]

        r_ok = await client.post("/api/characters/import", params={"filename": "n.zip", "overwrite": "1"}, content=v2)
        assert r_ok.status_code == 200
        assert (
            json.loads((root / "characters" / "natsume" / "manifest.json").read_text("utf-8"))["system_prompt"]
            == "第二版人设"
        )
        backups = list((get_settings().data_dir / "replaced_characters").glob("natsume-*"))
        assert len(backups) == 1
        assert json.loads((backups[0] / "manifest.json").read_text("utf-8"))["system_prompt"] == "第一版人设"

        r_bad = await client.post(
            "/api/characters/import", params={"filename": "n.zip", "overwrite": "1"}, content=bad_v3
        )
        assert r_bad.status_code == 422
        assert (
            json.loads((root / "characters" / "natsume" / "manifest.json").read_text("utf-8"))["system_prompt"]
            == "第二版人设"
        )

        # Only the latest backup is kept, so repeated overwrites do not pile up copies of the package.
        v3 = _make_package_bytes("zip", "natsume", "夏目", prefix="natsume/", system_prompt="第三版人设")
        r_v3 = await client.post("/api/characters/import", params={"filename": "n.zip", "overwrite": "1"}, content=v3)
        assert r_v3.status_code == 200
        backups = list((get_settings().data_dir / "replaced_characters").glob("natsume-*"))
        assert len(backups) == 1
        assert json.loads((backups[0] / "manifest.json").read_text("utf-8"))["system_prompt"] == "第二版人设"
    _assert_temp_empty()


@pytest.mark.asyncio
async def test_mixed_folder_and_display_name_conflicts_are_both_named(tmp_path, monkeypatch):
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    bob = _make_package_bytes("zip", "bob", "鲍勃", prefix="bob/", system_prompt="旧鲍勃")
    alice = _make_package_bytes("zip", "alice-old", "爱丽丝", prefix="alice-old/", system_prompt="旧爱丽丝")
    mixed = io.BytesIO()
    with zipfile.ZipFile(mixed, "w") as out:
        for folder, name, prompt in (("bob", "鲍勃", "新鲍勃"), ("alice-new", "爱丽丝", "新爱丽丝")):
            with zipfile.ZipFile(io.BytesIO(_make_package_bytes("zip", folder, name, prefix=f"{folder}/", system_prompt=prompt))) as src:
                for entry in src.namelist():
                    out.writestr(entry, src.read(entry))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        assert (await client.post("/api/characters/import", params={"filename": "bob.zip"}, content=bob)).status_code == 200
        assert (await client.post("/api/characters/import", params={"filename": "alice.zip"}, content=alice)).status_code == 200
        asked = await client.post("/api/characters/import", params={"filename": "both.zip"}, content=mixed.getvalue())
        assert asked.status_code == 409 and set(asked.json()["names"]) == {"bob", "alice-old"}
        assert (await client.post("/api/characters/import", params={"filename": "both.zip", "overwrite": "1"}, content=mixed.getvalue())).status_code == 200
    assert not (root / "characters" / "alice-old").exists() and (root / "characters" / "alice-new" / "manifest.json").is_file()
    assert json.loads((root / "characters" / "bob" / "manifest.json").read_text("utf-8"))["system_prompt"] == "新鲍勃"


@pytest.mark.asyncio
async def test_overwrite_locked_package_folder_returns_409_and_keeps_original(tmp_path, monkeypatch):
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    v1 = _make_package_bytes("zip", "natsume", "夏目", prefix="natsume/", system_prompt="第一版人设")
    v2 = _make_package_bytes("zip", "natsume", "夏目", prefix="natsume/", system_prompt="第二版人设")
    pkg_dir = (root / "characters" / "natsume").resolve()
    real_rename = os.rename

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        assert (await client.post("/api/characters/import", params={"filename": "n.zip"}, content=v1)).status_code == 200
        before_files = sorted(p.relative_to(pkg_dir).as_posix() for p in pkg_dir.rglob("*"))

        def locked_rename(src, dst, *args, **kwargs):
            if Path(src).resolve() == pkg_dir:
                raise PermissionError(13, "Access is denied")
            return real_rename(src, dst, *args, **kwargs)

        monkeypatch.setattr(os, "rename", locked_rename)
        res = await client.post("/api/characters/import", params={"filename": "n.zip", "overwrite": "1"}, content=v2)

    body = res.json()
    assert res.status_code == 409, res.text
    assert "被其他程序占用" in body["detail"]
    assert "WinError" not in body["detail"] and "Errno" not in body["detail"] and "code" not in body
    assert json.loads((pkg_dir / "manifest.json").read_text("utf-8"))["system_prompt"] == "第一版人设"
    assert sorted(p.relative_to(pkg_dir).as_posix() for p in pkg_dir.rglob("*")) == before_files
    _assert_temp_empty()


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
async def test_update_under_another_file_name_asks_to_overwrite_the_installed_character(tmp_path, monkeypatch):
    """A browser saves a second download as 「爱丽丝 (1).zip」; that is still an update of 爱丽丝."""
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    v1 = _make_package_bytes("zip", "alice", "爱丽丝", system_prompt="第一版人设")
    v2 = _make_package_bytes("zip", "alice", "爱丽丝", system_prompt="第二版人设")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        first = await client.post("/api/characters/import", params={"filename": "爱丽丝.zip"}, content=v1)
        assert first.status_code == 200, first.text
        asked = await client.post("/api/characters/import", params={"filename": "爱丽丝 (1).zip"}, content=v2)
        assert asked.status_code == 409, asked.text
        assert asked.json()["code"] == "package_exists" and asked.json()["names"] == ["爱丽丝"]
        replaced = await client.post(
            "/api/characters/import", params={"filename": "爱丽丝 (1).zip", "overwrite": "1"}, content=v2
        )
        assert replaced.status_code == 200, replaced.text
        assert replaced.json()["imported"][0]["profile_id"] == first.json()["imported"][0]["profile_id"]
    assert sorted(p.name for p in (root / "characters").iterdir()) == ["爱丽丝"]
    manifest = json.loads((root / "characters" / "爱丽丝" / "manifest.json").read_text("utf-8"))
    assert manifest["system_prompt"] == "第二版人设"
    _assert_temp_empty()


@pytest.mark.asyncio
async def test_update_under_another_file_name_replaces_invalid_package(tmp_path, monkeypatch):
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    broken_dir = root / "characters" / "爱丽丝"
    broken_dir.mkdir(parents=True)
    (broken_dir / "manifest.json").write_text(json.dumps({"id": "alice", "name": "爱丽丝"}), encoding="utf-8")
    CharacterManager.get_instance().discover_characters()
    fixed = _make_package_bytes("zip", "alice", "爱丽丝", system_prompt="修复版人设")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        asked = await client.post("/api/characters/import", params={"filename": "爱丽丝 (1).zip"}, content=fixed)
        assert asked.status_code == 409 and asked.json()["names"] == ["爱丽丝"]
        replaced = await client.post(
            "/api/characters/import", params={"filename": "爱丽丝 (1).zip", "overwrite": "1"}, content=fixed
        )
        assert replaced.status_code == 200, replaced.text
    assert sorted(p.name for p in (root / "characters").iterdir()) == ["爱丽丝"]
    assert json.loads((broken_dir / "manifest.json").read_text("utf-8"))["system_prompt"] == "修复版人设"


@pytest.mark.asyncio
async def test_update_follows_disk_when_folder_changed_without_rescan(tmp_path, monkeypatch):
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    v1 = _make_package_bytes("zip", "alice", "爱丽丝")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        assert (await client.post("/api/characters/import", params={"filename": "爱丽丝.zip"}, content=v1)).status_code == 200
        manifest_path = root / "characters" / "爱丽丝" / "manifest.json"
        data = json.loads(manifest_path.read_text("utf-8"))
        manifest_path.write_text(json.dumps({**data, "id": "bob", "name": "鲍勃"}), encoding="utf-8")
        res = await client.post("/api/characters/import", params={"filename": "alice_v2.zip"}, content=v1)
        assert res.status_code == 200, res.text
    assert sorted(p.name for p in (root / "characters").iterdir()) == ["alice_v2", "爱丽丝"]
    assert json.loads(manifest_path.read_text("utf-8"))["id"] == "bob"


@pytest.mark.asyncio
async def test_package_update_refreshes_the_reference_transcript(tmp_path, monkeypatch):
    """An update that keeps refs/gentle.wav but changes its text must not leave the old transcript."""
    from galgame2voice.database import crud
    from galgame2voice.database.session import get_db

    _, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    old = _make_package_bytes("zip", "alice", "爱丽丝", prefix="alice/", ref_text="古い文章です。")
    new = _make_package_bytes("zip", "alice", "爱丽丝", prefix="alice/", ref_text="新しい文章です。")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        assert (await client.post("/api/characters/import", params={"filename": "a.zip"}, content=old)).status_code == 200
        updated = await client.post("/api/characters/import", params={"filename": "a.zip", "overwrite": "1"}, content=new)
        assert updated.status_code == 200, updated.text
    async with get_db() as conn:
        (profile,) = [p for p in await crud.list_voice_profiles(conn) if p.name == "爱丽丝"]
    assert profile.ref_audio_path.endswith("refs/gentle.wav")
    assert profile.prompt_text == "新しい文章です。"


@pytest.mark.asyncio
async def test_missing_manifest_names_zip_and_folder(tmp_path, monkeypatch):
    _root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("readme.txt", b"no manifest")
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        info = tarfile.TarInfo("角色文件夹/readme.txt")
        info.size = 2
        tf.addfile(info, io.BytesIO(b"no"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        zipped = await client.post("/api/characters/import", params={"filename": "bad.zip"}, content=zip_buf.getvalue())
        folder = await client.post("/api/characters/import", params={"filename": "角色文件夹"}, content=tar_buf.getvalue())
    assert zipped.status_code == 422 and zipped.json()["detail"] == "这个压缩包里没有 manifest.json"
    folder_detail = folder.json()["detail"]
    assert folder.status_code == 422 and "文件夹" in folder_detail and "压缩包" not in folder_detail


@pytest.mark.asyncio
async def test_import_without_voice_weights_succeeds_and_marks_them_missing(tmp_path, monkeypatch):
    """A package whose manifest names weights, but does not contain the files, still imports.

    The import response must say those weights are not usable. A package that
    actually contains both files, and one that contains only the GPT file, use
    the same flag.
    """
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    weightless = _make_package_bytes(
        "zip", "walk_noweight", "缺权重小灯", prefix="walk_noweight/", include_weights=False,
    )
    ready = _make_package_bytes("zip", "walk_alice", "星野爱丽丝", prefix="walk_alice/")
    gpt_only = _make_package_bytes(
        "zip", "walk_gpt_only", "只有一半", prefix="walk_gpt_only/", include_weights=False,
        extra_entries={"walk_gpt_only/gpt.ckpt": b"x" * 1024},
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        missing_res = await client.post(
            "/api/characters/import", params={"filename": "walk_noweight.zip"}, content=weightless,
        )
        ready_res = await client.post(
            "/api/characters/import", params={"filename": "walk_alice.zip"}, content=ready,
        )
        half_res = await client.post(
            "/api/characters/import", params={"filename": "walk_gpt_only.zip"}, content=gpt_only,
        )
        profiles = (await client.get("/api/voice/profiles")).json()["profiles"]
    assert missing_res.status_code == 200, missing_res.text
    assert ready_res.status_code == 200, ready_res.text
    assert half_res.status_code == 200, half_res.text
    missing_item = missing_res.json()["imported"][0]
    assert missing_item["name"] == "缺权重小灯"
    assert missing_item["missing_voice_weights"] is True
    pkg_dir = root / "characters" / "walk_noweight"
    assert (pkg_dir / "manifest.json").is_file()
    assert (pkg_dir / "refs" / "gentle.wav").is_file()
    assert not (pkg_dir / "gpt.ckpt").exists()
    assert not (pkg_dir / "sovits.pth").exists()
    assert ready_res.json()["imported"][0]["missing_voice_weights"] is False
    assert half_res.json()["imported"][0]["missing_voice_weights"] is True
    assert [p["name"] for p in profiles] == ["缺权重小灯", "星野爱丽丝", "只有一半"]
    _assert_temp_empty()


@pytest.mark.asyncio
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
    own_ref = root / "audio" / "mine.wav"
    own_ref.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(own_ref), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\x03\x00" * 8000 * 4)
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
async def test_import_exceeding_size_limit_returns_413(tmp_path, monkeypatch):
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    monkeypatch.setattr(cpi, "MAX_IMPORT_BYTES", 512)
    payload = _make_package_bytes("zip", "alice", "爱丽丝")
    assert len(payload) > 512
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        res = await client.post("/api/characters/import", params={"filename": "alice.zip"}, content=payload)
    assert res.status_code == 413
    _assert_temp_empty()


@pytest.mark.asyncio
async def test_import_corrupt_deflate_zip_returns_400_chinese(tmp_path, monkeypatch):
    """A .zip with a valid central directory but corrupted DEFLATE stream must return 400 in Chinese."""
    _root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", b"{\"id\": \"alice\", \"name\": \"Alice\"}" * 20)
    corrupted = bytearray(buf.getvalue())
    # Corrupt compressed payload right after the 30-byte local header + filename
    corrupted[43:53] = b"\xff" * 10

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        res = await client.post("/api/characters/import", params={"filename": "corrupt.zip"}, content=bytes(corrupted))

    assert res.status_code == 400, res.text
    detail = res.json()["detail"]
    assert "压缩包已损坏" in detail
    assert "decompressing" not in detail.lower()
    _assert_temp_empty()


@pytest.mark.asyncio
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
async def test_import_reports_bad_manifest_and_background_pack_in_chinese(
    tmp_path, monkeypatch, filename, entry, manifest_text, expected
):
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(entry, manifest_text.encode("utf-8"))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        res = await client.post("/api/characters/import", params={"filename": filename}, content=buf.getvalue())
    assert res.status_code == 422, res.text
    detail = res.json()["detail"]
    for phrase in expected:
        assert phrase in detail
    for leak in ("validation error", "Field required", "Expecting", "JSONDecodeError", "http://", "https://"):
        assert leak.lower() not in detail.lower()
    assert not (root / "characters").exists() or list((root / "characters").iterdir()) == []
    _assert_temp_empty()


@pytest.mark.asyncio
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


@pytest.mark.asyncio
@pytest.mark.parametrize(("exc", "code", "msg"), [
    pytest.param(OSError(errno.ENOSPC, "No space left on device"), 507, "磁盘空间不足", id="disk_full"),
    pytest.param(PermissionError(errno.EACCES, "Permission denied"), 403, "数据目录没有写入权限，角色包未能导入。请把程序文件夹移到有写入权限的位置后重试。", id="permission_denied"),
    pytest.param(OSError(errno.ENAMETOOLONG, "File name too long", "extracted/manifest.json"), 409, "路径太长", id="long_path"),
])
async def test_import_extract_disk_permission_and_long_path_errors(tmp_path, monkeypatch, exc, code, msg):
    _root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    real_open = Path.open
    def fake_open(self, *a, **kw):
        if "extracted" in self.parts:
            raise exc
        return real_open(self, *a, **kw)
    monkeypatch.setattr(Path, "open", fake_open)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        res = await client.post("/api/characters/import", params={"filename": "a.zip"}, content=_make_package_bytes("zip", "a", "甲"))
    detail = res.json()["detail"]
    assert res.status_code == code and msg in detail and "压缩包已损坏" not in detail
    _assert_temp_empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["zip", "tar"])
async def test_import_skips_files_macos_and_windows_add(tmp_path, monkeypatch, fmt):
    """Finder's __MACOSX folder, .DS_Store and "Icon\\r" are not package files.

    "Icon\\r" (added when a folder has a custom icon) used to fail the whole
    import as an illegal path, and the rest were copied into the package.
    """
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    junk = {
        "__MACOSX/._manifest.json": b"\x00\x05\x16\x07",
        "__MACOSX/refs/._gentle.wav": b"\x00\x05\x16\x07",
        ".DS_Store": b"Bud1",
        "refs/.DS_Store": b"Bud1",
        "Icon\r": b"",
        "Thumbs.db": b"\xd0\xcf",
    }
    content = _make_package_bytes(fmt, "mika", "美嘉", extra_entries=junk)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        res = await client.post("/api/characters/import", params={"filename": f"mika.{fmt}"}, content=content)
    assert res.status_code == 200, res.text
    installed = root / "characters" / "mika"
    names = sorted(p.relative_to(installed).as_posix() for p in installed.rglob("*"))
    assert names == ["gpt.ckpt", "manifest.json", "refs", "refs/gentle.wav", "sovits.pth"]
    _assert_temp_empty()


@pytest.mark.asyncio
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
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        for idx, payload in enumerate(bad_cases):
            assert (await client.post("/api/characters/import", params={"filename": f"b{idx}.zip"}, content=payload)).status_code == 422
        assert touched == []
        assert (await client.get("/api/voice/profiles")).json()["profiles"] == []
        ok_cn = _pkg("cn_ok", "中文角色", gpt="权重/模型.ckpt", sovits="权重/模型.pth",
                     extra={"权重/模型.ckpt": b"x" * 1024, "权重/模型.pth": b"y" * 1024})
        ok_ptr = _pkg("ptr_ok", "指针角色", extra={"sovits.pth": str(shared_pth).encode()})
        for fname, payload in (("cn.zip", ok_cn), ("ptr.zip", ok_ptr)):
            res = await client.post("/api/characters/import", params={"filename": fname}, content=payload)
            assert res.status_code == 200 and res.json()["imported"][0]["missing_voice_weights"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["zip", "tar"])
async def test_import_rejects_archive_exceeding_member_limit(tmp_path, monkeypatch, fmt):
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    monkeypatch.setattr(cpi, "MAX_IMPORT_MEMBERS", 5)
    names = [f"pack/empty_{i}.txt" for i in range(5)] + ["__MACOSX/._empty_0.txt"]
    buf = io.BytesIO()
    if fmt == "zip":
        with zipfile.ZipFile(buf, "w") as zf:
            for name in names:
                zf.writestr(name, b"")
    else:
        with tarfile.open(fileobj=buf, mode="w") as tf:
            for name in names:
                info = tarfile.TarInfo(name=name)
                info.size = 0
                tf.addfile(info, io.BytesIO(b""))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        res = await client.post("/api/characters/import", params={"filename": f"many.{fmt}"}, content=buf.getvalue())
    assert res.status_code == 413, res.text
    assert res.json()["detail"] == "角色包里的文件太多（超过 50000 个），已停止导入。请确认选对了文件。"
    assert not (root / "characters").exists() or list((root / "characters").iterdir()) == []
    _assert_temp_empty()


@pytest.mark.asyncio
async def test_import_rejects_oversized_manifest_without_reading_it(tmp_path, monkeypatch):
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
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
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        res = await client.post("/api/characters/import", params={"filename": "huge.zip"}, content=payload)
    assert res.status_code == 422, res.text
    assert "manifest.json 太大" in res.json()["detail"]
    assert read_manifests == []
    assert not (root / "characters").exists() or list((root / "characters").iterdir()) == []
    _assert_temp_empty()


class SharingViolation(PermissionError):
    """What Windows raises while antivirus or OneDrive still holds a file (WinError 32)."""

    def __init__(self, filename):
        super().__init__(13, "另一个程序正在使用此文件，进程无法访问。", str(filename))
        self.winerror = 32


@pytest.mark.asyncio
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
