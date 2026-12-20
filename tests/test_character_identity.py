"""Character lookup and reconciliation must never borrow another identity."""

import asyncio
import errno
import json
import shutil
import sqlite3
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite
import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.main import create_app
from galgame2voice.routers import characters
from galgame2voice.services import character_manager
from galgame2voice.services.character_manager import CharacterManager
from tests.helpers.audio import write_test_wav


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    return tmp_path


def _write_wav(path, frame=b"\x01\x00", seconds=4):
    write_test_wav(path, duration_sec=seconds, sample_rate=8000, frame=frame)


def install(root, package_id, name, aliases=(), folder=None, seconds=4):
    package = root / "characters" / (folder or package_id)
    package.mkdir(parents=True)
    _write_wav(package / "gentle.wav", seconds=seconds)
    (package / "gpt.ckpt").write_bytes(b"x" * 5000)
    (package / "sovits.pth").write_bytes(b"x" * 5000)
    (package / "manifest.json").write_text(json.dumps({
        "id": package_id, "name": name, "aliases": list(aliases),
        "gpt_weights": "gpt.ckpt", "sovits_weights": "sovits.pth",
        "system_prompt": f"Persona for {name}",
        "emotions": {"gentle": {"audio": "gentle.wav", "text": name, "lang": "ja"}},
    }), encoding="utf-8")
    return package


def catalog(root, monkeypatch=None):
    manager = CharacterManager(root / "characters")
    manager.discover_characters()
    if monkeypatch is not None:
        monkeypatch.setattr(character_manager, "get_character_manager", lambda: manager)
    return manager


def _copy_ref(folder, target="gentle.wav", source="gentle.wav"):
    refs = folder / "refs"
    refs.mkdir(exist_ok=True)
    (refs / target).write_bytes((folder / source).read_bytes())


@asynccontextmanager
async def _db(path):
    async with aiosqlite.connect(path) as conn:
        conn.row_factory = aiosqlite.Row
        yield conn


async def profile(conn, name, **overrides):
    return await crud.create_voice_profile(conn, VoiceProfileCreate(
        **{"name": name, "gpt_weights_path": "", "sovits_weights_path": "", **overrides},
    ))


@pytest.mark.parametrize("query", ["Ann", "annabelle-extra", "bel", "A%", "A_"])
def test_lookup_does_not_guess_from_substrings(project, query):
    install(project, "annabelle", "Annabelle")
    assert catalog(project).get_character(query) is None


def test_ambiguous_alias_does_not_depend_on_scan_order_and_is_conflicting(project):
    install(project, "alice", "Alice", ["shared"])
    install(project, "bella", "Bella", ["shared"])
    manager = catalog(project)
    assert manager.get_character("shared") is None
    assert manager.get_character("alice").name == "Alice"
    assert manager.is_conflicting("shared") is True
    assert manager.is_conflicting("Alice") is False
    assert manager.is_conflicting("") is False
    assert manager.is_conflicting("nonexistent") is False


def test_exact_name_beats_another_packages_alias(project):
    install(project, "ann", "Ann")
    install(project, "other", "Other", ["Ann"])
    assert catalog(project).get_character("Ann").id == "ann"


def test_bilingual_and_whitespace_names_keep_compatibility(project):
    install(project, "ann", "安 娜", ["Anna"])
    manager = catalog(project)
    assert manager.get_character("安娜（Anna）").id == "ann"
    assert manager.get_character(" Anna ").id == "ann"


def test_duplicate_manifest_ids_preserve_previous_catalog(project):
    install(project, "ann", "Ann")
    manager = catalog(project)
    original = manager.get_character("ann")
    install(project, "ann", "Impostor", folder="second")
    with pytest.raises(ValueError, match="ann"):
        manager.discover_characters()
    assert manager.get_character("ann") is original


def test_duplicate_folder_at_cold_start_keeps_the_other_packages(project):
    """A copied pack folder hides only the clashing copies, and the notice names both folders."""
    install(project, "ann", "Ann", folder="first")
    install(project, "ann", "Ann Copy", folder="second")
    install(project, "bob", "Bob")
    manager = CharacterManager(project / "characters")
    manager.discover_characters()
    assert manager.get_character("bob") is not None
    assert manager.get_character("ann") is None
    warning = manager.catalog_warning
    assert "「first」" in warning and "「second」" in warning and "ann" in warning


async def test_sync_exact_profile_beats_longer_name(project, isolate_test_database):
    install(project, "ann", "Ann")
    manager = catalog(project)
    async with _db(isolate_test_database) as conn:
        other = await profile(conn, "Annabelle", system_prompt="User persona")
        exact = await profile(conn, "Ann")
        await manager.sync_with_db(conn)
        assert (await crud.get_voice_profile(conn, other.id)).system_prompt == "User persona"
        assert (await crud.get_voice_profile(conn, exact.id)).system_prompt == "Persona for Ann"
        assert await manager.sync_with_db(conn) == 0


async def test_sync_alias_cannot_claim_another_package_name(project, isolate_test_database):
    install(project, "ann", "Ann", ["Bella"])
    install(project, "bella", "Bella")
    manager = catalog(project)
    async with _db(isolate_test_database) as conn:
        original = await profile(conn, "Bella")
        await manager.sync_with_db(conn)
        rows = [row for row in await crud.list_voice_profiles(conn) if row.package_id != "builtin_shiori"]
        assert {row.name for row in rows} == {"Ann", "Bella"}
        assert (await crud.get_voice_profile(conn, original.id)).system_prompt == "Persona for Bella"


