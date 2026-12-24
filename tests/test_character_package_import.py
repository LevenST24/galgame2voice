"""Importing character packages: new ones, updates that keep the player's files, name clashes, and failed imports."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tarfile
from types import SimpleNamespace
import zipfile

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.services import character_package_import as cpi
from galgame2voice.services.character_behavior import resolve_character_behavior
from galgame2voice.services.character_manager import CharacterManager
from tests.helpers.audio import make_test_wav_bytes, write_test_wav

BASE_URL = "http://127.0.0.1:8080"
GPT, SOVITS = b"\x80\x02G" * 400, b"\x80\x02S" * 400  # binary, as real models are


def _wav_bytes(seconds: float = 4.0, amplitude: int = 1) -> bytes:
    return make_test_wav_bytes(duration_sec=seconds, sample_rate=8000, amplitude=amplitude)


def _archive(fmt: str, entries: dict[str, bytes], *, tar_format: int = tarfile.PAX_FORMAT) -> bytes:
    buf = io.BytesIO()
    if fmt == "zip":
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for path, content in entries.items():
                zf.writestr(path, content)
    else:
        with tarfile.open(fileobj=buf, mode="w", format=tar_format) as tf:
            for path, content in entries.items():
                info = tarfile.TarInfo(name=path)
                info.size = len(content)
                tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _package_entries(
    pkg_id: str, name: str, *, prefix: str = "", system_prompt: str = "", valid: bool = True,
    audio: str = "refs/gentle.wav", ref_text: str = "優しい声。", lang: str = "ja",
    weights: tuple[str, str] | None = ("gpt.ckpt", "sovits.pth"), include_weights: bool = True,
    manifest: dict | None = None, extra_entries: dict[str, bytes] | None = None,
) -> dict[str, bytes]:
    data: dict[str, object] = {"id": pkg_id, "name": name, "system_prompt": system_prompt or f"你是{name}"}
    files: dict[str, bytes] = {}
    if valid:
        data["emotions"] = {"gentle": {"audio": audio, "text": ref_text, "lang": lang}}
        files[prefix + audio] = _wav_bytes()
    if valid and weights:
        data["gpt_weights"], data["sovits_weights"] = weights
        if include_weights:
            files |= {prefix + weights[0]: GPT, prefix + weights[1]: SOVITS}
    data.update(manifest or {})
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    return {f"{prefix}manifest.json": body, **files, **(extra_entries or {})}


def _make_package_bytes(fmt: str, pkg_id: str, name: str, **kwargs) -> bytes:
    return _archive(fmt, _package_entries(pkg_id, name, **kwargs))


def _setup_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    CharacterManager.reset_instance()
    return tmp_path, create_app()


def _assert_temp_empty() -> None:
    temp_dir = get_settings().data_dir / "character_import"
    assert not temp_dir.exists() or list(temp_dir.iterdir()) == []


def _manifest_of(folder: Path) -> dict:
    return json.loads((folder / "manifest.json").read_text("utf-8"))


def _files(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


@pytest.fixture
async def env(tmp_path, monkeypatch):
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:

        async def post(content: bytes, filename: str | None = None, *, overwrite: bool = False, **params):
            params |= {"filename": filename} if filename else {}
            params |= {"overwrite": "1"} if overwrite else {}
            return await client.post("/api/characters/import", params=params, content=content)

        async def install(content: bytes, filename: str, **params) -> dict:
            res = await post(content, filename, **params)
            assert res.status_code == 200, res.text
            return res.json()["imported"][0]

        async def voices() -> dict[int, dict]:
            listed = (await client.get("/api/voice/profiles")).json()["profiles"]
            return {p["id"]: {**p, "updated_at": None} for p in listed if not p.get("is_builtin")}

        yield SimpleNamespace(
            root=root, chars=root / "characters", client=client, post=post, install=install, voices=voices,
            backups=lambda: sorted((get_settings().data_dir / "replaced_characters").glob("*")),
        )


async def test_zip_and_folder_uploads_install_usable_characters(env):
    cases = (
        ("zip", "alice", "爱丽丝", "", "爱丽丝.zip", "爱丽丝"),
        ("zip", "natsume", "四季夏目", "natsume_pkg/", "outer.zip", "natsume_pkg"),
        ("tar", "yoshino", "朝武芳乃", "yoshino/", "yoshino", "yoshino"),
        # Loose files dropped without their folder arrive with no name; the manifest id names the folder.
        ("tar", "loose", "散装角色", "", None, "loose"),
    )
    for fmt, pkg_id, name, prefix, filename, folder in cases:
        item = await env.install(_make_package_bytes(fmt, pkg_id, name, prefix=prefix), filename)
        assert (item["name"], item["folder"], item["missing_voice_weights"]) == (name, folder, False)
        voice = (await env.voices())[item["profile_id"]]
        assert (env.root / voice["ref_audio_path"]).is_file() and (env.root / voice["gpt_weights_path"]).is_file()
    _assert_temp_empty()


@pytest.mark.parametrize("fmt", ["zip", "tar"])
async def test_packages_zipped_on_a_mac_or_written_on_windows_import(env, fmt):
    """macOS adds junk files and decomposes names (NFD); on Windows backslashes and letter case in the manifest work."""
    junk = {name: b"\x00\x05" for name in ("__MACOSX/._manifest.json", "refs/.DS_Store", "Icon\r", "Thumbs.db")}
    weights = ("Weights\\GPT.ckpt", "weights\\sovits.pth")
    entries = _package_entries("mika", "美嘉", audio="Refs/がっかり.WAV", weights=weights)
    decomposed = {name.lower().replace("が", "か\u3099").replace("\\", "/"): data for name, data in entries.items()}
    item = await env.install(_archive(fmt, {**decomposed, **junk}), f"mika.{fmt}")
    voice = (await env.voices())[item["profile_id"]]
    assert item["missing_voice_weights"] is False and voice["ref_audio_path"] == "characters/mika/refs/がっかり.wav"
    assert sorted(_files(env.chars / "mika")) == [
        "manifest.json", "refs/がっかり.wav", "weights/gpt.ckpt", "weights/sovits.pth",
    ]


async def test_program_folder_zip_installs_the_character_and_skips_the_background_pack(env):
    background = json.dumps({"work": "senren", "backgrounds": [{"id": "room"}]}).encode()
    payload = _make_package_bytes(
        "zip", "yoshino", "芳乃", prefix="characters/芳乃/", extra_entries={"backgrounds/senren/manifest.json": background}
    )
    assert (await env.install(payload, "senren_pack.zip"))["name"] == "芳乃"
    assert [p.name for p in env.chars.iterdir()] == ["芳乃"]


async def test_import_without_voice_weights_succeeds_and_marks_them_missing(env):
    for pkg_id, extra in (("none", {}), ("half", {"gpt.ckpt": GPT})):
        payload = _make_package_bytes("zip", pkg_id, pkg_id, include_weights=False, extra_entries=extra)
        assert (await env.install(payload, f"{pkg_id}.zip"))["missing_voice_weights"] is True
        assert (env.chars / pkg_id / "refs" / "gentle.wav").is_file()


async def test_update_asks_first_then_replaces_the_character_and_keeps_one_backup(env):
    """A browser saves a second download as 「爱丽丝 (1).zip」; that is still an update of 爱丽丝."""
    packs = [
        _make_package_bytes("zip", "alice", "爱丽丝", system_prompt=f"第{n}版人设", ref_text=f"台詞{n}") for n in range(3)
    ]
    first = await env.install(packs[0], "爱丽丝.zip")
    asked = await env.post(packs[1], "爱丽丝 (1).zip")
    assert asked.status_code == 409
    assert {k: asked.json()[k] for k in ("code", "names", "display_names")} == {
        "code": "package_exists", "names": ["爱丽丝"], "display_names": ["爱丽丝"],
    }
    assert _manifest_of(env.chars / "爱丽丝")["system_prompt"] == "第0版人设"
    for n in (1, 2):
        item = await env.install(packs[n], "爱丽丝 (1).zip", overwrite=True)
        assert item["profile_id"] == first["profile_id"] and [p.name for p in env.chars.iterdir()] == ["爱丽丝"]
        voice = (await env.voices())[item["profile_id"]]
        assert (voice["system_prompt"], voice["prompt_text"]) == (f"第{n}版人设", f"台詞{n}")
        (backup,) = env.backups()
        assert _manifest_of(backup)["system_prompt"] == f"第{n - 1}版人设"
    _assert_temp_empty()


async def test_update_repairs_a_broken_installed_package(env):
    (env.chars / "爱丽丝").mkdir(parents=True)
    (env.chars / "爱丽丝" / "manifest.json").write_text('{"id": "alice", "name": "爱丽丝"}', encoding="utf-8")
    CharacterManager.get_instance().discover_characters()
    fixed = _make_package_bytes("zip", "alice", "爱丽丝", system_prompt="修复版人设")
    assert (await env.post(fixed, "新.zip")).status_code == 409
    assert (await env.install(fixed, "新.zip", overwrite=True))["folder"] == "爱丽丝"
    assert _manifest_of(env.chars / "爱丽丝")["system_prompt"] == "修复版人设"


async def test_a_batch_names_every_installed_character_it_would_replace(env):
    """One clashes by folder, one by display name in another folder: both are asked about, then both are replaced."""
    for folder, name in (("bob", "鲍勃"), ("alice-old", "爱丽丝")):
        await env.install(_make_package_bytes("zip", folder, name, prefix=f"{folder}/", ref_text="旧"), "a.zip")
    entries = [_package_entries(f, n, prefix=f"{f}/", ref_text="新") for f, n in (("bob", "鲍勃"), ("alice-new", "爱丽丝"))]
    both = _archive("zip", {**entries[0], **entries[1]})
    asked = await env.post(both, "both.zip")
    assert asked.status_code == 409 and set(asked.json()["names"]) == {"bob", "alice-old"}
    await env.install(both, "both.zip", overwrite=True)
    assert sorted(p.name for p in env.chars.iterdir()) == ["alice-new", "bob"]
    texts = {v["name"]: (v["ref_audio_path"], v["prompt_text"]) for v in (await env.voices()).values()}
    assert texts["爱丽丝"] == ("characters/alice-new/refs/gentle.wav", "新") and texts["鲍勃"][1] == "新"


async def test_a_different_character_in_a_same_named_archive_gets_its_own_folder(env):
    """Two authors both send 「角色包.zip」: the second character must not ask to replace the first."""
    folders = [
        (await env.install(_make_package_bytes("zip", pkg_id, name), "角色包.zip"))["folder"]
        for pkg_id, name in (("alice", "爱丽丝"), ("natsume", "夏目"), ("yoshino", "芳乃"))
    ]
    assert folders == ["角色包", "角色包 (2)", "角色包 (3)"]
    again = await env.post(_make_package_bytes("zip", "natsume", "夏目"), "角色包.zip")
    assert again.status_code == 409 and again.json()["names"] == ["角色包 (2)"]


@pytest.mark.parametrize("hardlinks", [True, False])
async def test_updates_without_model_files_keep_the_weights_the_player_added(env, monkeypatch, hardlinks):
    """The pack ships without models; the player put their own in the folder, and later updates must not lose them."""
    if not hardlinks:
        monkeypatch.setattr(Path, "hardlink_to", lambda *_a: (_ for _ in ()).throw(OSError("not supported")))
    item = await env.install(_make_package_bytes("zip", "alice", "爱丽丝", weights=None), "a.zip")
    assert item["missing_voice_weights"] is True
    folder, own = env.chars / "a", {"models/我的.ckpt": b"G" * 700, "mine.pth": b"S" * 700}
    (folder / "models").mkdir()
    for rel, data in own.items():
        (folder / rel).write_bytes(data)
    paths = {"gpt_weights_path": str(folder / "models/我的.ckpt"), "sovits_weights_path": str(folder / "mine.pth")}
    assert (await env.client.put(f"/api/voice/profiles/{item['profile_id']}", json=paths)).status_code == 200
    # Undeclared, blank and missing keys all mean the same; twice in a row, so the kept copy survives its own backup.
    for prompt, extra in (("二版", {}), ("三版", {"gpt_weights": "", "sovits_weights": None, "weights_included": False})):
        update = _make_package_bytes("zip", "alice", "爱丽丝", weights=None, system_prompt=prompt, manifest=extra)
        assert (await env.install(update, "a.zip", overwrite=True))["missing_voice_weights"] is False
        voice = (await env.voices())[item["profile_id"]]
        assert (voice["text_only"], voice["system_prompt"]) == (False, prompt)
        assert (voice["gpt_weights_path"], voice["sovits_weights_path"]) == tuple(f"characters/a/{rel}" for rel in own)
        assert own.items() <= _files(folder).items() and own.items() <= _files(env.backups()[0]).items()
    # The author now ships a GPT model only: that one is used, the player's SoVITS model stays.
    half = _make_package_bytes("zip", "alice", "爱丽丝", weights=None, manifest={"gpt_weights": "new.ckpt"},
                               extra_entries={"new.ckpt": b"N" * 700})
    await env.install(half, "a.zip", overwrite=True)
    voice = (await env.voices())[item["profile_id"]]
    assert voice["gpt_weights_path"] == "characters/a/new.ckpt"
    assert voice["sovits_weights_path"] == "characters/a/mine.pth"
    # Another character of the same name takes the folder but not the player's models for the old one.
    other = await env.install(_make_package_bytes("zip", "alice2", "爱丽丝", weights=None), "a.zip", overwrite=True)
    assert other["missing_voice_weights"] is True and not (folder / "mine.pth").exists()


async def test_update_that_names_weights_it_does_not_contain_keeps_the_installed_ones(env):
    await env.install(_make_package_bytes("zip", "alice", "爱丽丝"), "爱丽丝.zip")
    update = _make_package_bytes("zip", "alice", "爱丽丝", include_weights=False)
    assert (await env.install(update, "爱丽丝.zip", overwrite=True))["missing_voice_weights"] is False
    assert (env.chars / "爱丽丝" / "gpt.ckpt").read_bytes() == GPT


async def test_update_keeps_a_custom_voice_built_from_the_old_model(env):
    old, new = ("alice-e10.ckpt", "alice_e10.pth"), ("alice-e15.ckpt", "alice_e15.pth")
    item = await env.install(_make_package_bytes("zip", "alice", "爱丽丝", weights=old), "a.zip")
    own = {**_own_voice_files(env.root, "爱丽丝 撒娇版"), "gpt_weights_path": str(env.chars / "a" / old[0]),
           "sovits_weights_path": str(env.chars / "a" / old[1]), "ref_audio_path": str(env.chars / "a/refs/gentle.wav")}
    own_id = (await env.client.post("/api/voice/profiles", json=own)).json()["id"]
    # The update also drops the clip that voice uses, and the character itself moves to the new model.
    update = _make_package_bytes("zip", "alice", "爱丽丝", weights=new, audio="refs/new.wav")
    await env.install(update, "a.zip", overwrite=True)
    voices = await env.voices()
    keys = ("gpt_weights_path", "sovits_weights_path", "ref_audio_path")
    assert [voices[own_id][k] for k in keys] == [f"characters/a/{f}" for f in (*old, "refs/gentle.wav")]
    assert all((env.root / voices[own_id][k]).is_file() for k in keys)
    assert [voices[item["profile_id"]][k] for k in keys] == [f"characters/a/{f}" for f in (*new, "refs/new.wav")]


async def test_update_keeps_the_path_of_models_on_an_unplugged_drive(env):
    item = await env.install(_make_package_bytes("zip", "alice", "爱丽丝", weights=None), "a.zip")
    paths = (str(env.root / "usb" / "g.ckpt"), str(env.root / "usb" / "s.pth"))
    async with get_db() as conn:
        await conn.execute("UPDATE voice_profiles SET gpt_weights_path = ?, sovits_weights_path = ? WHERE id = ?;",
                           (*paths, item["profile_id"]))
        await conn.commit()
    update = _make_package_bytes("zip", "alice", "爱丽丝", weights=None, system_prompt="二版")
    assert (await env.install(update, "a.zip", overwrite=True))["missing_voice_weights"] is True
    voice = (await env.voices())[item["profile_id"]]
    assert (voice["gpt_weights_path"], voice["sovits_weights_path"], voice["system_prompt"]) == (*paths, "二版")


async def test_failed_update_leaves_the_installed_character_as_it_was(env, monkeypatch):
    await env.install(_make_package_bytes("zip", "alice", "爱丽丝", system_prompt="第一版人设"), "a.zip")
    folder = env.chars / "a"
    (folder / "玩家的笔记.txt").write_text("keep", encoding="utf-8")
    before, voices = _files(folder), await env.voices()
    good = _make_package_bytes("zip", "alice", "爱丽丝", system_prompt="第二版人设")
    broken = _make_package_bytes("zip", "alice", "爱丽丝", valid=False)

    async def refused(payload: bytes, status: int, expected: str) -> None:
        res = await env.post(payload, "a.zip", overwrite=True)
        assert res.status_code == status and expected in res.text, res.text
        assert "Errno" not in res.text and "WinError" not in res.text
        assert _files(folder) == before and await env.voices() == voices
        _assert_temp_empty()

    await refused(broken, 422, "发给对方修改")
    real_rename = os.rename

    def locked_rename(src, dst, *args, **kwargs):
        if Path(src).resolve() == folder.resolve():
            raise PermissionError(13, "Access is denied")
        return real_rename(src, dst, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", locked_rename)
        await refused(good, 409, "被其他程序占用")
    with monkeypatch.context() as patch:
        patch.setattr(cpi, "_place_packages", lambda *_a: (_ for _ in ()).throw(OSError("copy failed")))
        await refused(good, 500, "移动角色包失败")
    monkeypatch.setattr(cpi, "_package_import_meta", lambda *_a: (_ for _ in ()).throw(RuntimeError("late failure")))
    await refused(good, 500, "")


@pytest.mark.parametrize("rename_held", [False, True])
async def test_failed_update_with_a_file_held_by_antivirus_loses_nothing(env, monkeypatch, rename_held):
    await env.install(_make_package_bytes("zip", "natsume", "夏目"), "n.zip")
    folder = (env.chars / "n").resolve()
    before, real_unlink, real_rename = _files(folder), os.unlink, os.rename

    def held_unlink(path, *args, **kwargs):
        if Path(path).name == "held.pth":
            raise PermissionError(13, "The process cannot access the file", str(path))
        return real_unlink(path, *args, **kwargs)

    def held_rename(src, dst, *args, **kwargs):
        if rename_held and Path(src).resolve() == folder and Path(dst).parent.name.startswith("imp-"):
            raise PermissionError(13, "Access is denied", str(src))
        return real_rename(src, dst, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", held_unlink)
        patch.setattr(os, "rename", held_rename)
        patch.setattr(cpi.shutil, "_use_fd_functions", False)  # rmtree walks by path, as on Windows
        patch.setattr(cpi.time, "sleep", lambda _: None)
        bad = _make_package_bytes("zip", "natsume", "夏目", valid=False, extra_entries={"held.pth": b"z" * 2048})
        res = await env.post(bad, "n.zip", overwrite=True)
    assert res.status_code == 422, res.text
    # Where the old folder could not go back, its backup is still whole.
    assert _files(env.backups()[0] if rename_held else folder) == before


# A character package named like a voice the user made asks before taking that voice over.
def _own_voice_files(root: Path, name: str = "爱丽丝") -> dict[str, str]:
    own = root / "my"
    own.mkdir(exist_ok=True)
    (own / "g.ckpt").write_bytes(b"g" * 1024)
    (own / "s.pth").write_bytes(b"s" * 1024)
    write_test_wav(own / "ref.wav", duration_sec=5.0, sample_rate=8000, amplitude=2)
    return {
        "name": name, "gpt_weights_path": str(own / "g.ckpt"), "sovits_weights_path": str(own / "s.pth"),
        "ref_audio_path": str(own / "ref.wav"), "prompt_text": "自作の声です。", "system_prompt": "我自己写的人设",
    }


async def _create_own_voice(env, name: str = "爱丽丝") -> int:
    created = await env.client.post("/api/voice/profiles", json=_own_voice_files(env.root, name))
    assert created.status_code == 201, created.text
    return created.json()["id"]


ALICE = _make_package_bytes("zip", "alice", "爱丽丝", system_prompt="角色包的人设", lang="zh", ref_text="你好。")


async def test_keep_both_renames_every_own_voice_with_the_packages_name_or_alias(env):
    by_name, by_alias = await _create_own_voice(env), await _create_own_voice(env, "alice")
    before = await env.voices()
    asked = await env.post(ALICE, "a.zip")
    assert asked.status_code == 409 and not (env.chars / "a").exists()
    assert (asked.json()["code"], asked.json()["names"]) == ("own_voice_same_name", ["爱丽丝", "alice"])
    assert await env.voices() == before
    res = await env.post(ALICE, "a.zip", same_name="keep_both")
    assert res.status_code == 200, res.text
    assert {"name": "爱丽丝", "renamed_to": "爱丽丝（自建）"} in res.json()["kept_own_voices"]
    voices, package_id = await env.voices(), res.json()["imported"][0]["profile_id"]
    assert (voices[by_name]["name"], voices[by_alias]["name"]) == ("爱丽丝（自建）", "alice（自建）")
    assert voices[by_name]["system_prompt"] == voices[by_alias]["system_prompt"] == "我自己写的人设"
    assert package_id not in (by_name, by_alias) and voices[package_id]["system_prompt"] == "角色包的人设"
    await env.install(ALICE, "a.zip", overwrite=True)  # a later update has nothing left to ask


async def test_replace_lets_the_package_take_over_only_the_voice_of_its_own_name(env):
    by_name, by_alias = await _create_own_voice(env), await _create_own_voice(env, "alice")
    assert (await env.install(ALICE, "a.zip", same_name="replace"))["profile_id"] == by_name
    taken = (await env.voices())[by_name]
    assert (taken["system_prompt"], taken["prompt_text"], taken["prompt_lang"], taken["text_lang"]) == (
        "角色包的人设", "你好。", "zh", "ja",
    )
    assert taken["gpt_weights_path"] == "characters/a/gpt.ckpt"
    assert taken["ref_audio_path"] == "characters/a/refs/gentle.wav"
    # When the package renames itself later, the untouched alias voice is still the player's own.
    data = {**_manifest_of(env.chars / "a"), "name": "爱丽丝·新"}
    (env.chars / "a" / "manifest.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    assert (await env.client.post("/api/characters/rescan")).status_code == 200
    voices = await env.voices()
    assert voices[by_name]["name"] == "爱丽丝·新"
    assert (voices[by_alias]["name"], voices[by_alias]["system_prompt"]) == ("alice（自建）", "我自己写的人设")


async def test_a_package_unzipped_by_hand_leaves_the_own_voice_of_the_same_name_alone(env):
    own_id = await _create_own_voice(env)
    with zipfile.ZipFile(io.BytesIO(ALICE)) as zf:
        zf.extractall(env.chars / "爱丽丝")
    assert (await env.client.post("/api/characters/rescan")).status_code == 200
    voices = await env.voices()
    assert (voices[own_id]["name"], voices[own_id]["system_prompt"]) == ("爱丽丝（自建）", "我自己写的人设")
    assert [v["system_prompt"] for v in voices.values() if v["name"] == "爱丽丝"] == ["角色包的人设"]


@pytest.mark.parametrize(("answer", "valid"), [("replace", True), ("keep_both", False)])
async def test_failed_import_gives_the_own_voice_back(env, monkeypatch, answer, valid):
    own_id = await _create_own_voice(env)
    before = await env.voices()
    failure = cpi._ImportValidationError("导入中途失败")
    monkeypatch.setattr(cpi, "_package_import_meta", lambda *_a: (_ for _ in ()).throw(failure))
    res = await env.post(_make_package_bytes("zip", "alice", "爱丽丝", valid=valid), "a.zip", same_name=answer)
    assert res.status_code == 422 and not (env.chars / "a").exists()
    assert await env.voices() == before
    async with get_db() as conn:
        assert (await crud.get_voice_profile(conn, own_id)).package_id is None


async def test_unusable_clips_are_left_out_and_reported(env):
    """Whoever received a package cannot repair it, so it still installs with the emotions that work."""
    good = _wav_bytes()
    clips = {"gentle": good, "missing": None, "long": _wav_bytes(14.0), "garbage": b"not audio" * 50, "copy": good,
             "happy": _wav_bytes(5.0, 2)}
    emotions = {name: {"audio": f"refs/{name}.wav", "text": "こんにちは。", "lang": "ja"} for name in clips}
    files = {f"refs/{name}.wav": data for name, data in clips.items() if data}

    def pack(names: tuple[str, ...], default: str) -> bytes:
        chosen = {"emotions": {n: emotions[n] for n in names}, "default_emotion": default}
        return _make_package_bytes("zip", "alice", "爱丽丝", manifest=chosen, extra_entries=files)

    item = await env.install(pack(tuple(clips), "missing"), "a.zip")
    assert item["skipped_emotions"] == ["missing", "long", "garbage", "copy"]
    installed = _manifest_of(env.chars / "a")
    assert (list(installed["emotions"]), installed["default_emotion"]) == (["gentle", "happy"], "gentle")
    # An update lands in the installed folder under another file name and still says what it left out.
    update = await env.install(pack(("happy", "missing"), "happy"), "b.zip", overwrite=True)
    assert (update["folder"], update["skipped_emotions"]) == ("a", ["missing"])
    refused = await env.post(pack(("missing", "long"), "long"), "c.zip", overwrite=True)
    assert refused.status_code == 422
    assert all(part in refused.json()["detail"] for part in ("missing", "long", "发给对方修改"))
    emotions["missing"]["audio"] = "../../secret.wav"
    escaping = await env.post(pack(("happy", "missing"), "happy"), "c.zip", overwrite=True)
    assert escaping.status_code == 422 and "安全错误" in escaping.json()["detail"]


async def test_behavior_file_comes_with_the_package_and_a_broken_one_is_skipped(env):
    def pack(filename: str, body: bytes) -> bytes:
        return _make_package_bytes("zip", "shiori", "栞", extra_entries={filename: body})

    rule = {"id": "p", "keywords": ["海边"], "delta": 3, "reason": "scene"}
    good = json.dumps({"version": "1.0", "positive_keywords": [rule]}, ensure_ascii=False).encode()
    assert (await env.install(pack("Behavior.JSON", good), "s.zip"))["has_behavior"] is True
    assert "behavior.json" in {p.name for p in (env.chars / "s").iterdir()}
    assert resolve_character_behavior("栞").positive_keywords[0].keywords == ["海边"]
    res = await env.post(pack("behavior.json", b"{not json"), "s.zip", overwrite=True)
    assert res.status_code == 200 and res.json()["imported"][0]["has_behavior"] is False
    assert "behavior.json 无效，已跳过" in res.json()["behavior_warnings"][0]
    assert res.json()["catalog_warning"] and not (env.chars / "s" / "behavior.json").exists()
    assert "海边" not in str(resolve_character_behavior("栞"))
