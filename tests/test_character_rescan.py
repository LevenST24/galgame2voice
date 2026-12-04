"""Hot character discovery keeps a complete catalog available to readers."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading
from unittest.mock import patch
import wave

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import CharacterAffectionUpdate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.services import character_manager, character_package
from galgame2voice.services.character_manager import CharacterManager, CharacterManifest, CharacterPackage
from galgame2voice.services.voice_resolver import get_voice_resolver


def _manager(tmp_path, monkeypatch):
    root = tmp_path / "characters"
    root.mkdir()
    for name in ("alpha", "beta"):
        folder = root / name
        folder.mkdir()
        (folder / "manifest.json").write_text("{}", encoding="utf-8")
    manager = CharacterManager(root)

    def load(folder, manifest_path):
        return CharacterPackage(folder, CharacterManifest(id=folder.name, name=folder.name))

    monkeypatch.setattr(manager, "_load_and_validate_package", load)
    manager.discover_characters()
    return manager, load


def test_hot_scan_keeps_old_portrait_and_aliases_until_complete(tmp_path, monkeypatch):
    manager, load = _manager(tmp_path, monkeypatch)
    original = manager.get_character("beta")
    entered, release = threading.Event(), threading.Event()

    def paused_load(folder, manifest_path):
        if folder.name == "beta":
            entered.set()
            assert release.wait(5), "test did not release the scan"
        package = load(folder, manifest_path)
        package.manifest.name = f"new {folder.name}"
        return package

    monkeypatch.setattr(manager, "_load_and_validate_package", paused_load)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(manager.discover_characters)
        try:
            assert entered.wait(5), "scan never reached beta"
            assert manager.get_character("beta") is original
            assert {p.name for p in manager.get_available_characters()} == {"alpha", "beta"}
        finally:
            release.set()
        pending.result(timeout=5)
    assert manager.get_character("new beta").name == "new beta"
    assert {p.name for p in manager.get_available_characters()} == {"new alpha", "new beta"}


def test_failed_scan_preserves_previous_catalog(tmp_path, monkeypatch):
    manager, load = _manager(tmp_path, monkeypatch)
    original = manager.get_character("beta")

    def failed_load(folder, manifest_path):
        if folder.name == "beta":
            raise OSError("temporary read failure")
        return load(folder, manifest_path)

    monkeypatch.setattr(manager, "_load_and_validate_package", failed_load)
    with pytest.raises(OSError, match="temporary read failure"):
        manager.discover_characters()
    assert manager.get_character("beta") is original
    assert {p.name for p in manager.get_available_characters()} == {"alpha", "beta"}


def test_empty_install_does_not_scan_again_on_every_lookup(tmp_path, monkeypatch):
    manager = CharacterManager(tmp_path / "no-characters")
    discover = manager.discover_characters
    calls = 0

    def counted():
        nonlocal calls
        calls += 1
        return discover()

    monkeypatch.setattr(manager, "discover_characters", counted)
    assert manager.get_character("missing") is None
    assert manager.get_default_character() is None
    assert manager.get_available_characters() == []
    assert calls == 1


async def test_rescans_serialize_scan_and_db_sync_per_app(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    events = []

    class Manager:
        catalog_warning = None

        def discover_characters(self):
            events.append("scan")
            return []

        async def sync_with_db(self, conn):
            events.append("sync-start")
            if events.count("sync-start") == 1:
                entered.set()
                await release.wait()
            events.append("sync-end")
            return 0

    monkeypatch.setattr("galgame2voice.routers.characters.get_character_manager", lambda: Manager())
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        first = asyncio.create_task(client.post("/api/characters/rescan"))
        await asyncio.wait_for(entered.wait(), timeout=5)
        second = asyncio.create_task(client.post("/api/characters/rescan"))
        try:
            await asyncio.sleep(0.02)
            assert events == ["scan", "sync-start"]
        finally:
            release.set()
            results = await asyncio.wait_for(asyncio.gather(first, second), timeout=5)
    assert [r.status_code for r in results] == [200, 200]
    assert events == ["scan", "sync-start", "sync-end", "scan", "sync-start", "sync-end"]


def _write_wav(path: Path, frame: bytes = b"\x01\x00", rate: int = 8000, seconds: int = 4) -> None:
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(rate)
        audio.writeframes(frame * rate * seconds)


def _install_package(characters_dir: Path, package_id: str, name: str, aliases: list[str] | None = None) -> Path:
    pkg = characters_dir / package_id
    pkg.mkdir(parents=True, exist_ok=True)
    _write_wav(pkg / "gentle.wav")
    (pkg / "gpt.ckpt").write_bytes(b"x" * 5000)
    (pkg / "sovits.pth").write_bytes(b"x" * 5000)
    manifest = {
        "id": package_id,
        "name": name,
        "aliases": aliases or [],
        "gpt_weights": "gpt.ckpt",
        "sovits_weights": "sovits.pth",
        "system_prompt": f"Persona for {name}",
        "emotions": {"gentle": {"audio": "gentle.wav", "text": name, "lang": "ja"}},
    }
    (pkg / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return pkg


def _rename(pkg_dir, name, **extra):
    manifest = pkg_dir / "manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data.update(name=name, **extra)
    manifest.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    CharacterManager.reset_instance()
    return tmp_path


def _client():
    return AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080")


async def _rescan(client):
    res = await client.post("/api/characters/rescan")
    assert res.status_code == 200
    return res


async def _listed(client) -> list[tuple[int, str]]:
    body = (await client.get("/api/characters")).json()
    assert body["total"] == len(body["characters"])
    return [(c["id"], c["name"]) for c in body["characters"]]


async def test_rescan_package_rename_with_alias_updates_profile_and_preserves_associations(project):
    pkg_dir = _install_package(project / "characters", "char_01", "夏目", aliases=[])
    await init_db()
    async with _client() as client:
        assert (await _rescan(client)).json()["characters"] == ["夏目"]
        [(original_id, name)] = await _listed(client)
        assert name == "夏目"

        session_res = await client.post(
            "/api/chat/sessions", json={"id": "s_natsume", "title": "夏目的对话", "voice_profile_id": original_id},
        )
        assert session_res.status_code == 200
        async with get_db() as conn:
            await crud.get_or_create_character_affection(conn, "default_user", original_id)
            await crud.update_character_affection(
                conn, "default_user", original_id, CharacterAffectionUpdate(affection_score=42)
            )
            await conn.commit()

        resolver = get_voice_resolver()

        async def assert_resolves(query, name):
            ctx = await resolver.resolve_context(character_name=query)
            assert ctx is not None
            assert (ctx.name, ctx.profile_id) == (name, original_id)

        await assert_resolves("夏目", "夏目")  # primes the resolver cache with the original name

        _rename(pkg_dir, "四季夏目", aliases=["夏目"])
        assert (await _rescan(client)).json()["characters"] == ["四季夏目"]
        assert await _listed(client) == [(original_id, "四季夏目")]
        await assert_resolves("四季夏目", "四季夏目")
        await assert_resolves("夏目", "四季夏目")

        _rename(pkg_dir, "四季夏目", aliases=[])
        await _rescan(client)
        await assert_resolves("四季夏目", "四季夏目")
        assert await _listed(client) == [(original_id, "四季夏目")]

        sessions = (await client.get("/api/chat/sessions")).json()["sessions"]
        saved_sess = next((s for s in sessions if s["id"] == "s_natsume"), None)
        assert saved_sess is not None
        assert saved_sess["voice_profile_id"] == original_id
        async with get_db() as conn:
            aff = await crud.get_character_affection(conn, "default_user", original_id)
            assert aff is not None
            assert aff.affection_score == 42
            assert aff.affection_level == 3


async def test_rename_without_alias_keeps_the_voice_row(project):
    """A manifest rename (same folder, no alias for the old name) keeps the voice row and its associations."""
    pkg_dir = _install_package(project / "characters", "char_01", "夏目")
    await init_db()
    async with _client() as client:
        await _rescan(client)
        [(before_id, _)] = await _listed(client)
        session = await client.post("/api/chat/sessions", json={"id": "s1", "title": "t", "voice_profile_id": before_id})
        assert session.status_code == 200
        _rename(pkg_dir, "四季夏目")
        await _rescan(client)
        assert await _listed(client) == [(before_id, "四季夏目")]
        await _rescan(client)  # A second rescan changes nothing.
        assert await _listed(client) == [(before_id, "四季夏目")]


async def _rescan_profiles(client):
    await _rescan(client)
    return {p["id"]: p for p in (await client.get("/api/voice/profiles")).json()["profiles"]}


async def test_deleted_package_voice_does_not_hijack_custom_voice_reusing_audio(project):
    pkg_dir = _install_package(project / "characters", "char_01", "夏目")
    await init_db()
    async with _client() as client:
        before_id = next(iter(await _rescan_profiles(client)))
        created = await client.post("/api/voice/profiles", json={
            "name": "夏目（自制）", "gpt_weights_path": str(pkg_dir / "gpt.ckpt"), "sovits_weights_path": str(pkg_dir / "sovits.pth"),
            "ref_audio_path": str(pkg_dir / "gentle.wav"), "system_prompt": "我的自定义人设"})
        assert created.status_code == 201 and (await client.delete(f"/api/voice/profiles/{before_id}")).status_code == 409
        # An earlier version deleted only the row here; the rescan rebuilds it beside the custom voice.
        async with get_db() as conn:
            assert await crud.delete_voice_profile(conn, before_id)
        profiles, cid = await _rescan_profiles(client), created.json()["id"]
        assert (profiles[cid]["name"], profiles[cid]["system_prompt"]) == ("夏目（自制）", "我的自定义人设")
        assert any(p["id"] != cid and p["name"] == "夏目" for p in profiles.values())


async def test_different_package_id_in_same_folder_does_not_take_over_old_row(project):
    pkg_dir = _install_package(project / "characters", "char_01", "夏目")
    await init_db()
    async with _client() as client:
        before_id = next(iter(await _rescan_profiles(client)))
        _rename(pkg_dir, "栞那", id="char_02", system_prompt="Persona for 栞那")
        profiles = await _rescan_profiles(client)
        assert (profiles[before_id]["name"], profiles[before_id]["system_prompt"]) == ("夏目", "Persona for 夏目")
        assert any(p["id"] != before_id and p["name"] == "栞那" for p in profiles.values())


async def test_conflicting_name_row_is_not_claimed_by_package_id_fallback(project):
    alice_dir = _install_package(project / "characters", "alice", "shared")
    await init_db()
    async with _client() as client:
        before_id = next(iter(await _rescan_profiles(client)))
        _rename(alice_dir, "Alice", aliases=["shared"])
        _install_package(project / "characters", "bella", "Bella", aliases=["shared"])
        profiles = await _rescan_profiles(client)
        assert profiles[before_id]["name"] == "shared"
        assert {"shared", "Alice", "Bella"} <= {p["name"] for p in profiles.values()}


def test_audio_probe_cache_skips_unchanged_file_and_reprobes_changed_one(tmp_path, monkeypatch):
    monkeypatch.setattr(character_package, "_AUDIO_PROBE_CACHE", {})
    monkeypatch.setattr(character_manager, "_AUDIO_PROBE_CACHE", character_package._AUDIO_PROBE_CACHE)
    audio = tmp_path / "ref.wav"
    _write_wav(audio, rate=32000)
    first = CharacterManager._probe_audio_file(audio, audio)
    assert first[0] is not None and first[2] is None
    assert len(character_package._AUDIO_PROBE_CACHE) == 1

    with patch("galgame2voice.services.tts_service.TtsService.get_audio_duration") as mock_probe:
        assert CharacterManager._probe_audio_file(audio, audio) == first
        mock_probe.assert_not_called()

    _write_wav(audio, frame=b"\x02\x00", rate=32000, seconds=5)  # a new size is probed again
    with patch("galgame2voice.services.tts_service.TtsService.get_audio_duration", return_value=5.0) as mock_probe:
        second = CharacterManager._probe_audio_file(audio, audio)
        mock_probe.assert_called_once()
    assert second[0] != first[0]
    assert second[1] == 5.0