async def test_ambiguous_profiles_are_preserved_without_duplicate_inserts(project, isolate_test_database):
    install(project, "ann", "Ann", ["Anna"])
    manager = catalog(project)
    async with _db(isolate_test_database) as conn:
        await profile(conn, "Anna", system_prompt="first")
        await profile(conn, "ANNA", system_prompt="second")
        assert await manager.sync_with_db(conn) == 0
        assert await manager.sync_with_db(conn) == 0
        rows = [row for row in await crud.list_voice_profiles(conn) if row.package_id != "builtin_shiori"]
        assert [row.system_prompt for row in rows] == ["first", "second"]


async def test_rescan_does_not_delete_user_profiles(project, isolate_test_database):
    install(project, "ann", "Ann")
    manager = catalog(project)
    async with _db(isolate_test_database) as conn:
        custom = await profile(conn, "kazari", system_prompt="My settings")
        absent = await profile(conn, "Unavailable", ref_audio_path="characters/removed/gentle.wav")
        await manager.sync_with_db(conn)
        assert (await crud.get_voice_profile(conn, custom.id)).system_prompt == "My settings"
        assert await crud.get_voice_profile(conn, absent.id) is not None


def test_existing_e_drive_weights_are_not_replaced(monkeypatch):
    monkeypatch.setattr(Path, "exists", lambda self: True)
    monkeypatch.setattr(Path, "is_file", lambda self: True)
    assert not CharacterManager._weight_needs_healing("E:/models/custom.ckpt")


async def test_sync_preserves_shared_reference_and_user_weights(project, isolate_test_database, monkeypatch):
    install(project, "ann", "Ann", folder="different-folder")
    manager = catalog(project)
    shared = project / "audio" / "shared" / "natsume_gentle.wav"
    shared.parent.mkdir(parents=True)
    shared.write_bytes(b"user reference")
    weights = project / "models" / "custom.ckpt"
    weights.parent.mkdir()
    weights.write_bytes(b"user model")
    elsewhere = project / "unrelated-cwd"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    async with _db(isolate_test_database) as conn:
        original = await profile(conn, "Ann", gpt_weights_path="models/custom.ckpt",
                                 ref_audio_path="audio/shared/natsume_gentle.wav", prompt_text="User text")
        await manager.sync_with_db(conn)
        result = await crud.get_voice_profile(conn, original.id)
        assert result.gpt_weights_path == "models/custom.ckpt"
        assert result.ref_audio_path == "audio/shared/natsume_gentle.wav"
        assert result.prompt_text == "User text"


async def test_sync_adopts_a_row_from_before_package_id_that_uses_the_package_models(project, isolate_test_database):
    install(project, "ann", "Ann")
    manager = catalog(project)
    mine = project / "audio" / "mine.wav"
    mine.parent.mkdir(parents=True)
    mine.write_bytes(b"user reference")
    async with _db(isolate_test_database) as conn:
        original = await profile(conn, "Ann", gpt_weights_path="characters/ann/gpt.ckpt",
                                 ref_audio_path="audio/mine.wav", prompt_text="User text")
        await manager.sync_with_db(conn)
        rows = [row for row in await crud.list_voice_profiles(conn) if row.package_id != "builtin_shiori"]
        assert [(row.id, row.name) for row in rows] == [(original.id, "Ann")]
        assert rows[0].ref_audio_path == "audio/mine.wav"


async def test_startup_does_not_replace_unknown_voice_with_default(project, isolate_test_database):
    bundled = project / "audio" / "references" / "natsume" / "gentle.ogg"
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"unrelated voice")
    async with _db(isolate_test_database) as conn:
        original = await profile(conn, "Other", ref_audio_path="missing.wav", prompt_text="Other words")
        assert await crud.auto_heal_voice_profiles(conn) == 0
        result = await crud.get_voice_profile(conn, original.id)
        assert result.ref_audio_path == "missing.wav"
        assert result.prompt_text == "Other words"


async def test_sync_rolls_back_all_changes_when_one_package_fails(project, isolate_test_database, monkeypatch):
    install(project, "ann", "Ann")
    install(project, "bella", "Bella")
    manager = catalog(project)
    insert = manager._insert_new_profile

    async def fail_second(conn, name, *args):
        if name == "Bella":
            raise RuntimeError("synthetic sync failure")
        await insert(conn, name, *args)

    monkeypatch.setattr(manager, "_insert_new_profile", fail_second)
    async with _db(isolate_test_database) as conn:
        with pytest.raises(RuntimeError, match="synthetic sync"):
            await manager.sync_with_db(conn)
        assert await crud.list_voice_profiles(conn) == []


async def test_startup_preserves_valid_external_audio(project, isolate_test_database, monkeypatch):
    root = project / "app"
    root.mkdir()
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(root))
    get_settings.cache_clear()
    external = project / "external.wav"
    external.write_bytes(b"user audio outside the install")
    async with _db(isolate_test_database) as conn:
        original = await profile(conn, "Custom", ref_audio_path=str(external))
        assert await crud.auto_heal_voice_profiles(conn) == 0
        assert (await crud.get_voice_profile(conn, original.id)).ref_audio_path == str(external)


