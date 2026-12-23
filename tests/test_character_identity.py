"""Names, aliases and rescans: a character never borrows another one's row, and the player's edits stay."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import errno
import json
from pathlib import Path
import shutil
import sqlite3
import threading
from types import SimpleNamespace

import aiosqlite
from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import CharacterAffectionUpdate, VoiceProfileCreate, VoiceProfileUpdate
from galgame2voice.main import create_app
from galgame2voice.routers import characters
from galgame2voice.services import character_manager
from galgame2voice.services.builtin_characters import BUILTIN_SHIORI_NAME, resolve_active_profile_id
from galgame2voice.services.character_identity import (
    AmbiguousProfileName,
    memory_owner_id,
    own_voice_name,
    resolve_profile_for_query,
    select_profile,
)
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.tts_service import TtsService
from galgame2voice.services.voice_resolver import get_voice_resolver
from tests.helpers.audio import write_test_wav


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    return tmp_path


def _write_wav(path, frame=b"\x01\x00", seconds=4):
    write_test_wav(path, duration_sec=seconds, sample_rate=8000, frame=frame)


def install(root, package_id, name, aliases=(), folder=None, seconds=4, **manifest):
    package = root / "characters" / (folder or package_id)
    package.mkdir(parents=True)
    _write_wav(package / "gentle.wav", seconds=seconds)
    (package / "gpt.ckpt").write_bytes(b"x" * 5000)
    (package / "sovits.pth").write_bytes(b"x" * 5000)
    (package / "manifest.json").write_text(json.dumps({
        "id": package_id, "name": name, "aliases": list(aliases),
        "gpt_weights": "gpt.ckpt", "sovits_weights": "sovits.pth",
        "system_prompt": f"Persona for {name}",
        "emotions": {"gentle": {"audio": "gentle.wav", "text": name, "lang": "ja"}}, **manifest,
    }), encoding="utf-8")
    return package


def edit_manifest(package, encoding="utf-8", **changes):
    path = package / "manifest.json"
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), **changes}), encoding=encoding)


def catalog(root, monkeypatch=None):
    manager = CharacterManager(root / "characters")
    manager.discover_characters()
    if monkeypatch is not None:
        monkeypatch.setattr(character_manager, "get_character_manager", lambda: manager)
    return manager


@asynccontextmanager
async def _db(path):
    async with aiosqlite.connect(path) as conn:
        conn.row_factory = aiosqlite.Row
        yield conn


async def profile(conn, name, **overrides):
    return await crud.create_voice_profile(conn, VoiceProfileCreate(
        **{"name": name, "gpt_weights_path": "", "sovits_weights_path": "", **overrides},
    ))


async def own_rows(conn):
    return [row for row in await crud.list_voice_profiles(conn) if row.package_id != "builtin_shiori"]


@pytest.fixture
async def client(project):
    transport = ASGITransport(app=create_app(), raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as http:
        yield http


async def rescan(client):
    """Rescans, then lists the voices by name as the player sees them."""
    scanned = await client.post("/api/characters/rescan")
    assert scanned.status_code == 200, scanned.text
    voices = (await client.get("/api/voice/profiles")).json()
    assert voices["catalog_warning"] == scanned.json()["catalog_warning"]
    return {row["name"]: row for row in voices["profiles"] if not row.get("is_builtin")}


# --- Lookup ---


def test_lookup_is_exact_and_never_guesses_between_two_characters(project):
    install(project, "ann", "安 娜", ["Anna", "shared"])
    install(project, "bella", "Bella", ["shared", "安娜"])
    manager = catalog(project)
    found = {"ann": "ann", " ANNA ": "ann", "安娜（Anna）": "ann", "安娜": "ann", "ＢＥＬＬＡ": "bella"}
    for query, package_id in found.items():
        assert manager.get_character(query).id == package_id, query
        assert not manager.is_conflicting(query)
    for query, conflicting in (("shared", True), ("Bella(Anna)", True), ("Ann%", False), ("bel", False),
                               ("Bella(新)", False), ("", False), ("  ", False), ("nobody", False)):
        assert manager.get_character(query) is None, query
        assert manager.is_conflicting(query) is conflicting, query
        assert resolve_profile_for_query([], query, manager=manager) == (None, None, conflicting)
    rows = [{"id": 1, "name": "Anna"}, {"id": 2, "name": "Mine"}, {"id": 3, "name": "MINE"}]
    assert resolve_profile_for_query(rows, "安娜", manager=manager) == (rows[0], manager.get_character("ann"), False)
    assert resolve_profile_for_query(rows[:2], "mine", manager=manager) == (rows[1], None, False)
    with pytest.raises(AmbiguousProfileName):
        resolve_profile_for_query(rows, "mine", manager=manager)


def test_a_voice_row_matches_by_name_then_alias_then_bilingual_label():
    rows = [{"id": 1, "name": "Yoshino(芳乃)"}, {"id": 2, "name": "Yoshino"}, SimpleNamespace(id=3, name="芳乃")]
    assert select_profile(rows, "芳乃", ["Yoshino"]) is rows[2]
    assert select_profile(rows[:2], "芳乃", ["Yoshino"])["id"] == 2
    assert select_profile(rows[:1], "芳乃", ["Yoshino"])["id"] == 1
    assert select_profile([{"id": 4, "name": "芳乃(新)"}], "芳乃", ["Yoshino"]) is None
    with pytest.raises(AmbiguousProfileName):
        select_profile([{"id": 1, "name": "芳乃"}, {"id": 2, "name": " 芳乃 "}], "芳乃", [])
    taken = set()
    assert [own_voice_name("芳乃", taken) for _ in range(3)] == ["芳乃（自建）", "芳乃（自建2）", "芳乃（自建3）"]
    assert [memory_owner_id(value) for value in (None, -5, "abc", 7, "42")] == [0, 0, 0, 7, 42]


# --- Scan ---


def test_broken_packages_do_not_take_names_from_a_working_one(project):
    install(project, "ann", "Ann", ["Heroine"], folder="mmm")
    for folder in ("aaa", "zzz"):
        (install(project, folder, "Ann", ["Heroine"], folder=folder) / "gentle.wav").unlink()
    (install(project, "art_only", "ArtOnly") / "gentle.wav").unlink()
    manager = catalog(project)
    assert manager.get_character("Ann").id == manager.get_character("Heroine").id == "ann"
    assert manager.get_character("ArtOnly").id == "art_only"
    assert [package.id for package in manager.get_available_characters()] == ["ann"]


def test_a_copied_pack_folder_hides_only_the_clashing_copies_on_a_cold_start(project):
    install(project, "ann", "Ann", folder="first")
    install(project, "bob", "Bob")
    running = catalog(project)
    original = running.get_character("ann")
    install(project, "ＡＮＮ", "Ann Copy", folder="second")
    with pytest.raises(ValueError, match="ann"):
        running.discover_characters()
    assert running.get_character("ann") is original
    cold = CharacterManager(project / "characters")
    assert cold.get_character("bob").name == "Bob" and cold.get_character("ann") is None
    assert "角色包「first」「second」的 ID 都是" in cold.catalog_warning and "点「扫描」" in cold.catalog_warning
    shutil.rmtree(project / "characters" / "second")
    cold.discover_characters()
    assert cold.get_character("ann").name == "Ann" and cold.catalog_warning is None


def test_the_old_catalog_answers_until_a_scan_is_complete_and_after_one_that_failed(project, monkeypatch):
    for name in ("alpha", "beta"):
        install(project, name, name)
    manager = catalog(project)
    original, load = manager.get_character("beta"), manager._load_and_validate_package
    entered, release, fail = threading.Event(), threading.Event(), threading.Event()

    def paused_load(folder, manifest_path):
        if folder.name == "beta":
            entered.set()
            assert release.wait(5), "test did not release the scan"
            if fail.is_set():
                raise OSError("temporary read failure")
        return load(folder, manifest_path)

    monkeypatch.setattr(manager, "_load_and_validate_package", paused_load)
    edit_manifest(project / "characters" / "beta", name="new beta")
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(manager.discover_characters)
        try:
            assert entered.wait(5), "scan never reached beta"
            assert manager.get_character("beta") is original
            assert {package.name for package in manager.get_available_characters()} == {"alpha", "beta"}
        finally:
            release.set()
        pending.result(timeout=5)
    renamed = manager.get_character("new beta")
    fail.set()
    with pytest.raises(OSError, match="temporary read failure"):
        manager.discover_characters()
    assert manager.get_character("new beta") is renamed


async def test_rescan_says_in_chinese_which_packages_failed_and_why(project, client):
    install(project, "valid", "有效角色")
    install(project, "short", "短音频", folder="aa_folder", seconds=1)
    (install(project, "empty", "空模型", folder="bb_folder") / "sovits.pth").write_bytes(b"")
    (project / "characters" / "notes.txt").write_text("not a pack", encoding="utf-8")
    long_name = "cc_folder" + "x" * 95
    corrupt = install(project, "corrupt", "坏清单", folder=long_name)
    (corrupt / "manifest.json").write_text("{ invalid json", encoding="utf-8")
    fields = install(project, "fields", "缺字段", folder="dd_folder")
    (fields / "manifest.json").write_text("{}", encoding="utf-8")
    scan = (await client.post("/api/characters/rescan")).json()
    assert scan["characters"] == ["有效角色"]
    warning = scan["catalog_warning"]
    assert warning.startswith("角色包「aa_folder（短音频）」不合格：") and "1.00 秒，不在 3 到 10 秒范围内" in warning
    assert "bb_folder" in warning and "0 字节" in warning
    assert f"角色包「{long_name}」不合格：manifest.json 不是有效的 JSON（第 1 行附近）" in warning
    assert "dd_folder" not in warning and warning.endswith("另有 1 个角色包不合格（共 4 个）。")
    listed = (await client.get("/api/characters")).json()
    assert [c["name"] for c in listed["characters"] if not c["is_builtin"]] == ["有效角色"]
    assert listed["catalog_warning"] == warning
    for folder in ("aa_folder", "bb_folder", long_name):
        shutil.rmtree(project / "characters" / folder)
    assert "manifest.json 缺少 id、name" in (await client.post("/api/characters/rescan")).json()["catalog_warning"]
    shutil.rmtree(fields)
    install(project, "other_work", "有效角色")
    assert (await client.post("/api/characters/rescan")).json()["catalog_warning"] == (
        "角色包「other_work」「valid」的角色名都是「有效角色」，请修改其中一个 manifest.json 中的 name，"
        "然后到「设置中心 → 角色与会话」点「扫描」。"
    )


# --- Rescan keeps rows, sessions and the player's own settings ---


async def test_a_renamed_package_keeps_its_row_session_and_affection(project, client):
    package = install(project, "char_01", "夏目")
    row_id = (await rescan(client))["夏目"]["id"]
    chat = {"id": "s1", "title": "夏目的对话", "voice_profile_id": row_id}
    assert (await client.post("/api/chat/sessions", json=chat)).status_code == 200
    async with characters.get_db() as conn:
        await crud.update_character_affection(
            conn, "default_user", row_id, CharacterAffectionUpdate(affection_score=42))
        await conn.commit()
    assert (await get_voice_resolver().resolve_context(character_name="夏目")).profile_id == row_id
    for name, aliases in (("四季夏目", ["夏目"]), ("夏目酱", []), ("夏目酱", [])):
        edit_manifest(package, name=name, aliases=aliases)
        rows = await rescan(client)
        assert {row["name"]: row["id"] for row in rows.values()} == {name: row_id}
        for query in (name, *aliases):
            resolved = await get_voice_resolver().resolve_context(character_name=query)
            assert (resolved.name, resolved.profile_id) == (name, row_id)
    [session] = (await client.get("/api/chat/sessions")).json()["sessions"]
    assert (session["id"], session["voice_profile_id"]) == ("s1", row_id)
    async with characters.get_db() as conn:
        assert (await crud.get_character_affection(conn, "default_user", row_id)).affection_score == 42


async def test_another_package_in_the_same_folder_or_under_a_shared_name_gets_its_own_row(project, client):
    package = install(project, "char_01", "shared")
    old = (await rescan(client))["shared"]
    edit_manifest(package, name="Alice", aliases=["shared"])
    install(project, "bella", "Bella", ["shared"])
    rows = await rescan(client)
    assert rows["shared"]["id"] == old["id"] and {"Alice", "Bella"} <= set(rows)
    edit_manifest(package, id="char_02", name="栞那", aliases=[], system_prompt="Persona for 栞那")
    rows = await rescan(client)
    assert rows["shared"]["system_prompt"] == old["system_prompt"] and rows["栞那"]["id"] != old["id"]


async def test_a_custom_voice_made_from_package_files_is_never_taken_over(project, client):
    package = install(project, "char_01", "夏目")
    row_id = (await rescan(client))["夏目"]["id"]
    created = await client.post("/api/voice/profiles", json={
        "name": "夏目（自制）", "gpt_weights_path": str(package / "gpt.ckpt"),
        "sovits_weights_path": str(package / "sovits.pth"), "ref_audio_path": str(package / "gentle.wav"),
        "system_prompt": "我的自定义人设",
    })
    assert created.status_code == 201, created.text
    assert (await client.delete(f"/api/voice/profiles/{row_id}")).status_code == 409
    async with characters.get_db() as conn:  # What an earlier version did when the player deleted it.
        assert await crud.delete_voice_profile(conn, row_id)
    (package / ".deleted_profile_id").write_text(str(row_id), encoding="utf-8")
    rows = await rescan(client)
    # The package returns under its old id, which its memories and diary are kept under.
    assert set(rows) == {"夏目", "夏目（自制）"} and rows["夏目"]["id"] == row_id
    assert (rows["夏目（自制）"]["id"], rows["夏目（自制）"]["system_prompt"]) == (created.json()["id"], "我的自定义人设")


async def test_sync_updates_the_right_row_and_keeps_what_the_player_chose(project, isolate_test_database, monkeypatch):
    package = install(project, "ann", "Ann", ["Anna"], folder="other-folder")
    install(project, "bella", "Bella")
    (package / "refs").mkdir()
    shutil.copy(package / "gentle.wav", package / "refs" / "custom.wav")
    for path in ("audio/mine.wav", "models/custom.ckpt"):
        (project / path).parent.mkdir(exist_ok=True)
        (project / path).write_bytes(b"user file")
    manager = catalog(project)
    monkeypatch.chdir(project.parent)
    async with _db(isolate_test_database) as conn:
        longer = await profile(conn, "Annabelle", system_prompt="User persona")
        bella = await profile(conn, "Bella", ref_audio_path="characters/bella/gone.wav", prompt_text="old words")
        ann = await profile(conn, "Ann", gpt_weights_path="models/custom.ckpt", ref_audio_path="audio/mine.wav",
                            sovits_weights_path="characters/other-folder/sovits.pth", prompt_text="User text")
        gone = await profile(conn, "Unavailable", ref_audio_path="characters/removed/gentle.wav")
        assert await manager.sync_with_db(conn) >= 2
        rows = {row.id: row for row in await own_rows(conn)}
        assert set(rows) == {longer.id, bella.id, ann.id, gone.id}
        assert rows[longer.id].system_prompt == "User persona"
        assert rows[ann.id].system_prompt == "Persona for Ann"
        assert (rows[ann.id].gpt_weights_path, rows[ann.id].ref_audio_path, rows[ann.id].prompt_text) == (
            "models/custom.ckpt", "audio/mine.wav", "User text")
        assert (rows[bella.id].ref_audio_path, rows[bella.id].prompt_text, rows[bella.id].gpt_weights_path) == (
            "characters/bella/gentle.wav", "Bella", "characters/bella/gpt.ckpt")
        for row, clip, words in ((ann, "refs/custom.wav", "Custom words"),
                                 (bella, "characters/other-folder/gentle.wav", "Ann")):
            await crud.update_voice_profile(
                conn, row.id, VoiceProfileUpdate(ref_audio_path=clip, prompt_text=words))
        await manager.sync_with_db(conn)
        moved, own = await crud.get_voice_profile(conn, ann.id), await crud.get_voice_profile(conn, bella.id)
        assert (own.ref_audio_path, own.prompt_text) == ("characters/bella/gentle.wav", "Bella")
        assert (moved.ref_audio_path, moved.prompt_text) == ("characters/other-folder/refs/custom.wav", "Custom words")
        # The package's own row stays its row even when nothing in it comes from the package any more.
        await crud.update_voice_profile(conn, ann.id, VoiceProfileUpdate(
            ref_audio_path="audio/mine.wav", sovits_weights_path="models/custom.ckpt"))
        assert await manager.sync_with_db(conn) == 0
        assert {row.name for row in await own_rows(conn)} == {"Ann", "Annabelle", "Bella", "Unavailable"}


async def test_a_voice_made_under_a_package_name_is_renamed_and_both_stay(project, isolate_test_database):
    install(project, "ann", "Ann", ["Anna"])
    (project / "audio").mkdir()
    (project / "audio" / "mine.wav").write_bytes(b"user file")
    manager = catalog(project)
    async with _db(isolate_test_database) as conn:
        mine = await profile(conn, "Ann", ref_audio_path="audio/mine.wav", system_prompt="My persona")
        await manager.sync_with_db(conn)
        rows = {row.name: row for row in await own_rows(conn)}
        assert set(rows) == {"Ann", "Ann（自建）"}
        assert (rows["Ann（自建）"].id, rows["Ann（自建）"].system_prompt) == (mine.id, "My persona")
        assert rows["Ann"].package_id == "ann"


async def test_two_rows_that_could_be_the_package_are_both_left_alone(project, isolate_test_database):
    install(project, "ann", "Ann", ["Anna"])
    manager = catalog(project)
    async with _db(isolate_test_database) as conn:
        await profile(conn, "Anna", system_prompt="first")
        await profile(conn, "ANNA", system_prompt="second")
        assert [await manager.sync_with_db(conn), await manager.sync_with_db(conn)] == [0, 0]
        assert [row.system_prompt for row in await own_rows(conn)] == ["first", "second"]


async def test_sync_writes_nothing_when_one_package_fails(project, isolate_test_database, monkeypatch):
    install(project, "ann", "Ann")
    install(project, "bella", "Bella")
    manager = catalog(project)
    insert = manager._insert_new_profile

    async def fail_second(conn, name, *args):
        if name == "Bella":
            raise RuntimeError("synthetic sync failure")
        return await insert(conn, name, *args)

    monkeypatch.setattr(manager, "_insert_new_profile", fail_second)
    async with _db(isolate_test_database) as conn:
        with pytest.raises(RuntimeError, match="synthetic sync"):
            await manager.sync_with_db(conn)
        assert await crud.list_voice_profiles(conn) == []


async def test_the_built_in_character_is_always_listed_but_never_the_default(project, client):
    assert await rescan(client) == {}
    alone = (await client.get("/api/characters")).json()
    assert ([c["is_active"] for c in alone["characters"]], alone["active_character_id"]) == ([False], None)
    assert resolve_active_profile_id(None, [*alone["characters"], {"id": 7, "package_id": None}]) == 7
    install(project, "ann", "Ann")
    await rescan(client)

    async def shiori():
        listed = (await client.get("/api/characters")).json()["characters"]
        assert {c["name"]: c["is_active"] for c in listed} == {"Ann": True, BUILTIN_SHIORI_NAME: False}
        [row], [ann] = ([c for c in listed if c["is_builtin"] is builtin] for builtin in (True, False))
        assert ann["is_default"] is True  # The first installed package is, though it does not ask to be.
        return row

    row = await shiori()
    assert (row["package_id"], row["text_only"], row["is_default"]) == ("builtin_shiori", True, False)
    portrait = (await client.get(f"/api/characters/{row['id']}/portrait")).json()
    assert (portrait["enabled"], portrait["writable"], portrait["is_builtin"]) == (True, False, True)
    assert (await _put_prompt(client, row["id"], "我改过的栞")).status_code == 200
    async with characters.get_db() as conn:
        await conn.execute("UPDATE voice_profiles SET is_default = 1, ref_audio_path = 'a', gpt_weights_path = 'g', "
                           "sovits_weights_path = 's', prompt_text = 'p', description = '' WHERE id = ?", (row["id"],))
        await conn.commit()
    await rescan(client)
    assert await shiori() == row
    async with characters.get_db() as conn:
        saved = await crud.get_voice_profile(conn, row["id"])
    assert saved.system_prompt == "我改过的栞"
    assert (saved.ref_audio_path, saved.gpt_weights_path, saved.sovits_weights_path, saved.prompt_text) == ("",) * 4


# --- Persona edits: the pack's manifest and the database change together or not at all ---


def _put_prompt(client, character_id, text):
    return client.put(f"/api/characters/{character_id}/system-prompt", json={"system_prompt": text})


def _on_disk(package):
    return json.loads((package / "manifest.json").read_text(encoding="utf-8"))["system_prompt"]


@pytest.fixture
async def ann(project, client):
    package = install(project, "ann", "Ann")
    return SimpleNamespace(package=package, id=(await rescan(client))["Ann"]["id"], old="Persona for Ann")


async def _assert_persona(client, ann, text):
    async with characters.get_db() as conn:
        assert (await crud.get_voice_profile(conn, ann.id)).system_prompt == text
    assert _on_disk(ann.package) == text
    assert characters.get_character_manager().get_character("ann").system_prompt == text
    assert (await rescan(client))["Ann"]["system_prompt"] == text


async def test_persona_is_saved_in_the_pack_and_the_database(client, ann):
    edit_manifest(ann.package, encoding="utf-8-sig", description="记事本保存")
    saved = await _put_prompt(client, ann.id, "新的人设")
    assert saved.status_code == 200, saved.text
    assert saved.json() == {
        "character_id": ann.id, "name": "Ann", "system_prompt": "新的人设", "length": 4,
        "manifest_path": str(ann.package / "manifest.json"),
    }
    raw = (ann.package / "manifest.json").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf") and json.loads(raw)["description"] == "记事本保存"
    await _assert_persona(client, ann, "新的人设")


async def test_persona_scan_does_not_block_other_requests(project, client, ann, monkeypatch):
    install(project, "bella", "Bella")
    entered, release, waited = threading.Event(), threading.Event(), []

    def slow_duration(path):
        entered.set()
        waited.append(release.wait(timeout=5))
        return 4.0

    monkeypatch.setattr(TtsService, "get_audio_duration", staticmethod(slow_duration))
    save = asyncio.create_task(_put_prompt(client, ann.id, "新的人设"))
    try:
        assert await asyncio.to_thread(entered.wait, 5), "the save did not scan the packages"
        assert (await client.get("/api/characters")).status_code == 200
    finally:
        release.set()
    assert (await asyncio.wait_for(save, timeout=10)).status_code == 200
    assert waited == [True]


async def test_overlapping_persona_saves_end_with_the_last_one_in_both_places(client, ann, monkeypatch):
    started, release, calls, real_get_db = asyncio.Event(), asyncio.Event(), [], characters.get_db

    @asynccontextmanager
    async def gated_get_db(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            started.set()
            await release.wait()
        async with real_get_db(*args, **kwargs) as conn:
            yield conn

    with monkeypatch.context() as patch:
        patch.setattr(characters, "get_db", gated_get_db)
        first = asyncio.create_task(_put_prompt(client, ann.id, "PROMPT-A"))
        await asyncio.wait_for(started.wait(), timeout=10)
        second = asyncio.create_task(_put_prompt(client, ann.id, "PROMPT-B"))
        await asyncio.wait({second}, timeout=0.5)
        release.set()
        results = await asyncio.wait_for(asyncio.gather(first, second), timeout=10)
    assert [result.status_code for result in results] == [200, 200]
    await _assert_persona(client, ann, "PROMPT-B")


@pytest.mark.parametrize("failure,status,detail", [
    ("locked", 500, "人设保存到数据库失败"), ("deleted", 404, "not found"), ("disk", 500, "磁盘空间不足"),
    ("duplicate", 409, "的 ID 都是 ann"), ("cancel-scan", None, None), ("cancel-write", None, None),
])
async def test_a_failed_persona_save_leaves_the_old_text_everywhere(project, client, ann, monkeypatch, failure, status,
                                                                    detail):
    manager, copy = characters.get_character_manager(), None
    discover, write_text, write_bytes = manager.discover_characters, Path.write_text, Path.write_bytes
    writing, cancels = asyncio.Event(), [failure == "cancel-scan"]

    async def update_profile(*args, **kwargs):
        writing.set()
        if failure == "locked":
            raise sqlite3.OperationalError("database is locked")
        if failure == "cancel-write":
            await asyncio.Event().wait()
        return None

    def full_disk(real):
        def write(self, *args, **kwargs):
            if self.name == "manifest.json.tmp":
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(self, *args, **kwargs)
        return write

    def cancelled_discover(*args, **kwargs):
        if cancels[0]:
            cancels[0] = False
            raise asyncio.CancelledError
        return discover(*args, **kwargs)

    with monkeypatch.context() as patch:
        if failure in ("locked", "deleted", "cancel-write"):
            patch.setattr(crud, "update_voice_profile", update_profile)
        elif failure == "disk":
            patch.setattr(Path, "write_text", full_disk(write_text))
            patch.setattr(Path, "write_bytes", full_disk(write_bytes))
        elif failure == "duplicate":
            copy = install(project, "ann", "Ann Copy", folder="second")
        elif failure == "cancel-scan":
            patch.setattr(manager, "discover_characters", cancelled_discover)
        if status is None:
            request = characters.SystemPromptUpdate(system_prompt="不该保存")
            save = asyncio.create_task(characters.update_character_system_prompt(ann.id, request))
            if failure == "cancel-write":
                await asyncio.wait_for(writing.wait(), timeout=10)
                save.cancel()
            with pytest.raises(asyncio.CancelledError):
                await save
        else:
            response = await _put_prompt(client, ann.id, "不该保存")
            assert response.status_code == status, response.text
            assert detail in response.json()["detail"]
    assert _on_disk(ann.package) == ann.old
    if copy is not None:
        assert detail in (await client.get("/api/voice/profiles")).json()["catalog_warning"]
        shutil.rmtree(copy)
    await _assert_persona(client, ann, ann.old)


async def test_persona_of_a_custom_voice_touches_no_pack(client, ann):
    async with characters.get_db() as conn:
        mine = await profile(conn, "Mine", system_prompt="Old persona")
    saved = await _put_prompt(client, mine.id, "我的人设")
    assert (saved.status_code, saved.json()["manifest_path"]) == (200, None)
    assert (await rescan(client))["Mine"]["system_prompt"] == "我的人设"
    assert _on_disk(ann.package) == ann.old
    assert (await _put_prompt(client, 999999, "x")).status_code == 404
