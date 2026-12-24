"""Making, editing, deleting and finding voices, for the player's own ones and those of character packs."""

import asyncio
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock

import pytest

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import CharacterAffectionUpdate, UserMemoryCreate
from galgame2voice.database.session import get_db
from galgame2voice.routers import voice as voice_router
from galgame2voice.services import character_voice_catalog
from galgame2voice.services.builtin_characters import BUILTIN_SHIORI_NAME
from galgame2voice.services.character_identity import DuplicateCharacterId
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.voice_manager import VoiceManager
from galgame2voice.services.voice_resolver import VoiceProfileResolver, get_voice_resolver
from tests.helpers.audio import write_test_wav
from tests.voice_support import add_voice, api, install_pack, make_engine_folder, switch, use_project_root, voice


@pytest.fixture
async def http(tmp_path, monkeypatch):
    use_project_root(monkeypatch, tmp_path)
    monkeypatch.setattr(voice_router, "_scan_cache", {})
    monkeypatch.setattr(voice_router, "_discover_gpt_sovits_roots", lambda: [])
    monkeypatch.setattr(VoiceManager, "switch_profile", AsyncMock(return_value=True))
    async with api() as client:
        yield client


async def voices(http):
    return {row["name"]: row for row in (await http.get("/api/voice/profiles")).json()["profiles"]}


async def rescan(http):
    response = await http.post("/api/characters/rescan")
    assert response.json()["status"] == "ok", response.text
    return await voices(http)


async def scanned_paths(http):
    found = (await http.get("/api/voice/scan-models")).json()
    return [Path(item["path"]) for kind in ("gpt_weights", "sovits_weights", "audio_files") for item in found[kind]]


async def test_own_voice_is_created_edited_made_default_and_deleted(http):
    first = await add_voice(http, "first", is_default=True, gpt_weights_path=" weights/first.ckpt ")
    second = await add_voice(http, "second", prompt_lang="zh", text_lang="ja")
    saved = (await http.get(f"/api/voice/profiles/{first}")).json()["profile"]
    assert saved["gpt_weights_path"] == "weights/first.ckpt" and saved["prompt_text"] == "firstです"
    edited = await http.put(f"/api/voice/profiles/{second}", json={"name": "SECOND", "is_default": True})
    assert edited.status_code == 200 and edited.json()["profile"]["name"] == "SECOND"
    assert (edited.json()["profile"]["prompt_lang"], edited.json()["profile"]["text_lang"]) == ("zh", "ja")
    assert {name: row["is_default"] for name, row in (await voices(http)).items()} == {"first": 0, "SECOND": 1}
    assert (await http.delete(f"/api/voice/profiles/{first}")).json()["moved_to"] is None
    assert list(await voices(http)) == ["SECOND"]
    missing = [await http.get("/api/voice/profiles/9999"), await http.delete("/api/voice/profiles/9999"),
               await http.put("/api/voice/profiles/9999", json={"name": "second"})]
    assert [response.status_code for response in missing] == [404] * 3


@pytest.mark.parametrize("fields, status, told", [
    ({"name": "  "}, 422, "音色名称不能为空"),
    ({"gpt_weights_path": " "}, 422, "GPT 权重路径不能为空"),
    ({"sovits_weights_path": " \n"}, 422, "SoVITS 权重路径不能为空"),
    ({"name": "ＴＡＫＥＮ"}, 409, "已有名为「Taken」的音色，请换一个名称。"),
    ({"ref_audio_path": "{tmp}/../stray.wav"}, 400, "Invalid file path"),
    ({"ref_audio_path": "{tmp}/engine/long.wav"}, 422, "参考音频长 12.0 秒"),
    ({"ref_audio_path": "{tmp}/engine/video.wav"}, 422, "不是真正的 .wav 音频"),
])
async def test_bad_voice_is_refused_in_chinese_and_nothing_is_saved(http, tmp_path, monkeypatch, fields, status, told):
    engine = tmp_path / "engine"
    engine.mkdir()
    monkeypatch.setenv("GPT_SOVITS_DIR", str(engine))
    write_test_wav(engine / "good.wav", duration_sec=4)
    write_test_wav(engine / "long.wav", duration_sec=12)
    (engine / "video.wav").write_bytes(b"\x00\x00\x00 ftypisom" + b"\x00" * 64)
    fields = {key: value.replace("{tmp}", str(tmp_path)) for key, value in fields.items()}
    await add_voice(http, "Taken")
    mine = await add_voice(http, "mine", ref_audio_path=str(engine / "good.wav"))
    before = await voices(http)
    for response in (await http.post("/api/voice/profiles", json=voice("other", **fields)),
                     await http.put(f"/api/voice/profiles/{mine}", json={"description": "被拒绝", **fields})):
        assert response.status_code == status and told in response.json()["detail"], response.text
    assert await voices(http) == before