def test_runtime_audio_search_refuses_ambiguous_bare_paths(project, monkeypatch):
    from galgame2voice.utils.path_guard import resolve_existing_audio_path

    for package_id in ("ann", "bella"):
        _copy_ref(install(project, package_id, package_id.title()))
    catalog(project, monkeypatch)
    assert resolve_existing_audio_path("refs/gentle.wav") is None
    assert resolve_existing_audio_path("characters/ann/refs/gentle.wav") == project / "characters/ann/refs/gentle.wav"


async def test_sync_qualifies_own_package_relative_reference(project, isolate_test_database):
    _copy_ref(install(project, "ann", "Ann"), "custom.wav")
    manager = catalog(project)
    async with _db(isolate_test_database) as conn:
        original = await profile(conn, "Ann", ref_audio_path="refs/custom.wav", prompt_text="Custom transcript")
        await manager.sync_with_db(conn)
        updated = await crud.get_voice_profile(conn, original.id)
        assert updated.ref_audio_path == "characters/ann/refs/custom.wav"
        assert updated.prompt_text == "Custom transcript"


def test_invalid_package_does_not_poison_valid_package_identity(project):
    install(project, "ann", "Ann", ["Heroine"], folder="mmm_valid")
    for folder_name, pkg_id in (("aaa_broken", "broken_a"), ("zzz_broken", "broken_z")):
        broken = install(project, pkg_id, "Ann", ["Heroine"], folder=folder_name)
        (broken / "gentle.wav").unlink()
    portrait_only = install(project, "portrait_only", "PortraitOnly")
    (portrait_only / "gentle.wav").unlink()

    manager = catalog(project)
    assert manager.get_character("Ann").id == "ann"
    assert manager.get_character("Heroine").id == "ann"
    assert manager.get_character("PortraitOnly").id == "portrait_only"


def test_empty_weight_file_marks_the_package_broken(project):
    """A 0-byte .pth left by an interrupted copy must not pass the scan."""
    folder = install(project, "ann", "Ann")
    (folder / "sovits.pth").write_bytes(b"")
    manager = catalog(project)
    assert not manager.get_character("ann").is_valid
    assert "0 字节" in manager.catalog_warning


def test_runtime_audio_search_prioritizes_package_id_over_alias(project, monkeypatch):
    from galgame2voice.utils.path_guard import resolve_existing_audio_path

    ann = install(project, "ann", "Ann", ["Bella"])
    bella = install(project, "bella", "Bella")
    for folder in (ann, bella):
        _copy_ref(folder)
    _copy_ref(bella, "only_bella.wav")

    catalog(project, monkeypatch)
    assert resolve_existing_audio_path("audio/references/bella/gentle.wav") == bella / "refs" / "gentle.wav"
    assert resolve_existing_audio_path("refs/only_bella.wav") is None


def test_voice_profile_resolver_scopes_audio_to_owning_package(project, monkeypatch):
    from galgame2voice.services.voice_resolver import VoiceProfileResolver

    ann = install(project, "ann", "Ann")
    bella = install(project, "bella", "Bella")
    for folder in (ann, bella):
        _copy_ref(folder, "custom.wav")

    catalog(project, monkeypatch)
    resolver = VoiceProfileResolver()

    own_ctx = resolver._build_context({"id": 1, "name": "Ann", "ref_audio_path": "refs/custom.wav", "prompt_text": "Ann custom"})
    assert Path(own_ctx.ref_audio_path) == (ann / "refs" / "custom.wav").resolve()
    assert own_ctx.prompt_text == "Ann custom"

    healed_ctx = resolver._build_context(
        {"id": 2, "name": "Ann", "ref_audio_path": "characters/bella/gentle.wav", "prompt_text": "Bella prompt"}
    )
    assert Path(healed_ctx.ref_audio_path) == (ann / "gentle.wav").resolve()
    assert healed_ctx.prompt_text == "Ann"

    conflicting_ctx = resolver._build_context({"id": 3, "name": "Ann (Bella)", "ref_audio_path": "missing.wav", "prompt_text": ""})
    assert conflicting_ctx.ref_audio_path == "missing.wav"
    assert conflicting_ctx.emotions == {}


async def test_resolve_profile_for_query_edge_cases(project, isolate_test_database, monkeypatch):
    from galgame2voice.services.character_identity import AmbiguousProfileName, resolve_profile_for_query

    install(project, "ann", "Ann", ["Annie"])
    for pkg_id, name in (("cathy", "Cathy"), ("dora", "Dora")):
        install(project, pkg_id, name, ["shared_alias"])
    manager = catalog(project, monkeypatch)
    async with _db(isolate_test_database) as conn:
        profiles = [await profile(conn, name) for name in ("Ann", "Cathy", "CustomStandalone")]
    p_ann, _p_cathy, p_custom = profiles

    def resolve(query):
        matched, pkg, conflicting = resolve_profile_for_query(profiles, query, manager=manager)
        return (matched and matched.id), (pkg and pkg.id), conflicting

    assert resolve_profile_for_query(profiles, "", manager=manager) == (None, None, False)
    assert resolve_profile_for_query(profiles, "   ", manager=manager) == (None, None, False)
    assert resolve("shared_alias") == (None, None, True)
    assert resolve("Ann") == (p_ann.id, "ann", False)
    assert resolve("annie") == (p_ann.id, "ann", False)
    assert resolve("CustomStandalone") == (p_custom.id, None, False)

    async with _db(isolate_test_database) as conn:
        p_dup = await profile(conn, "CUSTOMSTANDALONE")
    profiles_with_dup = [*profiles, p_dup]
    with pytest.raises(AmbiguousProfileName):
        resolve_profile_for_query(profiles_with_dup, "customstandalone", manager=manager)


