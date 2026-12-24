"""The periodic cleaner removes old generated audio and nothing else."""
import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace

import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.models_config import SettingsUpdate
from galgame2voice.database.session import get_database_path, get_db, init_db
from galgame2voice.services import audio_cleaner, tts_cache_manager


@pytest.fixture
async def store(tmp_path, monkeypatch):
    db = tmp_path / "clean.db"
    await init_db(db)
    audio = tmp_path / "audio"
    (audio / "cache").mkdir(parents=True)
    monkeypatch.setattr(audio_cleaner, "_resolve_get_db", lambda: lambda: get_db(db))

    def put(name, days):
        path = audio / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"voice")
        os.utime(path, (time.time() - days * 86400,) * 2)
        return path

    async def index(key, days, path=None):
        async with get_db(db) as conn:
            await crud.upsert_tts_cache_entry(conn, key, "a", "a", 1, "p", path and str(path), 5, 100)
            await conn.execute("UPDATE tts_cache_entries SET last_accessed_at=datetime('now', ?) WHERE cache_key=?",
                               (f"-{days} days", key))
            await conn.commit()

    async def indexed():
        async with get_db(db) as conn:
            return {row[0] for row in await conn.execute_fetchall("SELECT cache_key FROM tts_cache_entries")}

    return SimpleNamespace(db=db, audio=audio, put=put, index=index, indexed=indexed, root=tmp_path,
                           clean=lambda: audio_cleaner._run_audio_cleanup_cycle(audio))


async def test_old_generated_audio_goes_and_everything_of_the_player_stays(store):
    gone = [store.put(name, days) for name, days in (
        ("chunk_3_0123456789ab.wav", 1), ("full_0123456789ab.wav", 1), ("voice_0123456789ab.WAV", 1),
        ("repair_0123456789ab.wav", 8), ("cache/orphan.wav", 1), ("cache/orphan.ogg", 1))]
    reference = store.put("voice_ffffffffffff.wav", 30)
    sample, loose = store.put("cache/sample.wav", 30), store.put("cache/loose.wav", 30)
    kept = [reference, sample, loose] + [store.put(name, days) for name, days in (
        ("柚子_参考.wav", 30), ("my voice.MP3", 30), ("sample.opus", 30), ("chunk_final.wav", 30), ("clip.ogg", 30),
        ("chunk_0_aaaaaaaaaaaa.wav", 0), ("repair_aaaaaaaaaaaa.wav", 6), ("cache/being_written.wav", 0),
        ("cache/notes.txt", 30), ("references/voice_0123456789ab.wav", 30), ("cache/played.wav", 30))]
    await store.index("played", 0, store.audio / "cache/played.wav")
    await store.index("sample", 30, sample)
    async with get_db(store.db) as conn:
        for path in (reference, sample, loose):
            await crud.create_voice_profile(conn, VoiceProfileCreate(
                name=path.stem, gpt_weights_path="a.ckpt", sovits_weights_path="b.pth", ref_audio_path=str(path)))
    await store.clean()
    assert [path.name for path in gone if path.exists()] == []
    assert [path.name for path in kept if not path.exists()] == []
    assert await store.indexed() == {"played", "sample"}


AGES = (3, 20, 60, 400)


@pytest.mark.parametrize("keep_days,left", [(None, {3}), (30, {3, 20}), (90, {3, 20, 60}), (0, set(AGES))])
async def test_voices_stay_as_long_as_chosen(store, keep_days, left):
    if keep_days is not None:
        async with get_db(store.db) as conn:
            await crud.update_settings(conn, SettingsUpdate(voice_keep_days=keep_days))
    for days in AGES:
        await store.index(f"line{days}", days, store.put(f"cache/line{days}.wav", days))
        store.put(f"repair_{days:012d}.wav", days)
    await store.clean()
    assert {int(path.stem[4:]) for path in (store.audio / "cache").iterdir()} == left
    assert {int(path.stem[7:]) for path in store.audio.glob("repair_*.wav")} == left
    assert {int(key[4:]) for key in await store.indexed()} == left


