"""Archives the importer must refuse, zip names in Windows code pages, and errors that tell the player what to do."""

from __future__ import annotations

import errno
import io
import json
import os
from pathlib import Path
import tarfile
import time
import zipfile

import pytest

from galgame2voice.config import get_settings
from galgame2voice.services import character_package_import as cpi
from tests.test_character_package_import import (
    _archive, _assert_temp_empty, _files, _make_package_bytes, _package_entries, env,  # noqa: F401
)


def _link(fmt: str) -> bytes:
    buf = io.BytesIO()
    if fmt == "zip":
        with zipfile.ZipFile(buf, "w") as zf:
            info = zipfile.ZipInfo("evil/link")
            info.create_system, info.external_attr = 3, 0o120777 << 16
            zf.writestr(info, "../outside")
    else:
        with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
            info = tarfile.TarInfo("evil/link")
            info.type, info.linkname = tarfile.SYMTYPE, "../outside"
            tf.addfile(info)
    return buf.getvalue()


def _with_password() -> bytes:
    blob = bytearray(_archive("zip", {"manifest.json": b"{}"}))
    blob[6] |= 1  # the "encrypted" flag of the local header, then of the directory entry
    blob[blob.index(b"PK\x01\x02") + 8] |= 1
    return bytes(blob)


def _evil(name: str, fmt: str = "zip") -> bytes:
    return _make_package_bytes(fmt, "evil", "坏包", extra_entries={name: b"boom"})


GOOD = _make_package_bytes("zip", "alice", "爱丽丝")
BACKGROUND = json.dumps({"work": "cafe", "backgrounds": [{"id": "room", "name": "房间"}]}).encode()
OVERSIZED = b'{"id": "huge", "name": "' + b"a" * (1024 * 1024) + b'"}'