@pytest.mark.parametrize("duplicate_id", ["ann", "ＡＮＮ"])
async def test_duplicate_id_cold_start_keeps_profiles_and_reports_conflict(
    project, isolate_test_database, monkeypatch, duplicate_id,
):
    from galgame2voice.routers import characters, voice

    install(project, "ann", "Ann", folder="first")
    second = install(project, duplicate_id, "Ann Copy", folder="second")
    manager = CharacterManager(project / "characters")
    monkeypatch.setattr(character_manager, "get_character_manager", lambda: manager)
    monkeypatch.setattr(characters, "get_character_manager", lambda: manager)
    monkeypatch.setattr(voice, "get_character_manager", lambda: manager)
    async with _db(isolate_test_database) as conn:
        await profile(conn, "Saved")
        await conn.commit()

    manager.discover_characters()
    result = await characters.list_characters(user_id="default_user")
    voices = await voice.list_voice_profiles()
    assert any(p["name"] == "Saved" for p in result["characters"])
    assert any(p["name"] == "Saved" for p in voices["profiles"])
    assert "角色包「first」「second」的 ID 都是" in result["catalog_warning"] and "到「设置中心 → 角色与会话」点「扫描」" in result["catalog_warning"]
    assert voices["catalog_warning"] == result["catalog_warning"]
    assert manager.get_character("ann") is None

    (second / "manifest.json").unlink()
    manager.discover_characters()
    assert manager.get_character("ann").name == "Ann"
    assert (await characters.list_characters(user_id="default_user"))["catalog_warning"] is None
    assert (await voice.list_voice_profiles())["catalog_warning"] is None


async def test_missing_reference_under_default_directory_does_not_borrow_default_package(
    project, isolate_test_database, monkeypatch
):
    from galgame2voice.services.voice_resolver import VoiceProfileResolver
    from galgame2voice.services.tts_service import TtsService
    from galgame2voice.utils.path_guard import resolve_existing_audio_path

    pkg_dir = install(project, "natsume", "四季夏目")
    manager = catalog(project, monkeypatch)
    CharacterManager._instance = manager

    async with _db(isolate_test_database) as conn:
        await manager.sync_with_db(conn)
        weights = {"gpt_weights_path": str(pkg_dir / "gpt.ckpt"), "sovits_weights_path": str(pkg_dir / "sovits.pth")}
        bob = await profile(conn, "Bob", **weights, ref_audio_path="audio/default/gentle.wav",
                            prompt_text="Bob custom transcript")
        alice = await profile(conn, "Alice", **weights, ref_audio_path="", prompt_text="Alice custom transcript")
        await conn.commit()

    for missing in ("audio/default/gentle.wav", r"C:\Users\Default\voices\gentle.wav", "characters/default/gentle.wav"):
        assert resolve_existing_audio_path(missing) is None

    resolver = VoiceProfileResolver()
    ctx = await resolver.resolve_context(isolate_test_database, profile_id=bob.id)
    assert ctx is not None
    assert ctx.ref_audio_path == "audio/default/gentle.wav"
    assert "natsume" not in ctx.ref_audio_path

    class RealEngineClient:
        base_url = "http://127.0.0.1:9880"
        current_refer_audio = "engine/old_ref.wav"
        current_refer_text = "engine old prompt"

    service = TtsService(client=RealEngineClient(), audio_dir=project / "audio", db_path=isolate_test_database)
    populated = await service._populate_voice_profile_opts(
        {"voice_profile_id": alice.id, "ref_audio_path": "audio/default/gentle.wav"}
    )
    assert populated["ref_audio_path"] == "audio/default/gentle.wav"
    assert populated["prompt_text"] == "Alice custom transcript"
    assert "natsume" not in populated["ref_audio_path"].lower()
    assert populated["ref_audio_path"] != "engine/old_ref.wav"
    assert populated["prompt_text"] != "engine old prompt"

    assert resolve_existing_audio_path("external/relocated/characters/natsume/gentle.wav") == pkg_dir / "gentle.wav"
    assert resolve_existing_audio_path("refs/gentle.wav") == pkg_dir / "gentle.wav"


def _profile_named(payload: dict, name: str) -> dict:
    matches = [row for row in payload["profiles"] if row["name"] == name]
    assert len(matches) == 1, payload
    return matches[0]


@asynccontextmanager
async def _app_client(*, raise_app_exceptions=False, timeout=30.0):
    CharacterManager.reset_instance()
    try:
        transport = ASGITransport(app=create_app(), raise_app_exceptions=raise_app_exceptions)
        async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080", timeout=timeout) as client:
            yield client
    finally:
        CharacterManager.reset_instance()


async def _scan_ann(client):
    scanned = await client.post("/api/characters/rescan")
    assert scanned.status_code == 200, scanned.text
    return await _listed_ann(client)


async def _listed_ann(client):
    return _profile_named((await client.get("/api/voice/profiles")).json(), "Ann")


def _put_prompt(client, character_id, text):
    return client.put(f"/api/characters/{character_id}/system-prompt", json={"system_prompt": text})


