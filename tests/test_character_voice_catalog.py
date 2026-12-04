"""Regression tests for unified CharacterVoiceCatalog state invariants."""

from __future__ import annotations

import asyncio
import errno
import json
from pathlib import Path
import sqlite3
from unittest.mock import AsyncMock
import wave

import httpx
from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.routers import characters
from galgame2voice.services import tts_scheduler, voice_manager as voice_manager_mod
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.voice_manager import WARMUP_PROBE_TEXT, VoiceManager, set_voice_manager


def _write_wav(path: Path, seconds: int = 4) -> None:
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\x01\x00" * 8000 * seconds)


def _install_character_package(root: Path, package_id: str, name: str, seconds: int = 4) -> Path:
    package = root / "characters" / package_id
    package.mkdir(parents=True, exist_ok=True)
    _write_wav(package / "gentle.wav", seconds)
    (package / "gpt.ckpt").write_bytes(b"x" * 5000)
    (package / "sovits.pth").write_bytes(b"x" * 5000)
    (package / "manifest.json").write_text(json.dumps({
        "id": package_id,
        "name": name,
        "aliases": [],
        "gpt_weights": "gpt.ckpt",
        "sovits_weights": "sovits.pth",
        "system_prompt": f"Initial persona for {name}",
        "emotions": {"gentle": {"audio": "gentle.wav", "text": name, "lang": "ja"}},
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return package


def _create_dummy_voice_assets(root: Path, slug: str) -> tuple[str, str, str]:
    asset_dir = root / "characters" / f"assets_{slug}"
    asset_dir.mkdir(parents=True, exist_ok=True)
    gpt_path, sovits_path, wav_path = (asset_dir / f"{slug}{ext}" for ext in (".ckpt", ".pth", ".wav"))
    gpt_path.write_bytes(b"g" * 128)
    sovits_path.write_bytes(b"s" * 128)
    _write_wav(wav_path)
    return str(gpt_path), str(sovits_path), str(wav_path)


async def _init_isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, db_path: str) -> None:
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    await init_db(db_path)


def _app_http() -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=create_app(), raise_app_exceptions=False),
        base_url="http://127.0.0.1:8080",
        timeout=15.0,
    )


async def _create_voice_profile(http: AsyncClient, name: str, assets: tuple[str, str, str], prompt_text: str, *,
                                is_default: bool = False):
    gpt_path, sovits_path, wav_path = assets
    payload = {
        "name": name,
        "gpt_weights_path": gpt_path,
        "sovits_weights_path": sovits_path,
        "ref_audio_path": wav_path,
        "prompt_text": prompt_text,
        "prompt_lang": "ja",
    }
    if is_default:
        payload["is_default"] = True
    return await http.post("/api/voice/profiles", json=payload)


async def _created_id(http: AsyncClient, *args, **kwargs) -> int:
    res = await _create_voice_profile(http, *args, **kwargs)
    assert res.status_code == 201, res.text
    return res.json()["id"]


def _tts_calls(server) -> list:
    return [c for c in server.call_history if c["endpoint"] == "/tts"]