@pytest.mark.parametrize(("payload", "status", "expected"), [
    # What must never reach the disk outside the package folder, or at all.
    (_evil("../escaped.txt"), 400, "不安全路径「..」"),
    (_evil("refs/../../../escaped.txt", "tar"), 400, "不安全路径「..」"),
    (_evil("/etc/passwd"), 400, "绝对路径"),
    (_evil("C:/escaped.txt", "tar"), 400, "绝对路径"),
    (_evil("refs/CON.txt"), 400, "不安全路径「CON.txt」"),
    (_evil("refs/x?.wav"), 400, "「x?.wav」，已拒绝导入。文件名含有 Windows 不允许的字符"),
    (_evil("refs/dot./a.txt"), 400, "不安全路径「dot.」"),
    (_link("zip"), 400, "符号链接"),
    (_link("tar"), 400, "符号链接"),
    # What people really end up with: a cut-off download, a login page, an empty file, an archive in an archive.
    (GOOD[: len(GOOD) // 2], 400, "重新下载"),
    (_make_package_bytes("tar", "a", "甲")[:5000], 400, "读取文件夹归档失败"),
    (GOOD[:60] + b"\xff" * 20 + GOOD[80:], 400, "压缩包已损坏"),
    (_with_password(), 400, "压缩包设有密码"),
    (b"", 400, "这个文件是空的"),
    (b"\n<!DOCTYPE html><html>login</html>", 400, "其实是一个网页"),
    (b"7z\xbc\xaf\x27\x1c\0\4", 400, "暂不支持 .7z"),
    (b"Rar!\x1a\x07\0", 400, "暂不支持 .rar"),
    (b"MZ program", 400, "不支持的文件格式"),
    (_archive("zip", {"in/爱丽丝.zip": GOOD}), 422, "再导入里面的「爱丽丝.zip」"),
    (_archive("zip", {"readme.txt": b"hi"}), 422, "这个压缩包里没有角色包"),
    (_archive("zip", {"cafe/manifest.json": BACKGROUND}), 422, "这是背景包，不是角色包"),
    (_archive("zip", {"a/x/manifest.json": b"{}", "b/x/manifest.json": b"{}"}), 422, "多个同名角色包文件夹「x」"),
    # Manifests an author got wrong.
    (_archive("zip", {"x/manifest.json": b'{"emotions": ["bad"]}'}), 422, "缺少 id、name"),
    (_archive("zip", {"x/manifest.json": b'{\n  "id": "x",\n  oops\n}'}), 422, "不是有效的 JSON（第 3 行附近）"),
    (_archive("zip", {"x/manifest.json": b'{"name": "\x81\xff"}'}), 422, "UTF-8"),
    (_archive("zip", {"x/manifest.json": OVERSIZED}), 422, "manifest.json 太大"),
    (_make_package_bytes("zip", "a", "甲", manifest={"aliases": "甲甲"}), 422, "aliases"),
])
async def test_unusable_archives_are_refused_with_a_reason(env, payload, status, expected):  # noqa: F811
    res = await env.post(payload, "包.zip")
    assert res.status_code == status and expected in res.json()["detail"], res.text
    assert not any(leak in res.text for leak in ("Error", "Errno", "decompressing", "Expecting", "Field required"))
    assert not env.chars.exists() or list(env.chars.iterdir()) == []
    assert not list(env.root.rglob("escaped.txt")) and not (env.root.parent / "escaped.txt").exists()
    _assert_temp_empty()


@pytest.mark.parametrize("fmt", ["zip", "tar"])
async def test_archive_bombs_stop_at_the_size_and_file_count_limits(env, monkeypatch, fmt):  # noqa: F811
    with monkeypatch.context() as patch:
        patch.setattr(cpi, "MAX_IMPORT_MEMBERS", 4)
        many = _archive(fmt, {f"p/{i}.txt": b"" for i in range(5)})
        res = await env.post(many, "a.zip")
        assert res.status_code == 413 and "文件太多" in res.json()["detail"]
    bomb = _archive(fmt, {"p/manifest.json": b"{}", "p/big.bin": b"\0" * 400_000})
    for limit in (100_000, 100):  # one unpacks too large, the other is too large to upload
        monkeypatch.setattr(cpi, "MAX_IMPORT_BYTES", limit)
        res = await env.post(bomb, "a.zip")
        assert res.status_code == 413 and "角色包文件过大" in res.json()["detail"]
    assert not env.chars.exists()
    _assert_temp_empty()


@pytest.mark.parametrize(("exc", "code", "msg"), [
    (OSError(errno.ENOSPC, "No space left on device"), 507, "磁盘空间不足"),
    (PermissionError(errno.EACCES, "Permission denied"), 403, "没有写入权限"),
    (OSError(errno.ENAMETOOLONG, "File name too long", "extracted/manifest.json"), 409, "路径太长"),
])
async def test_disk_problems_while_unpacking_say_what_to_do(env, monkeypatch, exc, code, msg):  # noqa: F811
    real_open = Path.open

    def fake_open(self, *args, **kwargs):
        if "extracted" in self.parts:
            raise exc
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fake_open)
    res = await env.post(GOOD, "a.zip")
    assert res.status_code == code and msg in res.json()["detail"] and "已损坏" not in res.json()["detail"]
    _assert_temp_empty()


@pytest.mark.parametrize("held_attempts", [1, 10**6])
async def test_import_succeeds_while_antivirus_holds_the_upload(env, monkeypatch, held_attempts):  # noqa: F811
    monkeypatch.setattr(cpi, "TEMP_FILE_DELETE_WAIT_SECONDS", 0.2)
    hold_files(monkeypatch, "up-", held_attempts)
    assert (await env.install(GOOD, "alice.zip"))["name"] == "爱丽丝"


def hold_files(monkeypatch: pytest.MonkeyPatch, prefix: str, attempts: int = 10**6) -> None:
    """Deleting matching files fails as on Windows while antivirus or OneDrive still reads them (WinError 32)."""
    real_unlink, left = Path.unlink, [attempts]

    def unlink(self, missing_ok=False):
        if self.name.startswith(prefix) and self.exists() and left[0] > 0:
            left[0] -= 1
            raise PermissionError(13, "另一个程序正在使用此文件，进程无法访问。", str(self))
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)