async def test_failed_persona_save_keeps_the_old_manifest_and_reports_the_duplicate(
    project, isolate_test_database,
):
    folder = install(project, "ann", "Ann")
    original_manifest = (folder / "manifest.json").read_text(encoding="utf-8")
    edited = "NEW PERSONA THAT THE FAILURE MUST NOT KEEP"
    async with _app_client() as client:
        ann = await _scan_ann(client)
        original_prompt = ann["system_prompt"]

        second = install(project, "ann", "Ann Copy", folder="second")
        saved = await _put_prompt(client, ann["id"], edited)
        body = saved.json()
        detail = body.get("detail") if isinstance(body, dict) else ""
        if not isinstance(detail, str):
            detail = saved.text
        on_disk = (folder / "manifest.json").read_text(encoding="utf-8")
        profiles = (await client.get("/api/voice/profiles")).json()
        ann_after, warning = _profile_named(profiles, "Ann"), profiles.get("catalog_warning")

        shutil.rmtree(second)
        recovered_scan = await client.post("/api/characters/rescan")
        assert recovered_scan.status_code == 200, recovered_scan.text
        recovered = await _listed_ann(client)

    problems = []
    if not 400 <= saved.status_code < 500:
        problems.append(f"status {saved.status_code} body {saved.text}")
    if "的 ID 都是 ann" not in detail:
        problems.append(f"user-visible error is {detail!r}")
    if on_disk != original_manifest:
        problems.append(f"failed save rewrote manifest to {on_disk!r} (db still {ann_after['system_prompt']!r})")
    if ann_after["system_prompt"] != original_prompt:
        problems.append(f"database changed to {ann_after['system_prompt']!r}")
    if not warning:
        problems.append(f"voice list catalog_warning stayed empty after the failed save ({warning!r})")
    elif "的 ID 都是 ann" not in warning:
        problems.append(f"catalog_warning does not name the duplicate ({warning!r})")
    if recovered["system_prompt"] != original_prompt:
        problems.append(
            f"after the duplicate folder is removed, sync stores the failed text {recovered['system_prompt']!r}"
        )
    assert not problems, "\n".join(problems)


async def test_overlapping_persona_saves_keep_manifest_and_database_together(
    project, isolate_test_database, monkeypatch,
):
    first = second = None
    release = asyncio.Event()
    try:
        folder = install(project, "ann", "Ann")
        async with _app_client() as client:
            ann = await _scan_ann(client)

            started = asyncio.Event()
            calls = {"n": 0}
            real_get_db = characters.get_db

            @asynccontextmanager
            async def gating_get_db(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] == 2:
                    started.set()
                    await release.wait()
                async with real_get_db(*args, **kwargs) as conn:
                    yield conn

            monkeypatch.setattr(characters, "get_db", gating_get_db)
            first = asyncio.create_task(_put_prompt(client, ann["id"], "PROMPT-A"))
            await asyncio.wait_for(started.wait(), timeout=10)
            second = asyncio.create_task(_put_prompt(client, ann["id"], "PROMPT-B"))
            await asyncio.wait({second}, timeout=3)
            release.set()
            first_response, second_response = await asyncio.wait_for(asyncio.gather(first, second), timeout=10)

            on_disk = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))["system_prompt"]
            in_db = (await _listed_ann(client))["system_prompt"]
            synced = await client.post("/api/characters/rescan")
            assert synced.status_code == 200, synced.text
            after_sync = (await _listed_ann(client))["system_prompt"]

        assert first_response.status_code == 200, first_response.text
        assert second_response.status_code == 200, second_response.text
        assert on_disk == in_db == after_sync == "PROMPT-B", (
            f"both saves returned success A={first_response.json().get('system_prompt')!r} "
            f"B={second_response.json().get('system_prompt')!r}, but manifest={on_disk!r} "
            f"db={in_db!r}; a later sync makes the chat persona {after_sync!r}"
        )
    finally:
        release.set()
        for task in (first, second):
            if task is not None and not task.done():
                task.cancel()


async def _rescan_and_list(project, monkeypatch):
    from galgame2voice.routers import voice

    manager = CharacterManager(project / "characters")
    for module in (character_manager, characters, voice):
        monkeypatch.setattr(module, "get_character_manager", lambda: manager)
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as client:
        scan = await client.post("/api/characters/rescan")
        listed = await client.get("/api/voice/profiles")
    assert scan.status_code == 200 and listed.status_code == 200
    return scan.json(), listed.json()


async def test_rescan_names_a_rejected_package_and_why(project, isolate_test_database, monkeypatch):
    install(project, "valid_char", "有效角色")
    install(project, "broken_char", "坏掉的角色", folder="broken_folder", seconds=1)

    scan, listed = await _rescan_and_list(project, monkeypatch)

    assert scan["characters"] == ["有效角色"]
    warning = scan["catalog_warning"]
    assert warning.startswith("角色包「broken_folder（坏掉的角色）」不合格：")
    assert "1.00 秒，不在 3 到 10 秒范围内" in warning
    assert listed["catalog_warning"] == warning


async def test_rescan_lists_three_rejected_packages_and_the_total(project, isolate_test_database, monkeypatch):
    for index in range(4):
        install(project, f"short_{index}", f"短音频{index}", seconds=1)

    scan, _listed = await _rescan_and_list(project, monkeypatch)

    warning = scan["catalog_warning"]
    assert [f"short_{index}（" in warning for index in range(4)] == [True, True, True, False]
    assert warning.endswith("另有 1 个角色包不合格（共 4 个）。")