async def test_full_disk_is_explained_when_a_voice_is_saved(http, monkeypatch):
    mine = f"/api/voice/profiles/{await add_voice(http, 'mine')}"
    full = AsyncMock(side_effect=sqlite3.OperationalError("database or disk is full"))
    for action in ("create", "update", "delete"):
        monkeypatch.setattr(crud, f"{action}_voice_profile", full)
    for response in (await http.post("/api/voice/profiles", json=voice("other")),
                     await http.put(mine, json={"description": "x"}), await http.delete(mine)):
        assert response.status_code == 507 and "磁盘空间不足" in response.json()["detail"]


@pytest.mark.parametrize("head, accepted", [
    (b"OggS", True), (b"fLaC", True), (b"ID3\x04", True), (b"\xff\xfb", True), (b"\xff\xf1", False),
])
async def test_clip_of_unknown_length_is_saved_only_when_it_is_audio(http, tmp_path, head, accepted):
    write_test_wav(tmp_path / "voices" / "clip.mp3", duration_sec=4).write_bytes(head + b"\x00" * 60)
    created = await http.post("/api/voice/profiles", json=voice("clip", ref_audio_path="voices/clip.mp3"))
    assert created.status_code == (201 if accepted else 422)


async def test_deleted_pack_voice_stays_deleted_until_its_folder_is_put_back(http, tmp_path):
    install_pack(tmp_path, "ann", "Ann")
    ann = (await rescan(http))["Ann"]["id"]
    async with get_db() as conn:
        await crud.get_or_create_character_affection(conn, user_id="default_user", character_id=ann)
        await crud.update_character_affection(
            conn, "default_user", ann, CharacterAffectionUpdate(affection_score=80, affection_level=4))
        await crud.upsert_memory(conn, UserMemoryCreate(
            user_id="default_user", character_id=ann, category="nickname", fact_key="nickname", fact_value="小雨"))
    responses = await asyncio.gather(*(http.delete(f"/api/voice/profiles/{ann}") for _ in range(2)))
    assert sorted(response.status_code for response in responses) == [200, 404]
    deleted = next(response for response in responses if response.status_code == 200)
    backup = tmp_path / deleted.json()["moved_to"]
    assert backup.parent == get_settings().data_dir / "deleted_characters" and (backup / "manifest.json").is_file()
    assert "Ann" not in await rescan(http)
    assert await scanned_paths(http) == []
    shutil.move(str(backup), str(tmp_path / "characters" / "ann"))
    restored = (await rescan(http))["Ann"]["id"]
    listed = (await http.get("/api/characters")).json()["characters"]
    assert next(row for row in listed if row["name"] == "Ann")["affection"]["affection_score"] == 80
    memories = (await http.get(f"/api/characters/memories?character_id={restored}")).json()["memories"]
    assert [memory["fact_value"] for memory in memories] == ["小雨"]


async def test_pack_voice_still_in_use_or_locked_is_not_deleted(http, tmp_path, monkeypatch):
    package = install_pack(tmp_path, "ann", "Ann")
    ann = (await rescan(http))["Ann"]["id"]
    files = sorted(package.rglob("*"))
    borrowed = await add_voice(http, "Ann 温柔版", gpt_weights_path=str(package / "gpt.ckpt"))
    refused = await http.delete(f"/api/voice/profiles/{ann}")
    assert refused.status_code == 409
    assert refused.json()["detail"] == "「Ann 温柔版」还在用这个角色包里的模型或参考音频，请先删除它，再删除「Ann」。"
    assert (await http.delete(f"/api/voice/profiles/{borrowed}")).status_code == 200
    with monkeypatch.context() as locked:
        locked.setattr(os, "rename", MagicMock(side_effect=PermissionError(32, "in use")))
        refused = await http.delete(f"/api/voice/profiles/{ann}")
    assert refused.status_code == 409 and "没能移到备份文件夹" in refused.json()["detail"]
    with monkeypatch.context() as broken:
        broken.setattr(crud, "delete_voice_profile", AsyncMock(return_value=False))
        assert (await http.delete(f"/api/voice/profiles/{ann}")).status_code == 404
    assert sorted(package.rglob("*")) == files and (await rescan(http))["Ann"]["id"] == ann


