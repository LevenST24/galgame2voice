"""Exporting a character as a .zip: what it carries, what it never carries, and importing it on another computer."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from urllib.parse import unquote
import zipfile

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services import character_package_check as cpc, character_package_export as cpe
from galgame2voice.services.character_behavior import clear_behavior_cache
from tests.test_character_package_import import BASE_URL, _files, _package_entries, _setup_app, env  # noqa: F401

PORTRAIT = {
    "default_costume": "default", "costumes": [{"id": "default", "name": "默认"}],
    "sprites": {"default": {"gentle": {"file": "gentle.png"}}},
}
BEHAVIOR = {"version": "1.0", "story_events": [{"id": "ev", "title": "旧书签", "keywords": ["晚霞"], "prompt_hint": "轻声提起"}]}
JUNK = (".DS_Store", "Thumbs.db", "scratch.tmp", "__pycache__/mod.pyc", ".git/config", ".env", "secrets.json",
        "memories.json", "local.sqlite3")


def write_pack(chars: Path, folder: str, name: str, **kwargs) -> Path:
    """An installed character with voice, portrait and behavior, as the player's folder holds it."""
    extra = {
        "portrait/manifest.json": json.dumps(PORTRAIT).encode(),
        "portrait/default/gentle.png": b"\x89PNG\r\n\x1a\nDATA",
        "behavior.json": json.dumps(BEHAVIOR, ensure_ascii=False).encode(),
        **kwargs.pop("extra_entries", {}),
    }
    for rel, content in _package_entries(folder, name, extra_entries=extra, **kwargs).items():
        (chars / folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (chars / folder / rel).write_bytes(content)
    return chars / folder


async def _bootstrap_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(tmp_path / "data" / "galgame2voice.db"))
    _root, app = _setup_app(tmp_path, monkeypatch)
    clear_behavior_cache()
    await init_db()
    return app


async def _rescan_and_get_id(client: AsyncClient, name: str) -> int:
    rescan = await client.post("/api/characters/rescan")
    assert rescan.status_code == 200, rescan.text
    listing = (await client.get("/api/characters")).json()["characters"]
    return next(int(item["id"]) for item in listing if item["name"] == name)


async def _export(client: AsyncClient, cid: int, **params) -> tuple[dict, dict[str, bytes]]:
    res = await client.get(f"/api/characters/{cid}/export", params=params)
    assert res.status_code == 200, res.text
    with zipfile.ZipFile(io.BytesIO(res.content)) as zf:
        files = {name: zf.read(name) for name in zf.namelist()}
    return json.loads(files["manifest.json"]), files