async def test_delete_voice_profile_during_warmup_cancels_probe_and_never_resurrects_active_profile(
    tmp_path, isolate_test_database, mock_gpt_sovits, monkeypatch,
):
    await _init_isolated_env(monkeypatch, tmp_path, isolate_test_database)
    scheduler = tts_scheduler.TtsScheduler()
    monkeypatch.setattr(tts_scheduler, "get_tts_scheduler", lambda: scheduler)

    sovits_client = GptSovitsClient(server=mock_gpt_sovits)
    manager = VoiceManager(sovits_client, db_path=isolate_test_database)
    monkeypatch.setattr(manager, "_check_switch_memory_guard", lambda force: None)
    monkeypatch.setattr(voice_manager_mod, "release_system_memory", lambda: None)
    monkeypatch.setattr(voice_manager_mod, "_global_voice_manager", manager)
    monkeypatch.setattr(sovits_client, "check_health", AsyncMock(return_value={"connected": True}))
    assets_fb, assets_p1, assets_p2 = (
        _create_dummy_voice_assets(tmp_path, slug) for slug in ("fallback", "target_p1", "target_p2")
    )

    try:
        async with _app_http() as http:
            await _created_id(http, "FallbackDefault", assets_fb, "fallback", is_default=True)
            p1_id = await _created_id(http, "WarmupTargetP1", assets_p1, "target p1")

            # Phase A: Warm-up is actively loading p1 weights inside prepare_and_probe -> switch_voice_profile.
            async with get_db(isolate_test_database) as conn:
                assert await crud.set_active_voice_profile(conn, p1_id)
            manager.active_profile = None
            mock_gpt_sovits.call_history.clear()

            load_entered = asyncio.Event()
            load_release = asyncio.Event()
            orig_handle_request = mock_gpt_sovits.handle_request

            async def gated_load_handle(method: str, path: str, json_data=None, params=None) -> httpx.Response:
                if path == "/set_gpt_weights" and not load_entered.is_set():
                    load_entered.set()
                    await load_release.wait()
                return await orig_handle_request(method, path, json_data=json_data, params=params)

            monkeypatch.setattr(mock_gpt_sovits, "handle_request", gated_load_handle)

            warmup_load_task = manager._spawn_background(manager.warmup_current_profile())
            await asyncio.wait_for(load_entered.wait(), timeout=5.0)

            del_during_load = await http.delete(f"/api/voice/profiles/{p1_id}")
            load_release.set()
            await asyncio.wait_for(warmup_load_task, timeout=5.0)

            if del_during_load.status_code != 409:
                tts_probes = [c for c in _tts_calls(mock_gpt_sovits) if c["payload"].get("text") == WARMUP_PROBE_TEXT]
                pytest.fail(
                    f"DELETE while warm-up was loading weights returned {del_during_load.status_code} (expected 409); "
                    f"after load finished: active_profile={getattr(manager.active_profile, 'id', None)}, "
                    f"probe_tts_calls={len(tts_probes)}"
                )

            monkeypatch.setattr(mock_gpt_sovits, "handle_request", orig_handle_request)

            # Phase B: DELETE while the switch's background warm-up waits in its health check returns 200,
            # cancels the warm-up, clears active_profile and never runs the probe synthesis.
            health_entered = asyncio.Event()
            health_release = asyncio.Event()

            async def gated_health() -> dict[str, bool]:
                health_entered.set()
                await health_release.wait()
                return {"connected": True}

            monkeypatch.setattr(sovits_client, "check_health", gated_health)
            manager.active_profile = None
            mock_gpt_sovits.call_history.clear()

            switch_res = await http.post("/api/voice/switch", json={"profile_id": p1_id})
            assert switch_res.status_code == 200, switch_res.text
            await asyncio.wait_for(health_entered.wait(), timeout=5.0)

            mock_gpt_sovits.call_history.clear()
            del_res = await http.delete(f"/api/voice/profiles/{p1_id}")
            assert del_res.status_code == 200, del_res.text

            health_release.set()
            if manager._bg_tasks:
                await asyncio.wait_for(asyncio.gather(*list(manager._bg_tasks), return_exceptions=True), timeout=5.0)

            assert manager.active_profile is None
            assert _tts_calls(mock_gpt_sovits) == []

            # Phase C: if the DB row vanishes mid-load inside prepare_and_probe, post-load verification
            # clears active_profile and skips synthesize(WARMUP_PROBE_TEXT).
            monkeypatch.setattr(sovits_client, "check_health", AsyncMock(return_value={"connected": True}))
            p2_id = await _created_id(http, "WarmupTargetP2", assets_p2, "target p2")
            async with get_db(isolate_test_database) as conn:
                assert await crud.set_active_voice_profile(conn, p2_id)
            manager.active_profile = None
            mock_gpt_sovits.call_history.clear()

            mid_entered = asyncio.Event()
            mid_release = asyncio.Event()

            async def gated_sovits_handle(method: str, path: str, json_data=None, params=None) -> httpx.Response:
                if path == "/set_sovits_weights" and not mid_entered.is_set():
                    mid_entered.set()
                    await mid_release.wait()
                return await orig_handle_request(method, path, json_data=json_data, params=params)

            monkeypatch.setattr(mock_gpt_sovits, "handle_request", gated_sovits_handle)
            mid_task = asyncio.create_task(manager.warmup_current_profile())
            await asyncio.wait_for(mid_entered.wait(), timeout=5.0)
            async with get_db(isolate_test_database) as conn:
                assert await crud.delete_voice_profile(conn, p2_id)
            mid_release.set()

            assert await asyncio.wait_for(mid_task, timeout=5.0) is False
            assert manager.active_profile is None
            assert _tts_calls(mock_gpt_sovits) == []
    finally:
        await manager.aclose()
        await sovits_client.aclose()