async def test_built_in_text_only_character_stays_and_never_loads_a_voice(http):
    shiori = (await rescan(http))[BUILTIN_SHIORI_NAME]["id"]
    assert (await http.delete(f"/api/voice/profiles/{shiori}")).status_code == 400
    for edit, status in (({"is_default": True}, 400), ({"description": "x"}, 200)):
        assert (await http.put(f"/api/voice/profiles/{shiori}", json=edit)).status_code == status
    for endpoint in ("voice", "characters"):
        assert (await switch(http, shiori, endpoint)).status_code == 200
    VoiceManager.switch_profile.assert_not_awaited()
    assert (await http.get("/api/voice/profiles")).json()["active_profile_id"] is None


async def test_own_variant_of_a_pack_voice_keeps_its_own_identity(http, tmp_path, isolate_test_database):
    package = install_pack(tmp_path, "anna", "安娜", ["Anna", "安娜 (特别)"])
    write_test_wav(tmp_path / "voices" / "v2.wav", duration_sec=4)
    base = (await rescan(http))["安娜"]["id"]
    variant = await add_voice(http, "安娜 (V2)", gpt_weights_path="characters/anna/gpt.ckpt",
                              ref_audio_path="voices/v2.wav", prompt_text="V2 台词")
    for query, name, profile_id in (("安娜 (V2)", "安娜 (V2)", variant), ("安娜 (Anna)", "安娜", base),
                                    ("安娜（anna）", "安娜", base), ("安娜 (特别)", "安娜", base)):
        switched = (await http.post("/api/characters/switch", json={"character_name": query})).json()
        assert (switched["character"], switched["character_id"]) == (name, profile_id)
    saved = await http.put(f"/api/characters/{variant}/system-prompt", json={"system_prompt": "变体人设"})
    assert saved.status_code == 200
    assert json.loads((package / "manifest.json").read_text(encoding="utf-8"))["system_prompt"] == "安娜的人设"
    listed = await rescan(http)
    assert [listed[name]["system_prompt"] for name in ("安娜", "安娜 (V2)")] == ["安娜的人设", "变体人设"]
    assert (listed["安娜"]["prompt_lang"], listed["安娜"]["text_lang"]) == ("zh", "ja")
    resolver = VoiceProfileResolver()
    mine = await resolver.resolve_context(isolate_test_database, character_name="安娜 (V2)")
    assert (mine.profile_id, mine.prompt_text, Path(mine.ref_audio_path).name) == (variant, "V2 台词", "v2.wav")
    packed = await resolver.resolve_context(isolate_test_database, character_name="安娜 (Anna)")
    clip = str((package / "gentle.wav").resolve())
    assert packed.profile_id == base and packed.get_emotion_ref("gentle")["ref_audio_path"] == clip
    assert clip not in [reference["ref_audio_path"] for reference in mine.emotions.values()]


async def test_unreadable_pack_folder_keeps_its_voice_usable(http, tmp_path, monkeypatch, isolate_test_database):
    install_pack(tmp_path, "ann", "Ann")
    ann = (await rescan(http))["Ann"]["id"]
    for name in ("resolve_identity", "get_character"):
        monkeypatch.setattr(CharacterManager, name, MagicMock(side_effect=OSError("unreadable")))
    context = await VoiceProfileResolver().resolve_context(isolate_test_database, profile_id=ann)
    assert (context.profile_id, context.name) == (ann, "Ann")


