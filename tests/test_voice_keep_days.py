"""「聊天语音保留多久」 decides when a chat voice is removed."""

import os
import time

import pytest

from galgame2voice.database import crud
from galgame2voice.database.models_config import SettingsUpdate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services import audio_cleaner
from galgame2voice.services.tts_cache_manager import TtsCacheManager

AGES = (3, 20, 60, 400)


@pytest.mark.parametrize(("keep_days", "left"), [(None, {3}), (30, {3, 20}), (90, {3, 20, 60}), (0, set(AGES))])
async def test_voices_stay_as_long_as_chosen(tmp_path, monkeypatch, keep_days, left):
    db = tmp_path / "keep.db"
    await init_db(db)
    audio = tmp_path / "audio"
    cache = audio / "cache"
    cache.mkdir(parents=True)
    async with get_db(db) as conn:
        if keep_days is not None:
            await crud.update_settings(conn, SettingsUpdate(voice_keep_days=keep_days))
        for days in AGES:
            old = time.time() - days * 86400
            for path in (cache / f"line{days}.wav", audio / f"repair_{days:012d}.wav"):
                path.write_bytes(b"voice")
                os.utime(path, (old, old))
            await conn.execute(
                "INSERT INTO tts_cache_entries (cache_key, text, clean_text, params_hash, file_path, file_size, last_accessed_at) "
                "VALUES (?, 'a', 'a', 'p', ?, 5, datetime('now', ?))",
                (f"line{days}", str(cache / f"line{days}.wav"), f"-{days} days"),
            )
        await conn.commit()
    monkeypatch.setattr(audio_cleaner, "_resolve_get_db", lambda: lambda: get_db(db))

    await audio_cleaner._run_audio_cleanup_cycle(audio)

    assert {int(path.stem[4:]) for path in cache.iterdir()} == left
    assert {int(path.stem[7:]) for path in audio.glob("repair_*.wav")} == left
    async with get_db(db) as conn:
        rows = await (await conn.execute("SELECT cache_key FROM tts_cache_entries;")).fetchall()
    assert {int(row[0][4:]) for row in rows} == left


@pytest.mark.parametrize(("keep_days", "left"), [(7, 4), (30, 8)])
async def test_the_size_limit_applies_only_to_the_default_period(tmp_path, keep_days, left):
    db = tmp_path / "size.db"
    await init_db(db)
    async with get_db(db) as conn:
        await crud.update_settings(conn, SettingsUpdate(voice_keep_days=keep_days))
        await conn.commit()
    manager = TtsCacheManager(cache_dir=tmp_path / "cache", db_path=db, max_entries=5)
    try:
        for index in range(8):
            async with get_db(db) as conn:
                await conn.execute(
                    "INSERT INTO tts_cache_entries (cache_key, text, clean_text, params_hash, file_path, file_size) "
                    "VALUES (?, 'a', 'a', 'p', '', 5)", (f"line{index}",),
                )
                await conn.commit()
        await manager._check_and_prune()
        assert (await manager.get_stats())["total_files"] == left
    finally:
        await manager.aclose()