async def test_weight_paths_outside_the_package_are_refused_without_touching_them(env, monkeypatch):  # noqa: F811
    """A network path is enough to leak the Windows login, so such a path must not even be looked at."""
    outside = env.root.parent / "external_secret.pth"
    outside.write_bytes(b"evil")
    touched: list[str] = []
    for method in ("is_file", "exists", "resolve"):
        original = getattr(Path, method)

        def spy(self, *args, _method=method, _original=original, **kwargs):
            if any(part in str(self).lower() for part in ("attacker", "win.ini", "external_secret")):
                touched.append(f"{_method}:{self}")
                return self if _method == "resolve" else False
            return _original(self, *args, **kwargs)

        monkeypatch.setattr(Path, method, spy)
    installed = await env.install(GOOD, "a.zip")
    unc = r"\\attacker\share\x.ckpt"
    for path in (f" {unc}", f'"{unc}"', r"C:\Windows\win.ini", "../external_secret.pth"):
        update = _make_package_bytes("zip", "alice", "爱丽丝", include_weights=False, weights=(path, "sovits.pth"))
        assert (await env.post(update, "a.zip", overwrite=True)).status_code == 422, path
    # A small text file standing in for the model can name a path too.
    for target in (unc, str(outside), "../external_secret.pth"):
        pointer = _make_package_bytes("zip", "alice", "爱丽丝", extra_entries={"sovits.pth": target.encode()})
        assert (await env.post(pointer, "a.zip", overwrite=True)).status_code == 422, target
    assert touched == [] and list(await env.voices()) == [installed["profile_id"]]


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig"])
@pytest.mark.parametrize("absolute", [True, False])
async def test_a_model_pointer_file_inside_the_program_folder_is_followed(env, encoding, absolute):  # noqa: F811
    model = env.root / "models" / "共享模型.pth"
    model.parent.mkdir()
    model.write_bytes(b"y" * 4096)
    text = str(model) if absolute else "models/共享模型.pth"
    pack = _make_package_bytes("zip", "p", "指针角色", extra_entries={"sovits.pth": f"{text}\n".encode(encoding)})
    item = await env.install(pack, "p.zip")
    assert item["missing_voice_weights"] is False
    path = Path((await env.voices())[item["profile_id"]]["sovits_weights_path"])
    assert (env.root / path).resolve() == model.resolve()


async def test_files_an_interrupted_import_left_behind_are_removed(env):  # noqa: F811
    """Packages can be gigabytes and nothing else deletes them. A download that can still be resumed stays."""
    temp_root = get_settings().data_dir / "character_import"
    stale, kept = ("imp-abc", "up-def.bin", "dl-other.zip.import"), ("dl-alice.zip.part", "notes.txt")
    old = time.time() - 2 * 86400

    def leave(names: tuple[str, ...]) -> None:
        (temp_root / "imp-abc" / "extracted").mkdir(parents=True, exist_ok=True)
        for name in names:
            if name != "imp-abc":
                (temp_root / name).write_bytes(b"PK")
            os.utime(temp_root / name, (old, old))

    leave(stale + kept)
    (temp_root / "up-running.bin").write_bytes(b"PK")  # another import still streaming
    await env.install(GOOD, "a.zip")
    assert {p.name for p in temp_root.iterdir()} == {*kept, "up-running.bin"}
    leave(stale)
    cpi.sweep_import_leftovers(temp_root.parent, older_than=None)  # as at startup, when no import can be running
    assert {p.name for p in temp_root.iterdir()} == set(kept)


# Zips made by Windows Explorer store names in the local code page without the UTF-8 flag. On Windows zipfile also
# turns every 0x5C byte of such a name (the second byte of 黒 in GBK and ソ in cp932) into "/".
def _legacy_zip(entries: dict[str, bytes], encoding: str) -> bytes:
    stored = {f"{i:02d}".ljust(len(name.encode(encoding)), "q"): name for i, name in enumerate(entries)}
    blob = _archive("zip", {placeholder: entries[name] for placeholder, name in stored.items()})
    for placeholder, name in stored.items():
        blob = blob.replace(placeholder.encode(), name.encode(encoding))
    return blob


