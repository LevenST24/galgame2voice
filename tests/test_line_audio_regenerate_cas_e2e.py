"""E2E tests for /api/voice/regenerate-line CAS, legacy derivation, corrupt JSON, and empty array."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from pathlib import Path

from httpx import ASGITransport, AsyncClient

from galgame2voice.config import get_settings
from galgame2voice.main import create_app
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.voice_manager import get_voice_manager
from tests.test_character_voice_catalog import _init_isolated_env


def _app_http_with_voice_manager(fake_mgr) -> AsyncClient:
    app = create_app()
    app.dependency_overrides[get_voice_manager] = lambda: fake_mgr
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://127.0.0.1:8080",
        timeout=15.0,
    )


def _seed_profile_and_message(
    db_path: Path,
    *,
    session_id: str,
    lines_json: str | None,
    content_japanese: str = "こんにちは",
    content_chinese: str = "你好",
    audio_url: str = "/audio/legacy.wav",
) -> tuple[int, int]:
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO voice_profiles (
                name, description, gpt_weights_path, sovits_weights_path,
                ref_audio_path, prompt_text, prompt_lang, text_lang, is_default
            ) VALUES (?, '', 'a.ckpt', 'a.pth', 'a.wav', 'hi', 'ja', 'ja', 1)
            """,
            (f"voice_{session_id}",),
        )
        profile_id = cur.lastrowid
        cur.execute(
            "INSERT OR IGNORE INTO sessions (id, title) VALUES (?, ?)",
            (session_id, "Test Session"),
        )
        cur.execute(
            """
            INSERT INTO messages (
                session_id, role, content_chinese, content_japanese, audio_url, lines_json
            ) VALUES (?, 'assistant', ?, ?, ?, ?)
            """,
            (session_id, content_chinese, content_japanese, audio_url, lines_json),
        )
        message_id = cur.lastrowid
        conn.commit()
    return int(profile_id), int(message_id)


def _read_message_row(db_path: Path, message_id: int) -> tuple[str | None, str | None]:
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT lines_json, audio_url FROM messages WHERE id=?",
            (message_id,),
        ).fetchone()
    assert row is not None
    return row[0], row[1]


async def test_regenerate_line_cas_409_on_stale_snapshot(
    tmp_path: Path,
    isolate_test_database,
    monkeypatch,
):
    await _init_isolated_env(monkeypatch, tmp_path, isolate_test_database)
    CharacterManager.reset_instance()
    db_path = Path(isolate_test_database)
    initial_lines = json.dumps(
        [
            {
                "index": 0,
                "zh": "你好",
                "ja": "こんにちは",
                "emotion": "neutral",
                "act": {},
                "audio": {
                    "status": "ready",
                    "chunks": [{"index": 0, "line": 0, "audio_url": "/audio/old.wav", "sentence": "こんにちは"}],
                },
            }
        ]
    )
    profile_id, message_id = _seed_profile_and_message(
        db_path, session_id="cas-conflict", lines_json=initial_lines
    )

    class _MutatingTTSService:
        def __init__(self, db_file: Path, audio_dir: Path):
            self.db_path = str(db_file)
            self.audio_dir = audio_dir

        async def synthesize_to_file(self, text, options=None, filename_prefix="repair", use_cache=False):
            # Simulate a concurrent writer updating the line's audio while synthesis is in-flight.
            newer_lines = json.dumps(
                [
                    {
                        "index": 0,
                        "zh": "你好",
                        "ja": "こんにちは",
                        "emotion": "neutral",
                        "act": {},
                        "audio": {
                            "status": "ready",
                            "chunks": [
                                {"index": 0, "line": 0, "audio_url": "/audio/concurrent.wav", "sentence": "こんにちは"}
                            ],
                        },
                    }
                ]
            )
            with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
                conn.execute("UPDATE messages SET lines_json=? WHERE id=?", (newer_lines, message_id))
                conn.commit()
            return "/audio/new_repair.wav", self.audio_dir / "new_repair.wav", 64

    class _FakeVoiceManager:
        def __init__(self, svc):
            self.tts_service = svc

    fake_mgr = _FakeVoiceManager(_MutatingTTSService(db_path, tmp_path / "audio"))
    try:
        async with _app_http_with_voice_manager(fake_mgr) as http:
            res = await http.post(
                "/api/voice/regenerate-line",
                json={
                    "session_id": "cas-conflict",
                    "message_id": message_id,
                    "line_index": 0,
                    "text": "こんにちは",
                    "voice_profile_id": profile_id,
                },
            )
            assert res.status_code == 409, res.text
        stored_json, _ = _read_message_row(db_path, message_id)
        assert stored_json is not None
        assert "/audio/concurrent.wav" in stored_json
    finally:
        CharacterManager.reset_instance()
        get_settings.cache_clear()