async def test_exported_character_is_the_same_after_import_on_another_computer(tmp_path, monkeypatch):
    app = await _bootstrap_env(tmp_path / "a", monkeypatch)
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 4096)  # stands for a model over 2 GiB, which needs a ZIP64 entry
    junk = {name: b"private" for name in JUNK}
    pack = write_pack(tmp_path / "a" / "characters", "shiori", "汐里", manifest={"work": "seaside", "version": "1.5.0"},
                      extra_entries={**junk, "sovits.pth": os.urandom(12_000)})
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        cid = await _rescan_and_get_id(client, "汐里")
        await client.put(f"/api/characters/{cid}/system-prompt", json={"system_prompt": "改过的人设"})
        res = await client.get(f"/api/characters/{cid}/export")
    assert res.status_code == 200 and res.headers["content-type"] == "application/zip"
    assert 'filename="shiori.zip"' in res.headers["content-disposition"]
    assert unquote(res.headers["content-disposition"].split("filename*=UTF-8''")[1]) == "汐里.zip"

    app = await _bootstrap_env(tmp_path / "b", monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        imported = await client.post("/api/characters/import", params={"filename": "汐里.zip"}, content=res.content)
        assert imported.status_code == 200, imported.text
        item = imported.json()["imported"][0]
        assert (item["name"], item["has_behavior"], item["missing_voice_weights"]) == ("汐里", True, False)
        voice = (await client.get(f"/api/voice/profiles/{item['profile_id']}")).json()["profile"]
        behavior = (await client.get(f"/api/characters/{item['profile_id']}/behavior")).json()
    assert voice["system_prompt"] == "改过的人设" and voice["prompt_text"] == "優しい声。"
    assert behavior["source"] == "pack" and behavior["config"]["story_events"][0]["title"] == "旧书签"
    before, after = _files(pack), _files(tmp_path / "b" / "characters" / "汐里")
    assert set(after) == set(before) - set(JUNK)
    rewritten = {"manifest.json", "behavior.json"}
    assert {k: after[k] for k in set(after) - rewritten} == {k: before[k] for k in set(after) - rewritten}
    old, new = json.loads(before["manifest.json"]), json.loads(after["manifest.json"])
    assert {k: new[k] for k in old} == old


async def test_light_and_metadata_exports_leave_the_models_out(env):  # noqa: F811
    """A light pack for sharing without the voice: no model file under any name, and it says so."""
    models = {"ptr/gpt.txt": b"characters/light/real.CKPT", "real.CKPT": b"G" * 99, "old/x.Pth": b"P" * 99}
    write_pack(env.chars, "light", "轻音", weights=("ptr/gpt.txt", "sovits.pth"), extra_entries=models)
    cid = await _rescan_and_get_id(env.client, "轻音")
    full, files = await _export(env.client, cid)
    assert {"real.CKPT", "sovits.pth"} <= set(files) and full.get("weights_included") is not False
    light, files = await _export(env.client, cid, include_weights="false")
    assert set(files) == {
        "manifest.json", "behavior.json", "refs/gentle.wav", "portrait/manifest.json", "portrait/default/gentle.png",
    }
    assert light["weights_included"] is False and not {"gpt_weights", "sovits_weights"} & set(light)
    meta, files = await _export(env.client, cid, include_assets="false")
    assert set(files) == {"manifest.json", "behavior.json"} and "audio" not in meta["emotions"]["gentle"]
    check = await env.client.get(f"/api/characters/{cid}/check", params={"include_assets": "false"})
    assert check.json()["ok"] is True


@pytest.mark.parametrize("pack_has_models", [False, True])
async def test_full_export_carries_the_models_the_character_speaks_with(env, pack_has_models):  # noqa: F811
    """Models chosen in the settings page stay in the engine folder; a full pack still has to speak after import."""
    models = ("gpt.ckpt", "weights/mine.pth") if pack_has_models else None
    write_pack(env.chars, "own", "自选", weights=models, manifest={"weights_included": False})
    cid = await _rescan_and_get_id(env.client, "自选")
    models = env.root / "data" / "host_folder"
    models.mkdir(parents=True)
    (models / "mine.ckpt").write_bytes(b"G" * 256)
    (models / "mine.pth").write_bytes(b"S" * 256)
    paths = {"gpt_weights_path": str(models / "mine.ckpt"), "sovits_weights_path": str(models / "mine.pth")}
    assert (await env.client.put(f"/api/voice/profiles/{cid}", json=paths)).status_code == 200
    check = (await env.client.get(f"/api/characters/{cid}/check")).json()
    assert [i["path"] for i in check["issues"] if i["code"] == "weight_bundled"] == ["mine.ckpt", "mine.pth"]
    assert check["ok"] is True and check["weights_bytes"] == 512
    manifest, files = await _export(env.client, cid)
    sovits = "weights/mine_2.pth" if pack_has_models else "weights/mine.pth"
    assert (manifest["gpt_weights"], manifest["sovits_weights"]) == ("weights/mine.ckpt", sovits)
    assert manifest["weights_included"] is True
    # The models the pack named before are not in use any more and would only add size.
    assert {n for n in files if n.endswith((".ckpt", ".pth"))} == {"weights/mine.ckpt", sovits}
    assert files["weights/mine.ckpt"] == b"G" * 256 and files[sovits] == b"S" * 256
    assert "host_folder" not in files["manifest.json"].decode() + json.dumps(check)
    _light, files = await _export(env.client, cid, include_weights="false")
    assert not [n for n in files if n.endswith((".ckpt", ".pth"))]


async def test_export_never_shares_other_files_or_paths_of_this_computer(env):  # noqa: F811
    """A pack from someone else can name any path here; only complete model files in model folders may be shared."""
    pack = write_pack(env.chars, "p", "外来", weights=None)
    cid = await _rescan_and_get_id(env.client, "外来")
    for name in ("data.db", "empty.ckpt", "../private.ckpt", "voice.pth"):
        target = (env.root / name).resolve()
        target.write_bytes(b"" if name.startswith("empty") else b"TOP_SECRET")
        async with get_db() as conn:
            await conn.execute("UPDATE voice_profiles SET gpt_weights_path = ? WHERE id = ?;", (str(target), cid))
            await conn.commit()
        manifest, files = await _export(env.client, cid)
        assert "gpt_weights" not in manifest and b"TOP_SECRET" not in b"".join(files.values()), target
    data = json.loads((pack / "manifest.json").read_text("utf-8"))
    data.update(gpt_weights="C:/host/gpt.ckpt", api_key="sk-1")
    data["portrait"] = {"base": "C:/host/p.png", "default_costume": "default"}
    (pack / "manifest.json").unlink()
    (pack / "Manifest.json").write_text(json.dumps(data), encoding="utf-8")
    manifest, files = await _export(env.client, cid)
    assert manifest["portrait"] == {"default_costume": "default"} and "Manifest.json" not in files
    assert b"host" not in files["manifest.json"] and b"sk-1" not in files["manifest.json"]


async def test_a_voice_without_a_package_folder_exports_its_text(env):  # noqa: F811
    async with get_db() as conn:
        made = await crud.create_voice_profile(conn, VoiceProfileCreate(
            name="纯音色", description="只在数据库", gpt_weights_path="D:/secret/a.ckpt", sovits_weights_path="D:/secret/a.pth",
            ref_audio_path="", prompt_text="", system_prompt="你是纯音色。",
        ))
    check = (await env.client.get(f"/api/characters/{made.id}/check")).json()
    assert [(i["severity"], i["path"]) for i in check["issues"]] == [("warning", "a.ckpt"), ("warning", "a.pth")]
    manifest, files = await _export(env.client, made.id)
    assert list(files) == ["manifest.json"] and b"secret" not in files["manifest.json"]
    assert (manifest["name"], manifest["description"], manifest["system_prompt"]) == ("纯音色", "只在数据库", "你是纯音色。")


async def test_unknown_and_builtin_characters_cannot_be_exported(env):  # noqa: F811
    builtin = await _rescan_and_get_id(env.client, "澄川 栞")
    for cid, status, checked in ((99999, 404, 404), (0, 404, 404), (builtin, 400, 200)):
        assert (await env.client.get(f"/api/characters/{cid}/export")).status_code == status
        check = await env.client.get(f"/api/characters/{cid}/check")
        assert check.status_code == checked and (checked == 404 or "内置角色" in check.json()["issues"][0]["message"])


async def test_export_refuses_links_outside_folders_and_oversized_packs(env, monkeypatch):  # noqa: F811
    pack = write_pack(env.chars, "safe", "安全")
    cid = await _rescan_and_get_id(env.client, "安全")

    async def refused(status: int, code: str, path: str | None = None) -> None:
        issues = (await env.client.get(f"/api/characters/{cid}/check")).json()["issues"]
        assert [(i["code"], i["path"]) for i in issues if i["severity"] == "error"] == [(code, path)]
        assert (await env.client.get(f"/api/characters/{cid}/export")).status_code == status

    for constant, limit, code in (("MAX_EXPORT_FILES", {"max_files": 2}, "export_too_many_files"),
                                  ("MAX_EXPORT_UNCOMPRESSED_BYTES", {"max_bytes": 1024}, "export_too_large")):
        with monkeypatch.context() as patch:
            patch.setattr(cpe, constant, *limit.values())
            issues = (await env.client.get(f"/api/characters/{cid}/check")).json()["issues"]
        assert [i["code"] for i in issues] == [code]
        with pytest.raises(cpe.CharacterExportTooLargeError):
            await cpe.export_character_package(cid, **limit)
    try:
        os.symlink(pack / "gpt.ckpt", pack / "refs" / "link")
    except OSError:
        pass  # Windows without the right to create links
    else:
        await refused(400, "pack_symlink", "refs/link")
    monkeypatch.setattr(cpc, "_resolve_pack_folder_for_check", lambda *_a: env.root.parent)
    monkeypatch.setattr(cpe, "_resolve_character_pack_folder", lambda *_a: env.root.parent)
    await refused(400, "pack_path_escape")