@pytest.mark.parametrize("saved, used, text", [
    ("characters/bea/gentle.wav", "characters/ann/gentle.wav", "Ann"),
    ("characters/ann/gone.wav", "characters/ann/gentle.wav", "Ann"),
    ("", "characters/ann/gentle.wav", "Ann"),
    ("gentle.wav", "characters/ann/gentle.wav", "saved text"),
    ("extra.wav", "characters/ann/extra.wav", "saved text"),
    ("voices/mine.wav", "voices/mine.wav", "saved text"),
])
async def test_pack_voice_never_speaks_with_a_lost_or_foreign_clip(
    http, tmp_path, isolate_test_database, saved, used, text,
):
    for name in ("Ann", "Bea"):
        install_pack(tmp_path, name.lower(), name)
    for name in ("characters/ann/extra.wav", "voices/mine.wav"):
        write_test_wav(tmp_path / name, duration_sec=4)
    profile = (await rescan(http))["Ann"]["id"]
    async with get_db() as conn:
        await conn.execute("UPDATE voice_profiles SET ref_audio_path = ?, prompt_text = 'saved text' WHERE id = ?",
                           (saved, profile))
        await conn.commit()
    resolver = VoiceProfileResolver(max_entries=1)
    context = await resolver.resolve_context(isolate_test_database, profile_id=profile)
    assert (context.ref_audio_path, context.prompt_text) == (str((tmp_path / used).resolve()), text)
    assert await resolver.resolve_context(isolate_test_database, profile_id=9999) is None
    (tmp_path / used).unlink()
    if "bea" in saved:
        lost = await resolver.resolve_context(isolate_test_database, profile_id=profile)
        assert (lost.ref_audio_path, lost.prompt_text) == ("", "")


@pytest.mark.parametrize("failing, status, told", [
    ("database", 500, "人设保存到数据库失败"), ("file", 500, "写入角色 manifest.json 失败"), ("rescan", 409, "重复"),
    ("deleted meanwhile", 404, "not found"),
])
async def test_persona_that_cannot_be_saved_leaves_pack_and_voice_unchanged(
    http, tmp_path, monkeypatch, failing, status, told,
):
    manifest = install_pack(tmp_path, "ann", "Ann") / "manifest.json"
    ann = (await rescan(http))["Ann"]["id"]
    original, seen = manifest.read_bytes(), []

    async def disk_full(*_args, **_kwargs):
        seen.append(manifest.read_bytes())
        raise sqlite3.OperationalError("database or disk is full")

    async def save(text):
        return await http.put(f"/api/characters/{ann}/system-prompt", json={"system_prompt": text})

    with monkeypatch.context() as broken:
        if failing == "database":
            broken.setattr("galgame2voice.routers.characters.crud.update_voice_profile", disk_full)
        elif failing == "deleted meanwhile":
            broken.setattr("galgame2voice.routers.characters.crud.update_voice_profile", AsyncMock(return_value=None))
        elif failing == "file":
            broken.setattr(character_voice_catalog.os, "replace", MagicMock(side_effect=PermissionError(13, "in use")))
        else:
            broken.setattr(CharacterManager, "discover_characters", MagicMock(side_effect=DuplicateCharacterId("重复")))
        failed = await save("草稿")
    assert failed.status_code == status and told in failed.json()["detail"]
    assert set(seen) <= {original} and manifest.read_bytes() == original
    assert (await rescan(http))["Ann"]["system_prompt"] == "Ann的人设"
    assert not list(manifest.parent.glob("*.tmp"))
    assert [(await save(text)).status_code for text in (" ", "新")] == [422, 200]
    assert json.loads(manifest.read_text(encoding="utf-8"))["system_prompt"] == "新"
    assert (await http.put("/api/characters/9999/system-prompt", json={"system_prompt": "x"})).status_code == 404


@pytest.mark.parametrize("body, status", [({"character_id": 9999}, 404), ({"character_name": "谁"}, 404), ({}, 400)])
async def test_switching_to_an_unknown_character_is_refused(http, body, status):
    assert (await http.post("/api/characters/switch", json=body)).status_code == status


async def test_model_picker_offers_own_files_first_and_hides_engine_and_generated_ones(http, tmp_path, monkeypatch):
    engine = make_engine_folder(tmp_path / "outside" / "engine")
    monkeypatch.setattr(voice_router, "_discover_gpt_sovits_roots", lambda: [str(engine)])
    hidden = [".local/a.ckpt", "Pretrained_Models/s2.pth", "uvr5_weights/u.pth",
              ".runtime-data/deleted_characters/ann/d.ckpt",
              ".runtime-data/replaced_characters/ann/r.wav", "outside/engine/logs/x/D_1.pth"]
    offered = [".runtime-data/own.ckpt", ".runtime-data/own.pth", "characters/Demo/gentle.wav"]
    many = [f"outside/engine/GPT_weights/{number:03}.ckpt" for number in range(60)]
    for name in hidden + offered + many:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(b"x")
    paths = [path.relative_to(tmp_path).as_posix() for path in await scanned_paths(http)]
    assert set(offered) <= set(paths) and not set(hidden) & set(paths) and len(paths) == len(set(paths))
    found = (await http.get("/api/voice/scan-models")).json()
    assert Path(found["gpt_weights"][0]["path"]) == tmp_path / ".runtime-data" / "own.ckpt"
    assert len(found["gpt_weights"]) == 50 and found["hidden"] == {"gpt_weights": 11}