async def test_regenerate_line_legacy_null_lines_json_derivation(
    tmp_path: Path,
    isolate_test_database,
    monkeypatch,
):
    await _init_isolated_env(monkeypatch, tmp_path, isolate_test_database)
    CharacterManager.reset_instance()
    db_path = Path(isolate_test_database)
    profile_id, message_id = _seed_profile_and_message(
        db_path, session_id="legacy-null", lines_json=None, audio_url="/audio/legacy.wav"
    )

    class _FakeTTSService:
        def __init__(self, db_file: Path, audio_dir: Path):
            self.db_path = str(db_file)
            self.audio_dir = audio_dir

        async def synthesize_to_file(self, text, options=None, filename_prefix="repair", use_cache=False):
            return "/audio/repaired_legacy.wav", self.audio_dir / "repaired_legacy.wav", 96

    class _FakeVoiceManager:
        def __init__(self, svc):
            self.tts_service = svc

    fake_mgr = _FakeVoiceManager(_FakeTTSService(db_path, tmp_path / "audio"))
    try:
        async with _app_http_with_voice_manager(fake_mgr) as http:
            # Non-zero line_index on legacy NULL lines_json -> 404
            res_404 = await http.post(
                "/api/voice/regenerate-line",
                json={
                    "session_id": "legacy-null",
                    "message_id": message_id,
                    "line_index": 1,
                    "text": "こんにちは",
                    "voice_profile_id": profile_id,
                },
            )
            assert res_404.status_code == 404, res_404.text

            # line_index=0 derives lines_json and clears audio_url
            res_ok = await http.post(
                "/api/voice/regenerate-line",
                json={
                    "session_id": "legacy-null",
                    "message_id": message_id,
                    "line_index": 0,
                    "text": "こんにちは",
                    "voice_profile_id": profile_id,
                },
            )
            assert res_ok.status_code == 200, res_ok.text
            assert res_ok.json()["persisted"] is True

        stored_json, stored_audio_url = _read_message_row(db_path, message_id)
        assert stored_audio_url == ""
        assert stored_json is not None
        parsed = json.loads(stored_json)
        assert len(parsed) == 1
        assert parsed[0]["ja"] == "こんにちは"
        assert parsed[0]["audio"]["chunks"][0]["audio_url"] == "/audio/repaired_legacy.wav"
    finally:
        CharacterManager.reset_instance()
        get_settings.cache_clear()


async def test_regenerate_line_corrupt_json_422_and_empty_array_404(
    tmp_path: Path,
    isolate_test_database,
    monkeypatch,
):
    await _init_isolated_env(monkeypatch, tmp_path, isolate_test_database)
    CharacterManager.reset_instance()
    db_path = Path(isolate_test_database)
    corrupt_payload = "{not-valid-json"
    p_corrupt, m_corrupt = _seed_profile_and_message(
        db_path, session_id="corrupt-json", lines_json=corrupt_payload
    )
    p_empty, m_empty = _seed_profile_and_message(
        db_path, session_id="empty-array", lines_json="[]"
    )

    class _UnusedTTSService:
        def __init__(self, db_file: Path, audio_dir: Path):
            self.db_path = str(db_file)
            self.audio_dir = audio_dir

        async def synthesize_to_file(self, *args, **kwargs):
            raise AssertionError("TTS should not be called for corrupt or missing lines")

    class _FakeVoiceManager:
        def __init__(self, svc):
            self.tts_service = svc

    fake_mgr = _FakeVoiceManager(_UnusedTTSService(db_path, tmp_path / "audio"))
    try:
        async with _app_http_with_voice_manager(fake_mgr) as http:
            res_corrupt = await http.post(
                "/api/voice/regenerate-line",
                json={
                    "session_id": "corrupt-json",
                    "message_id": m_corrupt,
                    "line_index": 0,
                    "text": "こんにちは",
                    "voice_profile_id": p_corrupt,
                },
            )
            assert res_corrupt.status_code == 422, res_corrupt.text
            stored_corrupt, _ = _read_message_row(db_path, m_corrupt)
            assert stored_corrupt == corrupt_payload

            res_empty = await http.post(
                "/api/voice/regenerate-line",
                json={
                    "session_id": "empty-array",
                    "message_id": m_empty,
                    "line_index": 0,
                    "text": "こんにちは",
                    "voice_profile_id": p_empty,
                },
            )
            assert res_empty.status_code == 404, res_empty.text
    finally:
        CharacterManager.reset_instance()
        get_settings.cache_clear()
