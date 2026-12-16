"""E2E tests for /api/voice model scanning, cache invalidation, and preview."""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path

from httpx import ASGITransport, AsyncClient

from galgame2voice.config import get_settings
from galgame2voice.main import create_app
from galgame2voice.routers import voice as voice_router
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.voice_manager import get_voice_manager
from tests.test_character_voice_catalog import _app_http, _init_isolated_env


async def test_scan_models_discovers_files_and_respects_cache_invalidation(
    tmp_path: Path,
    isolate_test_database,
    monkeypatch,
):
    await _init_isolated_env(monkeypatch, tmp_path, isolate_test_database)
    CharacterManager.reset_instance()
    voice_router._scan_cache.clear()
    try:
        settings = get_settings()
        models_dir = settings.data_dir / "models"
        models_dir.mkdir(parents=True, exist_ok=True)
        (models_dir / "alpha.ckpt").write_bytes(b"ckpt")
        (models_dir / "alpha.pth").write_bytes(b"pth")
        (models_dir / "alpha.wav").write_bytes(b"RIFF")

        # Excluded cache directories must not appear in scan results.
        cache_dir = settings.audio_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "ignored.wav").write_bytes(b"RIFF")

        async with _app_http() as http:
            res1 = await http.get("/api/voice/scan-models")
            assert res1.status_code == 200, res1.text
            data1 = res1.json()
            assert any(item["name"] == "alpha.ckpt" for item in data1["gpt_weights"])
            assert any(item["name"] == "alpha.pth" for item in data1["sovits_weights"])
            assert any(item["name"] == "alpha.wav" for item in data1["audio_files"])
            assert all("ignored.wav" not in item["name"] for item in data1["audio_files"])

            # Add a new file while cache is warm -> should still return cached result.
            (models_dir / "beta.ckpt").write_bytes(b"ckpt2")
            res2 = await http.get("/api/voice/scan-models")
            assert res2.status_code == 200
            data2 = res2.json()
            assert all(item["name"] != "beta.ckpt" for item in data2["gpt_weights"])

            # Clear cache -> next scan sees the new file.
            voice_router._scan_cache.clear()
            res3 = await http.get("/api/voice/scan-models")
            assert res3.status_code == 200
            data3 = res3.json()
            assert any(item["name"] == "beta.ckpt" for item in data3["gpt_weights"])
    finally:
        voice_router._scan_cache.clear()
        CharacterManager.reset_instance()
        get_settings.cache_clear()


async def test_voice_preview_uses_mocked_tts_service(
    tmp_path: Path,
    isolate_test_database,
    monkeypatch,
):
    await _init_isolated_env(monkeypatch, tmp_path, isolate_test_database)
    CharacterManager.reset_instance()
    try:
        class _FakeTTSService:
            db_path = str(isolate_test_database)
            audio_dir = tmp_path / "audio"

            async def synthesize_to_file(self, text, options=None, filename_prefix="tts", use_cache=True):
                return "/audio/preview_ok.wav", tmp_path / "audio" / "preview_ok.wav", 128

        class _FakeVoiceManager:
            tts_service = _FakeTTSService()

        with contextlib.closing(sqlite3.connect(isolate_test_database)) as conn:
            cur = conn.cursor()
            cur.execute(
                """
                INSERT INTO voice_profiles (
                    name, description, gpt_weights_path, sovits_weights_path,
                    ref_audio_path, prompt_text, prompt_lang, text_lang, is_default
                ) VALUES ('preview_voice', '', 'a.ckpt', 'a.pth', 'a.wav', 'hi', 'ja', 'ja', 1)
                """
            )
            profile_id = cur.lastrowid
            conn.commit()

        app = create_app()
        app.dependency_overrides[get_voice_manager] = lambda: _FakeVoiceManager()
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://127.0.0.1:8080",
            timeout=15.0,
        ) as http:
            res = await http.post(
                "/api/voice/regenerate-line",
                json={
                    "session_id": "preview-session",
                    "message_id": None,
                    "line_index": 0,
                    "text": "こんにちは",
                    "voice_profile_id": profile_id,
                },
            )
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["persisted"] is False
            assert body["audio"]["chunks"][0]["audio_url"] == "/audio/preview_ok.wav"
    finally:
        CharacterManager.reset_instance()
        get_settings.cache_clear()