async def test_delete_voice_profile_unbinds_session_settings_json_voice_profile_id(
    tmp_path, isolate_test_database, monkeypatch,
):
    await _init_isolated_env(monkeypatch, tmp_path, isolate_test_database)
    async with _app_http() as http:
        p1_id = await _created_id(http, "SessionVoiceOne", _create_dummy_voice_assets(tmp_path, "sess_p1"), "p1")
        p2_id = await _created_id(http, "SessionVoiceTwo", _create_dummy_voice_assets(tmp_path, "sess_p2"), "p2")
        for sid, title, pid, volume in (("s1", "Bound to P1", p1_id, 0.5), ("s2", "Bound to P2", p2_id, 0.8)):
            res = await http.post("/api/chat/sessions", json={
                "id": sid, "title": title, "voice_profile_id": pid,
                "settings": {"voiceProfileId": pid, "advBgmVolume": volume},
            })
            assert res.status_code == 200, res.text

        del_res = await http.delete(f"/api/voice/profiles/{p1_id}")
        assert del_res.status_code == 200, del_res.text

        async with get_db(isolate_test_database) as conn:
            s1_db = await crud.get_session(conn, "s1")
            s2_db = await crud.get_session(conn, "s2")

        assert s1_db is not None
        assert s1_db.voice_profile_id is None
        assert s1_db.settings_json is not None
        s1_settings = json.loads(s1_db.settings_json)
        assert s1_settings.get("voiceProfileId") is None
        assert s1_settings.get("advBgmVolume") == 0.5

        assert s2_db is not None
        assert s2_db.voice_profile_id == p2_id
        assert json.loads(s2_db.settings_json or "{}") == {"voiceProfileId": p2_id, "advBgmVolume": 0.8}

        listed_res = await http.get("/api/chat/sessions")
        assert listed_res.status_code == 200, listed_res.text
        by_id = {item["id"]: item for item in listed_res.json()["sessions"]}
        assert by_id["s1"]["voice_profile_id"] is None
        assert by_id["s1"]["settings"].get("voiceProfileId") is None
        assert by_id["s1"]["settings"].get("advBgmVolume") == 0.5
        assert by_id["s2"]["voice_profile_id"] == p2_id
        assert by_id["s2"]["settings"].get("voiceProfileId") == p2_id


async def test_update_persona_never_exposes_dirty_manifest_on_disk_during_or_after_db_failure(
    tmp_path, isolate_test_database, monkeypatch,
):
    await _init_isolated_env(monkeypatch, tmp_path, isolate_test_database)
    CharacterManager.reset_instance()
    try:
        pkg_dir = _install_character_package(tmp_path, "ann", "Ann")
        manifest_path = pkg_dir / "manifest.json"
        original_bytes = manifest_path.read_bytes()
        original_prompt = json.loads(original_bytes.decode("utf-8"))["system_prompt"]

        async with _app_http() as http:
            scan_res = await http.post("/api/characters/rescan")
            assert scan_res.status_code == 200, scan_res.text
            profiles = (await http.get("/api/voice/profiles")).json()["profiles"]
            ann = next(row for row in profiles if row["name"] == "Ann")

            observed_during_db_write: dict[str, object] = {}
            real_write_bytes = Path.write_bytes
            real_write_text = Path.write_text

            def readonly(real):
                def write(self: Path, *args, **kwargs):
                    if self.parent == pkg_dir:
                        raise OSError(errno.ENOSPC, "No space left on device")
                    return real(self, *args, **kwargs)
                return write

            async def fail_update_and_inspect(*args, **kwargs):
                observed_during_db_write["manifest_bytes"] = manifest_path.read_bytes()
                mgr_pkg = characters.get_character_manager().get_character("Ann")
                observed_during_db_write["cached_prompt"] = mgr_pkg.system_prompt if mgr_pkg is not None else None
                # The disk becomes full, so no post-failure rollback write can succeed.
                monkeypatch.setattr(Path, "write_bytes", readonly(real_write_bytes))
                monkeypatch.setattr(Path, "write_text", readonly(real_write_text))
                raise sqlite3.OperationalError("database or disk is full")

            monkeypatch.setattr("galgame2voice.routers.characters.crud.update_voice_profile", fail_update_and_inspect)
            res = await http.put(
                f"/api/characters/{ann['id']}/system-prompt",
                json={"system_prompt": "未提交的人设草稿：写库前及写库失败后都不应出现在正式 manifest.json"},
            )

            assert res.status_code == 500, res.text
            assert observed_during_db_write["manifest_bytes"] == original_bytes
            assert observed_during_db_write["cached_prompt"] == original_prompt
            assert manifest_path.read_bytes() == original_bytes
            mgr_after = characters.get_character_manager().get_character("Ann")
            assert mgr_after is not None
            assert mgr_after.system_prompt == original_prompt
            assert not manifest_path.with_name("manifest.json.tmp").exists()
    finally:
        CharacterManager.reset_instance()