async def test_rescan_and_validation_accept_utf8_bom_manifest_and_system_prompt(
    project, isolate_test_database, monkeypatch,
):
    from galgame2voice.schemas.character_manifest import validate_character_package
    from scripts.tools.character_packager import cmd_install, cmd_pack, cmd_validate

    folder = install(project, "bom_char", "天音")
    manifest_path = folder / "manifest.json"
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_data["system_prompt"] = ""
    manifest_path.write_text(json.dumps(manifest_data, ensure_ascii=False, indent=2), encoding="utf-8-sig")
    prompt_txt_path = folder / "system_prompt.txt"
    prompt_txt_path.write_text("记事本保存的初始人设", encoding="utf-8-sig")

    assert manifest_path.read_bytes().startswith(b"\xef\xbb\xbf")
    assert prompt_txt_path.read_bytes().startswith(b"\xef\xbb\xbf")

    scan, listed = await _rescan_and_list(project, monkeypatch)
    assert scan["characters"] == ["天音"]
    assert scan["catalog_warning"] is None
    assert listed["catalog_warning"] is None
    assert _profile_named(listed, "天音")["system_prompt"] == "记事本保存的初始人设"

    is_valid, errors = validate_character_package(folder)
    assert is_valid is True, errors
    assert errors == []

    out_zip = project / "bom_char.zip"
    install_target = project / "installed_chars"
    assert cmd_validate(folder) == 0
    assert cmd_pack(folder, out_zip) == 0
    assert cmd_install(out_zip, install_target) == 0
    assert (install_target / "天音" / "manifest.json").is_file()


async def test_saving_persona_on_utf8_bom_manifest_succeeds_and_writes_utf8_without_bom(
    project, isolate_test_database,
):
    folder = install(project, "ann", "Ann")
    manifest_path = folder / "manifest.json"
    async with _app_client() as client:
        ann = await _scan_ann(client)

        original_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_path.write_text(json.dumps(original_data, ensure_ascii=False, indent=2), encoding="utf-8-sig")
        assert manifest_path.read_bytes().startswith(b"\xef\xbb\xbf")

        updated_prompt = "记事本保存后通过界面更新的人设"
        saved = await _put_prompt(client, ann["id"], updated_prompt)
        assert saved.status_code == 200, saved.text

        raw_bytes = manifest_path.read_bytes()
        assert not raw_bytes.startswith(b"\xef\xbb\xbf")
        written_data = json.loads(raw_bytes.decode("utf-8"))
        assert written_data == {**original_data, "system_prompt": updated_prompt}

        assert (await _listed_ann(client))["system_prompt"] == updated_prompt

        rescanned = await client.post("/api/characters/rescan")
        assert rescanned.status_code == 200, rescanned.text
        assert rescanned.json()["catalog_warning"] is None
        assert rescanned.json()["characters"] == ["Ann"]


async def test_persona_save_character_scan_does_not_block_other_requests(
    project, isolate_test_database, monkeypatch,
):
    from galgame2voice.services.tts_service import TtsService

    save_task = None
    scan_entered = threading.Event()
    release_scan = threading.Event()
    try:
        ann_folder = install(project, "ann", "Ann")
        async with _app_client() as client:
            ann = await _scan_ann(client)

            install(project, "bella", "Bella")

            real_get_audio_duration = TtsService.get_audio_duration
            events: list[str] = []
            released_while_scanning: list[bool] = []

            def slow_get_audio_duration(path):
                events.append("scan-start")
                scan_entered.set()
                released_while_scanning.append(release_scan.wait(timeout=1.5))
                duration = real_get_audio_duration(path)
                events.append("scan-end")
                return duration

            monkeypatch.setattr(TtsService, "get_audio_duration", staticmethod(slow_get_audio_duration))

            updated_prompt = "Updated persona while other requests stay responsive"
            save_task = asyncio.create_task(_put_prompt(client, ann["id"], updated_prompt))
            assert await asyncio.to_thread(scan_entered.wait, 5.0), "persona save did not enter character scan"

            listed = await client.get("/api/characters")
            assert listed.status_code == 200, listed.text
            events.append("light-request-done")
            release_scan.set()

            save_response = await asyncio.wait_for(save_task, timeout=10.0)
            profiles_after = await client.get("/api/voice/profiles")
            assert profiles_after.status_code == 200, profiles_after.text

        assert events == ["scan-start", "light-request-done", "scan-end"]
        assert released_while_scanning == [True]
        assert [c["name"] for c in listed.json()["characters"] if not c.get("is_builtin")] == ["Ann"]

        assert save_response.status_code == 200, save_response.text
        assert save_response.json() == {
            "character_id": ann["id"],
            "name": "Ann",
            "system_prompt": updated_prompt,
            "length": len(updated_prompt),
            "manifest_path": str(ann_folder / "manifest.json"),
        }
        on_disk = json.loads((ann_folder / "manifest.json").read_text(encoding="utf-8"))["system_prompt"]
        assert on_disk == updated_prompt
        assert _profile_named(profiles_after.json(), "Ann")["system_prompt"] == updated_prompt
        mgr_pkg = characters.get_character_manager().get_character("Ann")
        assert mgr_pkg is not None and mgr_pkg.system_prompt == updated_prompt
    finally:
        release_scan.set()
        if save_task is not None and not save_task.done():
            save_task.cancel()


