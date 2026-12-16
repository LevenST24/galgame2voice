"""Integration tests for line_audio router and audio_cleaner service."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from galgame2voice.database.session import get_db, init_db
from galgame2voice.routers.line_audio import router as line_audio_router
from galgame2voice.services import audio_cleaner
from galgame2voice.services.voice_manager import get_voice_manager


def _touch_with_mtime(path: Path, mtime: float, data: bytes = b"RIFF\x00\x00\x00\x00WAVE") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (mtime, mtime))
    return path


def test_cache_scan_and_clean_preserves_active_and_protected(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    now = time.time()
    old_mtime = now - 7200  # 2 hours ago (> 1h orphan buffer)
    recent_mtime = now - 600  # 10 min ago (< 1h orphan buffer)

    active_file = _touch_with_mtime(cache_dir / "active_key.wav", old_mtime)
    protected_file = _touch_with_mtime(cache_dir / "Ref_Keep.wav", old_mtime)
    recent_orphan = _touch_with_mtime(cache_dir / "recent_orphan.wav", recent_mtime)
    old_orphan = _touch_with_mtime(cache_dir / "old_orphan.wav", old_mtime)
    non_audio = _touch_with_mtime(cache_dir / "notes.txt", old_mtime, b"keep")

    cleaned, unlinked_keys = audio_cleaner._cache_scan_and_clean(
        cache_dir,
        cutoff=now - 3600,
        active_cache_keys={"active_key"},
        protected_audio_names={"ref_keep.wav"},
    )

    assert cleaned == 1
    assert unlinked_keys == ["old_orphan"]
    assert active_file.exists()
    assert protected_file.exists()
    assert recent_orphan.exists()
    assert not old_orphan.exists()
    assert non_audio.exists()


def test_cache_scan_and_clean_legacy_cutoff_mode(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    now = time.time()
    expired = _touch_with_mtime(cache_dir / "expired.wav", now - 5000)
    fresh = _touch_with_mtime(cache_dir / "fresh.wav", now - 100)

    cleaned, unlinked_keys = audio_cleaner._cache_scan_and_clean(
        cache_dir,
        cutoff=now - 1000,
        active_cache_keys=None,
    )

    assert cleaned == 1
    assert unlinked_keys == ["expired"]
    assert not expired.exists()
    assert fresh.exists()


def test_scan_and_clean_protects_ogg_references_and_user_clips(tmp_path: Path) -> None:
    audio_dir = tmp_path / "audio"
    now = time.time()
    old_ephemeral = now - 3600
    very_old = now - (10 * 86400)

    ref_ogg = _touch_with_mtime(audio_dir / "heroine.ogg", very_old)
    user_wav = _touch_with_mtime(audio_dir / "custom_user_clip.wav", very_old)
    protected_wav = _touch_with_mtime(audio_dir / "chunk_1_000000000001.wav", very_old)
    expired_chunk = _touch_with_mtime(audio_dir / "chunk_2_000000000002.wav", old_ephemeral)
    fresh_repair = _touch_with_mtime(audio_dir / "repair_000000000003.wav", old_ephemeral)
    expired_repair = _touch_with_mtime(audio_dir / "repair_000000000004.wav", very_old)
    (audio_dir / "references").mkdir(parents=True, exist_ok=True)

    cleaned, _ = audio_cleaner._scan_and_clean(
        audio_dir,
        protected_audio_names={"chunk_1_000000000001.wav"},
        cutoff=now - 1800,
        cache_cutoff=now - (7 * 86400),
        active_cache_keys=set(),
    )

    assert cleaned == 2
    assert ref_ogg.exists()
    assert user_wav.exists()
    assert protected_wav.exists()
    assert fresh_repair.exists()
    assert not expired_chunk.exists()
    assert not expired_repair.exists()


@pytest.mark.asyncio
async def test_run_audio_cleanup_cycle_evicts_expired_db_and_orphans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "cleaner.db"
    audio_dir = tmp_path / "audio"
    cache_dir = audio_dir / "cache"
    await init_db(db_path)

    now = time.time()
    old_mtime = now - 7200

    ref_file = _touch_with_mtime(audio_dir / "voice_ref.wav", old_mtime)
    fresh_cache = _touch_with_mtime(cache_dir / "fresh_key.wav", now - 60)
    expired_cache = _touch_with_mtime(cache_dir / "expired_key.wav", now - (10 * 86400))
    orphan_cache = _touch_with_mtime(cache_dir / "orphan_key.wav", old_mtime)
    expired_chunk = _touch_with_mtime(audio_dir / "chunk_9_000000000999.wav", old_mtime)

    async with get_db(db_path) as conn:
        await conn.execute(
            "INSERT INTO voice_profiles (name, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text) "
            "VALUES (?, ?, ?, ?, ?)",
            ("alice", "a.ckpt", "a.pth", str(ref_file), "hello"),
        )
        await conn.execute(
            "INSERT INTO tts_cache_entries (cache_key, text, clean_text, params_hash, file_path, file_size, last_accessed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, datetime('now'))",
            ("fresh_key", "hello", "hello", "hash1", str(fresh_cache), 12),
        )
        await conn.execute(
            "INSERT INTO tts_cache_entries (cache_key, text, clean_text, params_hash, file_path, file_size, last_accessed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, datetime('now', '-10 days'))",
            ("expired_key", "old", "old", "hash2", str(expired_cache), 12),
        )
        await conn.commit()

    monkeypatch.setattr(audio_cleaner, "_resolve_get_db", lambda: (lambda: get_db(db_path)))

    await audio_cleaner._run_audio_cleanup_cycle(audio_dir)

    assert ref_file.exists()
    assert fresh_cache.exists()
    assert not expired_cache.exists()
    assert not orphan_cache.exists()
    assert not expired_chunk.exists()

    async with get_db(db_path) as conn:
        rows = await (await conn.execute("SELECT cache_key FROM tts_cache_entries")).fetchall()
        assert [r[0] for r in rows] == ["fresh_key"]


@pytest.mark.asyncio
async def test_line_audio_regenerate_validation_and_success(tmp_path: Path) -> None:
    db_path = tmp_path / "line_audio.db"
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    await init_db(db_path)

    async with get_db(db_path) as conn:
        await conn.execute(
            "INSERT INTO sessions (id, title) VALUES (?, ?)",
            ("sess-1", "Test Session"),
        )
        await conn.execute(
            "INSERT INTO voice_profiles (id, name, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (1, "alice", "a.ckpt", "a.pth", "ref.wav", "hello"),
        )
        lines = [
            {
                "index": 0,
                "zh": "你好",
                "ja": "こんにちは",
                "emotion": "neutral",
                "act": {},
                "audio": {"status": "skipped", "chunks": []},
            }
        ]
        await conn.execute(
            "INSERT INTO messages (id, session_id, role, content_chinese, content_japanese, lines_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (10, "sess-1", "assistant", "你好", "こんにちは", json.dumps(lines)),
        )
        await conn.commit()

    fake_service = SimpleNamespace(
        db_path=db_path,
        audio_dir=audio_dir,
        synthesize_to_file=AsyncMock(return_value=("/audio/repair_out.wav", "repair_out.wav", 1024)),
    )
    fake_manager = SimpleNamespace(tts_service=fake_service)

    app = FastAPI()
    app.include_router(line_audio_router, prefix="/api/tts")
    app.dependency_overrides[get_voice_manager] = lambda: fake_manager

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Whitespace session_id -> 422
        r_ws = await client.post(
            "/api/tts/regenerate-line",
            json={
                "session_id": "   ",
                "line_index": 0,
                "text": "こんにちは",
                "voice_profile_id": 1,
            },
        )
        assert r_ws.status_code == 422

        # Missing voice profile -> 404
        r_no_prof = await client.post(
            "/api/tts/regenerate-line",
            json={
                "session_id": "sess-1",
                "line_index": 0,
                "text": "こんにちは",
                "voice_profile_id": 999,
            },
        )
        assert r_no_prof.status_code == 404

        # Text mismatch on stored message -> 409
        r_mismatch = await client.post(
            "/api/tts/regenerate-line",
            json={
                "session_id": "sess-1",
                "message_id": 10,
                "line_index": 0,
                "text": "さようなら",
                "voice_profile_id": 1,
            },
        )
        assert r_mismatch.status_code == 409

        # Valid regeneration -> 200 and updates lines_json
        r_ok = await client.post(
            "/api/tts/regenerate-line",
            json={
                "session_id": "sess-1",
                "message_id": 10,
                "line_index": 0,
                "text": "こんにちは",
                "voice_profile_id": 1,
            },
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["audio"]["status"] == "ready"
        assert body["audio"]["chunks"][0]["audio_url"].endswith("repair_out.wav")