@pytest.fixture
async def temp_db_path(isolate_test_database):
    """REST routes and their manager must use the same initialized database."""
    await init_db(isolate_test_database)
    return isolate_test_database


def _voice_payload(name: str, *, is_default: bool = False) -> dict:
    return {
        "name": name,
        "gpt_weights_path": f"weights/{name}.ckpt",
        "sovits_weights_path": f"weights/{name}.pth",
        "refer_audio_path": f"ref/{name}.wav",
        "refer_text": "テスト音声です",
        "is_default": is_default,
    }


async def _saved_active_voice_id() -> int | None:
    async with get_db() as conn:
        cursor = await conn.execute("SELECT active_voice_profile_id FROM settings WHERE id = 1;")
        row = await cursor.fetchone()
    return None if row is None else row[0]


async def _three_voices(client: AsyncClient) -> tuple[int, int, int]:
    """Default role, the voice already in use, and the voice about to be loaded."""
    created = []
    for name, is_default in (("default-role", True), ("in-use", False), ("just-created", False)):
        response = await client.post("/api/voice/profiles", json=_voice_payload(name, is_default=is_default))
        assert response.status_code == 201, response.text
        created.append(response.json()["id"])
    return created[0], created[1], created[2]


def _install_manager(server, db_path) -> VoiceManager:
    manager = VoiceManager(gpt_sovits_client_or_server=server, db_path=db_path)
    set_voice_manager(manager)
    return manager


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080")


async def _await_held(pending, release):
    release.set()
    if not pending.done():
        await asyncio.wait_for(pending, 5)


SWITCH_ENDPOINTS = pytest.mark.parametrize(
    "endpoint,field",
    [("/api/voice/switch", "profile_id"), ("/api/characters/switch", "character_id")],
)


def _hold_target_weight_load(server, target_name: str):
    """Pause the stand-in engine on the target voice's weight load."""
    started, release = asyncio.Event(), asyncio.Event()
    original = server.handle_request

    async def handle_request(method, path, json_data=None, params=None):
        weights = (params or json_data or {}).get("weights_path", "")
        if path == "/set_gpt_weights" and target_name in str(weights):
            started.set()
            await release.wait()
        return await original(method, path, json_data=json_data, params=params)

    server.handle_request = handle_request
    return started, release


async def test_voice_switch_concurrent_deletion_returns_404_under_lock(
    temp_db_path, mock_gpt_sovits, sample_voice_profile
):
    """A switch queued on switch_lock while its profile is deleted detects the deletion under the lock."""
    manager = _install_manager(mock_gpt_sovits, temp_db_path)
    async with _client() as client:
        p_id = (await client.post("/api/voice/profiles", json=sample_voice_profile)).json()["id"]
        async with manager.switch_lock:
            async with get_db() as conn:
                await crud.delete_voice_profile(conn, p_id)
            switch_task = asyncio.create_task(client.post("/api/voice/switch", json={"profile_id": p_id}))
            await asyncio.sleep(0.05)
        res = await switch_task
        assert res.status_code == 404
        assert "not found" in res.json()["detail"].lower()