def _extract(tmp_path: Path, blob: bytes) -> None:
    (tmp_path / "a.zip").write_bytes(blob)
    cpi.extract_archive_safely(tmp_path / "a.zip", "zip", tmp_path / "out")


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize(("encoding", "names"), [
    ("cp932", ["refs/通常ボイス.wav", "refs/ソフト.wav"]),
    ("gbk", ["refs/温柔语气.wav", "refs/黒猫.wav"]),
    ("gbk", ["refs/微笑.wav"]),  # these GBK bytes happen to be valid UTF-8 too
    ("gbk", ["refs/温柔语气.wav", "refs/笑.wav"]),
    ("cp950", ["參考音頻/平靜.wav", "refs/許願.wav"]),
    ("utf-8", ["refs/通常ボイス.wav"]),
])
def test_zip_names_in_a_windows_code_page_keep_their_text(tmp_path, monkeypatch, encoding, names, windows):
    emotions = {str(i): {"audio": name, "text": "声。", "lang": "ja"} for i, name in enumerate(names)}
    entries = {"yuzu/manifest.json": json.dumps({"emotions": emotions}, ensure_ascii=False).encode()}
    blob = _legacy_zip({**entries, **{f"yuzu/{name}": b"RIFF" for name in names}}, encoding)
    if windows:
        monkeypatch.setattr(zipfile.os, "sep", "\\")  # what zipfile sees on Windows
    _extract(tmp_path, blob)
    monkeypatch.undo()
    assert all((tmp_path / "out" / "yuzu" / name).read_bytes() == b"RIFF" for name in names)


@pytest.mark.parametrize(("folder", "encoding"), [
    ("四季ナツメ", "cp932"), ("夏目", "cp932"), ("四季夏目", "gbk"), ("溫柔角色", "utf-8"),
])
async def test_folder_name_survives_when_only_it_is_not_ascii(env, folder, encoding):  # noqa: F811
    blob = _legacy_zip(_package_entries("alice", folder, prefix=f"{folder}/"), encoding)
    assert (await env.install(blob, "a.zip"))["folder"] == folder


@pytest.mark.parametrize("layout", ["costumes", "sprites"])
def test_portrait_file_names_decide_the_code_page_when_the_audio_is_ascii(tmp_path, layout):
    sprites = {"smile": {"file": "笑顔.png"}}
    portrait = {"costumes": {"制服": {"sprites": sprites}}} if layout == "costumes" else {"sprites": {"制服": sprites}}
    entries = {
        "ナツメ/manifest.json": b"{}",
        "ナツメ/portrait/expressions.json": json.dumps(portrait, ensure_ascii=False).encode(),
        "ナツメ/portrait/制服/笑顔.png": b"\x89PNG",
    }
    _extract(tmp_path, _legacy_zip(entries, "cp932"))
    assert _files(tmp_path / "out") == entries


@pytest.mark.parametrize("encoding", ["utf-8-sig", "gbk", "utf-16"])
async def test_text_files_saved_by_notepad_on_chinese_windows_import(env, encoding):  # noqa: F811
    entries = _package_entries("alice", "爱丽丝", audio="refs/通常ボイス.wav", manifest={"system_prompt": ""})
    entries["manifest.json"] = entries["manifest.json"].decode().encode(encoding)
    entries["system_prompt.txt"] = "你是爱丽丝。".encode("gbk")
    item = await env.install(_legacy_zip(entries, "cp932"), "alice.zip")
    voice = (await env.voices())[item["profile_id"]]
    assert (voice["name"], voice["prompt_text"], voice["system_prompt"]) == ("爱丽丝", "優しい声。", "你是爱丽丝。")
    assert voice["ref_audio_path"].endswith("refs/通常ボイス.wav")