@pytest.mark.parametrize("client_ip, file_type, picked", [
    ("192.168.1.20", "directory", {"selected_path": "", "picker_unavailable": True}),
    ("127.0.0.1", "directory", {"selected_path": "D:/engine"}),
    ("::ffff:127.0.0.1", "gpt", {"selected_path": "D:/a.ckpt"}),
    ("127.0.0.1", None, {"selected_path": "", "picker_unavailable": True}),
])
async def test_file_picker_opens_only_for_this_computer(monkeypatch, client_ip, file_type, picked):
    tkinter, dialog = ModuleType("tkinter"), ModuleType("tkinter.filedialog")
    dialog.askdirectory = lambda **_: "D:/engine"
    dialog.askopenfilename = lambda **_: "D:/a.ckpt"
    tkinter.Tk, tkinter.filedialog = MagicMock(), dialog
    monkeypatch.setitem(sys.modules, "tkinter", tkinter if file_type else None)
    monkeypatch.setitem(sys.modules, "tkinter.filedialog", dialog)
    async with api(client=(client_ip, 54321)) as client:
        response = await client.post("/api/voice/browse-file", json={"file_type": file_type or "directory"})
    assert response.json() == picked
    assert tkinter.Tk.called == tkinter.Tk.return_value.destroy.called == ("D:" in picked["selected_path"])


async def test_player_readings_are_saved_and_a_bad_one_is_refused(http):
    readings = [{"written": "夏目", "reading": "なつめ"}]
    assert (await http.put("/api/voice/readings", json={"readings": readings})).status_code == 200
    unread = [{"written": "猫", "reading": ""}]
    assert (await http.put("/api/voice/readings", json={"readings": unread})).status_code == 422
    assert (await http.get("/api/voice/readings")).json()["readings"] == [{"written": "夏目", "reading": "ナツメ"}]


# --- Reading a voice while it is being changed -------------------------------------------------------


async def test_resolved_voice_follows_edits_and_the_enabled_selection(http):
    resolver = get_voice_resolver()
    first, second = await add_voice(http, "first"), await add_voice(http, "second")
    async with get_db() as conn:
        await crud.set_active_voice_profile(conn, first)
    assert (await resolver.resolve_context()).name == "first"
    await http.put(f"/api/voice/profiles/{first}", json={"name": "renamed", "prompt_text": "新しい"})
    changed = await resolver.resolve_context(profile_id=first)
    assert (changed.name, changed.prompt_text) == ("renamed", "新しい")
    assert await resolver.resolve_context(character_name="first") is None
    async with get_db() as conn:
        await crud.set_active_voice_profile(conn, second)
    assert (await resolver.resolve_context()).name == "second"


@pytest.mark.parametrize("change", ["edit", "delete", "none"])
async def test_change_during_a_voice_read_is_not_missed(http, monkeypatch, change):
    resolver = get_voice_resolver()
    profile = await add_voice(http, "voice")
    fetch, reads = resolver._fetch_raw_profile, []
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_fetch(*args):
        reads.append(await fetch(*args))
        entered.set()
        await release.wait()
        return reads[-1]

    monkeypatch.setattr(resolver, "_fetch_raw_profile", slow_fetch)
    tasks = [asyncio.create_task(resolver.resolve_context(profile_id=profile)) for _ in range(5)]
    await asyncio.wait_for(entered.wait(), 5)
    if change == "edit":
        await http.put(f"/api/voice/profiles/{profile}", json={"prompt_text": "新しい"})
    elif change == "delete":
        async with get_db() as conn:
            await crud.delete_voice_profile(conn, profile)
    release.set()
    contexts = await asyncio.gather(*tasks)
    expected = {"edit": "新しい", "delete": None, "none": "voiceです"}[change]
    assert {getattr(context, "prompt_text", None) for context in contexts} == {expected}
    assert len(reads) == (1 if change == "none" else 2)