async def test_rescan_reports_long_folder_with_corrupt_manifest(project, isolate_test_database):
    install(project, "valid_char", "有效角色")
    prefix = "corrupt_character_package_" + "x" * 80
    long_folder = (prefix + "_broken_json_edition")[:120]
    assert len(long_folder) == 120
    corrupt_dir = project / "characters" / long_folder
    corrupt_dir.mkdir(parents=True)
    (corrupt_dir / "manifest.json").write_text("{ invalid json", encoding="utf-8")

    async with _app_client(raise_app_exceptions=True, timeout=5.0) as client:
        async def ok_json(method, url):
            res = await client.request(method, url)
            assert res.status_code == 200, res.text
            return res.json()

        scan = await ok_json("POST", "/api/characters/rescan")
        chars = await ok_json("GET", "/api/characters")
        voices = await ok_json("GET", "/api/voice/profiles")

        assert scan["characters"] == ["有效角色"]
        assert [c["name"] for c in chars["characters"] if not c.get("is_builtin")] == ["有效角色"]
        assert [p["name"] for p in voices["profiles"] if not p.get("is_builtin")] == ["有效角色"]
        warning = scan["catalog_warning"]
        assert warning is not None
        assert warning.startswith(f"角色包「{long_folder}」不合格：manifest.json 不是有效的 JSON（第 1 行附近）")
        assert chars["catalog_warning"] == warning
        assert voices["catalog_warning"] == warning

        second_long_folder = (prefix + "_bad_schema_edition_")[:120]
        assert len(second_long_folder) == 120
        assert second_long_folder[:100] == long_folder[:100]
        second_dir = project / "characters" / second_long_folder
        second_dir.mkdir(parents=True)
        (second_dir / "manifest.json").write_text("{}", encoding="utf-8")

        scan2 = await ok_json("POST", "/api/characters/rescan")
        assert scan2["characters"] == ["有效角色"]
        warning2 = scan2["catalog_warning"]
        assert f"角色包「{long_folder}」不合格：manifest.json 不是有效的 JSON（第 1 行附近）" in warning2
        assert f"角色包「{second_long_folder}」不合格：manifest.json 缺少 id、name" in warning2