@SWITCH_ENDPOINTS
async def test_deleting_a_voice_while_it_is_loading_returns_conflict_and_keeps_it(
    temp_db_path, mock_gpt_sovits, endpoint, field,
):
    """A delete during model load is refused immediately; the voice row stays."""
    manager = _install_manager(mock_gpt_sovits, temp_db_path)
    started, release = _hold_target_weight_load(mock_gpt_sovits, "just-created")
    async with _client() as client:
        _default_id, in_use, target = await _three_voices(client)
        enabled = await client.post(endpoint, json={field: in_use})
        assert enabled.status_code == 200, enabled.text
        assert manager.client.active_profile.id == in_use

        pending = asyncio.create_task(client.post(endpoint, json={field: target}))
        try:
            await asyncio.wait_for(started.wait(), 2)
            deleted = await asyncio.wait_for(client.delete(f"/api/voice/profiles/{target}"), 2)
            assert not pending.done()
            assert deleted.status_code == 409, deleted.text
            assert "正在加载" in deleted.json()["detail"]
            still_there = await client.get(f"/api/voice/profiles/{target}")
            assert still_there.status_code == 200, still_there.text
            listed = await client.get("/api/voice/profiles")
            assert listed.json()["active_profile_id"] == in_use
            release.set()
            result = await asyncio.wait_for(pending, 5)
        finally:
            await _await_held(pending, release)
        assert result.status_code == 200, result.text
        assert manager.client.active_profile.id == target
        assert (await client.get("/api/voice/profiles")).json()["active_profile_id"] == target


@SWITCH_ENDPOINTS
async def test_voice_removed_during_load_is_not_committed_as_the_enabled_voice(
    temp_db_path, mock_gpt_sovits, endpoint, field,
):
    """A row deleted under the load, bypassing the delete API, must not become current."""
    manager = _install_manager(mock_gpt_sovits, temp_db_path)
    started, release = _hold_target_weight_load(mock_gpt_sovits, "just-created")
    async with _client() as client:
        default_id, in_use, target = await _three_voices(client)
        enabled = await client.post(endpoint, json={field: in_use})
        assert enabled.status_code == 200, enabled.text

        pending = asyncio.create_task(client.post(endpoint, json={field: target}))
        try:
            await asyncio.wait_for(started.wait(), 2)
            async with get_db() as conn:
                assert await crud.delete_voice_profile(conn, target)
            release.set()
            result = await asyncio.wait_for(pending, 5)
        finally:
            await _await_held(pending, release)
        assert result.status_code == 404, result.text
        assert "已不存在" in result.json()["detail"]
        assert manager.client.active_profile.id == in_use
        assert mock_gpt_sovits.current_gpt_weights.endswith("in-use.ckpt")
        listed = (await client.get("/api/voice/profiles")).json()
        assert listed["active_profile_id"] == in_use
        assert listed["active_profile_id"] != default_id
        assert await _saved_active_voice_id() == in_use
        assert (await client.get(f"/api/voice/profiles/{target}")).status_code == 404


async def test_a_chinese_reference_clip_keeps_japanese_lines(tmp_path: Path, isolate_test_database, monkeypatch):
    await _init_isolated_env(monkeypatch, tmp_path, isolate_test_database)
    CharacterManager.reset_instance()
    try:
        package = _install_character_package(tmp_path, "mei", "Mei")
        manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
        manifest["emotions"]["gentle"]["lang"] = "zh"
        (package / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        async with _app_http() as http:
            assert (await http.post("/api/characters/rescan")).status_code == 200
            mei = next(row for row in (await http.get("/api/voice/profiles")).json()["profiles"] if row["name"] == "Mei")
        assert mei["prompt_lang"] == "zh"
        assert mei["text_lang"] == "ja"
    finally:
        CharacterManager.reset_instance()
        get_settings.cache_clear()


async def test_create_voice_profile_preserves_prompt_lang_without_refer_language(
    tmp_path: Path, isolate_test_database, monkeypatch
):
    await _init_isolated_env(monkeypatch, tmp_path, isolate_test_database)
    gpt_path, sovits_path, wav_path = _create_dummy_voice_assets(tmp_path, "custom_zh")
    try:
        async with _app_http() as http:
            resp = await http.post("/api/voice/profiles", json={
                "name": "CustomZh", "gpt_weights_path": gpt_path, "sovits_weights_path": sovits_path,
                "ref_audio_path": wav_path, "prompt_text": "你好", "prompt_lang": "zh", "text_lang": "ja",
            })
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["profile"]["prompt_lang"] == "zh" and body["profile"]["text_lang"] == "ja"
        async with get_db(isolate_test_database) as conn:
            stored = await crud.get_voice_profile(conn, body["id"])
        assert stored is not None and stored.prompt_lang == "zh" and stored.text_lang == "ja"
    finally:
        get_settings.cache_clear()