@pytest.mark.parametrize("failing", ["open", "SELECT ref_audio_path", "SELECT cache_key"])
async def test_nothing_is_removed_while_the_database_cannot_say_what_is_in_use(store, monkeypatch, failing):
    old, played = store.put("chunk_0_0123456789ab.wav", 9), store.put("cache/played.wav", 9)
    await store.index("played", 0, played)

    class Connection:
        def __init__(self, connection):
            self.connection = connection

        def __getattr__(self, name):
            return getattr(self.connection, name)

        async def execute(self, sql, *args):
            if failing in sql:
                raise sqlite3.OperationalError("database temporarily unavailable")
            return await self.connection.execute(sql, *args)

    @asynccontextmanager
    async def unavailable():
        if failing == "open":
            raise sqlite3.OperationalError("database temporarily unavailable")
        async with get_db(store.db) as conn:
            yield Connection(conn)

    with monkeypatch.context() as fault:
        fault.setattr(audio_cleaner, "_resolve_get_db", lambda: unavailable)
        await store.clean()
    assert old.exists() and played.exists()
    await store.clean()
    assert played.exists() and not old.exists()


async def test_locked_or_moved_files_never_cost_a_file_outside_the_cache(store, monkeypatch):
    # The project folder was moved: the index still names files in the old place.
    old_place = store.root / "old" / "cache"
    old_place.mkdir(parents=True)
    for key in ("moved", "locked"):
        (old_place / f"{key}.wav").write_bytes(b"old copy")
        store.put(f"cache/{key}.wav", 9)
        await store.index(key, 9, old_place / f"{key}.wav")
    for key, path in (("unnamed", ""), ("relative", "cache/relative.wav")):
        store.put(f"cache/{key}.wav", 9)
        await store.index(key, 9, path)
    unlink, locked = Path.unlink, store.audio / "cache/locked.wav"

    def deny(path, *args, **kwargs):
        if path.name == locked.name:
            raise PermissionError("audio file is in use")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "unlink", deny)
        await store.clean()
    assert locked.exists() and await store.indexed() == {"locked"}
    await store.clean()
    assert list((store.audio / "cache").iterdir()) == [] and await store.indexed() == set()
    assert {path.read_bytes() for path in old_place.iterdir()} == {b"old copy"} and len(list(old_place.iterdir())) == 2


async def test_line_the_player_just_heard_survives(store):
    # A hit is written to the database up to 15 seconds later; the cleaner must see it.
    tts_cache_manager.reset_tts_cache_manager()
    manager = tts_cache_manager.get_tts_cache_manager(cache_dir=store.audio / "cache", db_path=store.db)
    try:
        await manager.put("greeting", "おかえり", "おかえり", 1, "params", b"RIFF" + b"\x00" * 64)
        await asyncio.gather(*manager._bg_tasks)
        await store.index("greeting", 8, store.audio / "cache/greeting.wav")
        assert await manager.get_file("greeting")
        await store.clean()
        assert await manager.get_file("greeting")
    finally:
        await tts_cache_manager.close_tts_cache_managers()


@pytest.mark.parametrize("configured,seconds", [(-5, 60), (0, 60), (60, 60), (600, 600)])
async def test_cleaner_waits_between_rounds_and_survives_a_failed_one(monkeypatch, tmp_path, configured, seconds):
    waits, rounds, snapshots = [], [], []

    async def sleep(delay):
        waits.append(delay)
        if len(waits) == 3:
            raise asyncio.CancelledError

    async def clean(audio_dir):
        rounds.append(audio_dir)
        raise OSError("disk unplugged")

    monkeypatch.setattr(audio_cleaner, "asyncio", SimpleNamespace(
        sleep=sleep, to_thread=asyncio.to_thread, CancelledError=asyncio.CancelledError))
    monkeypatch.setattr(audio_cleaner, "_run_audio_cleanup_cycle", clean)
    monkeypatch.setattr("galgame2voice.database.backups.ensure_daily_database_backup", snapshots.append)
    await audio_cleaner._audio_cleanup_loop(tmp_path, configured)
    assert waits == [seconds] * 3 and rounds == [tmp_path] * 2
    assert snapshots == [Path(get_database_path())] * 2  # the daily backup of an app that is never closed