def _fail_profile_update(monkeypatch):
    async def fail_update_voice_profile(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("galgame2voice.routers.characters.crud.update_voice_profile", fail_update_voice_profile)


def _assert_manifest_and_cache_restored(manifest_path, original_prompt, *, by_id=False):
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["system_prompt"] == original_prompt
    mgr_pkg = characters.get_character_manager().get_character("ann" if by_id else "Ann")
    assert mgr_pkg is not None
    assert (mgr_pkg.manifest.system_prompt if by_id else mgr_pkg.system_prompt) == original_prompt


async def _assert_persona_unchanged(ann, manifest_path, original_prompt):
    _assert_manifest_and_cache_restored(manifest_path, original_prompt, by_id=True)
    async with characters.get_db() as conn:
        db_prof = await crud.get_voice_profile(conn, ann["id"])
        assert db_prof is not None
        assert db_prof.system_prompt == original_prompt
    async with characters.get_db() as conn:
        await characters.get_character_manager().sync_with_db(conn)
        db_prof_after = await crud.get_voice_profile(conn, ann["id"])
        assert db_prof_after is not None
        assert db_prof_after.system_prompt == original_prompt


@pytest.fixture
async def ann_package(project, isolate_test_database):
    folder = install(project, "ann", "Ann")
    manifest_path = folder / "manifest.json"
    original_prompt = json.loads(manifest_path.read_text(encoding="utf-8"))["system_prompt"]

    async with _app_client() as client:
        ann = await _scan_ann(client)
        yield client, ann, manifest_path, original_prompt


async def test_update_persona_db_failure_restores_manifest_and_cache(ann_package, monkeypatch):
    client, ann, manifest_path, original_prompt = ann_package

    _fail_profile_update(monkeypatch)
    response = await _put_prompt(client, ann["id"], "新的人设内容：保存时写库失败应当回滚")
    assert response.status_code == 500, response.text
    detail = response.json()["detail"]
    assert "人设保存到数据库失败" in detail
    assert "已回滚角色包修改" not in detail
    assert "database is locked" in detail
    _assert_manifest_and_cache_restored(manifest_path, original_prompt)

    monkeypatch.undo()
    assert (await _listed_ann(client))["system_prompt"] == original_prompt
    assert (await client.post("/api/characters/rescan")).status_code == 200
    assert (await _listed_ann(client))["system_prompt"] == original_prompt


async def test_update_persona_db_not_found_restores_manifest(ann_package, monkeypatch):
    client, ann, manifest_path, original_prompt = ann_package

    async def return_none_update_voice_profile(*args, **kwargs):
        return None

    monkeypatch.setattr("galgame2voice.routers.characters.crud.update_voice_profile", return_none_update_voice_profile)
    response = await _put_prompt(client, ann["id"], "新的人设内容：更新返回None应当回滚")
    assert response.status_code == 404, response.text
    assert response.json()["detail"] == f"Character with ID {ann['id']} not found"
    _assert_manifest_and_cache_restored(manifest_path, original_prompt)


async def test_update_persona_disk_full_keeps_original_error_when_rollback_also_fails(ann_package, monkeypatch):
    client, ann, manifest_path, original_prompt = ann_package
    original_bytes = manifest_path.read_bytes()
    real_write_text = Path.write_text
    real_write_bytes = Path.write_bytes

    def full_disk_for_tmp(real):
        def write(self, *args, **kwargs):
            if self.name == "manifest.json.tmp":
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(self, *args, **kwargs)
        return write

    monkeypatch.setattr(Path, "write_text", full_disk_for_tmp(real_write_text))
    monkeypatch.setattr(Path, "write_bytes", full_disk_for_tmp(real_write_bytes))
    response = await _put_prompt(client, ann["id"], "新的人设内容：磁盘已满")
    assert response.status_code == 500, response.text
    detail = response.json()["detail"]
    assert "写入角色 manifest.json 失败" in detail
    assert "磁盘空间不足" in detail
    assert manifest_path.read_bytes() == original_bytes


async def test_update_persona_db_failure_standalone_profile(project, isolate_test_database, monkeypatch):
    async with _app_client() as client:
        async with characters.get_db() as conn:
            created = await profile(conn, "CustomStandalone", system_prompt="Old Standalone Persona")
        _fail_profile_update(monkeypatch)
        response = await _put_prompt(client, created.id, "New Standalone Persona")
        assert response.status_code == 500, response.text
        assert "人设保存到数据库失败" in response.json()["detail"]
        assert "已回滚角色包修改" not in response.json()["detail"]


async def test_update_persona_cancel_at_discover_characters_restores_manifest_and_cache(ann_package, monkeypatch):
    _client, ann, manifest_path, original_prompt = ann_package
    mgr = characters.get_character_manager()
    orig_discover = mgr.discover_characters
    cancelled_once = False

    def cancel_first_discover(*args, **kwargs):
        nonlocal cancelled_once
        if not cancelled_once:
            cancelled_once = True
            raise asyncio.CancelledError()
        return orig_discover(*args, **kwargs)

    monkeypatch.setattr(mgr, "discover_characters", cancel_first_discover)

    with pytest.raises(asyncio.CancelledError):
        await characters.update_character_system_prompt(
            ann["id"],
            characters.SystemPromptUpdate(system_prompt="取消的人设草稿：在刷新内存角色目录时被取消"),
        )
    await _assert_persona_unchanged(ann, manifest_path, original_prompt)


async def test_update_persona_task_cancel_restores_manifest_and_cache(ann_package, monkeypatch):
    _client, ann, manifest_path, original_prompt = ann_package
    started_update = asyncio.Event()
    orig_update = crud.update_voice_profile

    async def slow_update_voice_profile(*args, **kwargs):
        started_update.set()
        await asyncio.sleep(10)
        return await orig_update(*args, **kwargs)

    monkeypatch.setattr("galgame2voice.routers.characters.crud.update_voice_profile", slow_update_voice_profile)
    task = asyncio.create_task(
        characters.update_character_system_prompt(
            ann["id"],
            characters.SystemPromptUpdate(system_prompt="取消的人设草稿：在慢速写库时被Task取消"),
        )
    )

    await started_update.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _assert_persona_unchanged(ann, manifest_path, original_prompt)


def test_resolve_audio_path_does_not_call_authorized_roots_for_relative_paths(project, monkeypatch):
    package_dir = install(project, "ann", "Ann")
    _write_wav(package_dir / "happy.wav", frame=b"\x02\x00", seconds=5)
    manifest_file = package_dir / "manifest.json"
    manifest_data = json.loads(manifest_file.read_text(encoding="utf-8"))
    manifest_data["emotions"]["happy"] = {"audio": "happy.wav", "text": "Happy Ann", "lang": "ja"}
    manifest_file.write_text(json.dumps(manifest_data), encoding="utf-8")

    from galgame2voice.services import character_package

    root_calls = 0
    orig_get_authorized_roots = character_package.get_authorized_roots

    def spy_get_authorized_roots(*args, **kwargs):
        nonlocal root_calls
        root_calls += 1
        return orig_get_authorized_roots(*args, **kwargs)

    monkeypatch.setattr(character_package, "get_authorized_roots", spy_get_authorized_roots)

    try:
        manager = CharacterManager(project / "characters")
        discovered = manager.discover_characters()
        assert len(discovered) == 1
        ann_pkg = discovered[0]
        assert ann_pkg.id == "ann"
        assert root_calls == 0

        rel_resolved = ann_pkg.resolve_audio_path("gentle.wav")
        assert rel_resolved is not None
        assert rel_resolved.name == "gentle.wav"
        assert root_calls == 0

        abs_path = (package_dir / "gentle.wav").resolve()
        abs_resolved = ann_pkg.resolve_audio_path(str(abs_path))
        assert abs_resolved == abs_path
        assert root_calls == 1

        non_existent = package_dir / "nonexistent.wav"
        assert ann_pkg.resolve_audio_path(str(non_existent)) is None
        assert root_calls == 1

        outside_dir = project.parent / "outside_unauthorized"
        outside_dir.mkdir(parents=True, exist_ok=True)
        outside_audio = outside_dir / "outside.wav"
        _write_wav(outside_audio, frame=b"\x03\x00", seconds=4)

        assert ann_pkg.resolve_audio_path(str(outside_audio)) is None
        assert root_calls == 2
    finally:
        CharacterManager.reset_instance()
