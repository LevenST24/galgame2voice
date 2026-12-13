"""A line the player just heard must survive the next scheduled cleanup.

A cache hit is recorded in memory and written to SQLite up to 15 seconds later.
The scheduled cleaner evicts by SQLite last_accessed_at, so it must see that hit.
"""

from galgame2voice.database.session import get_db, init_db
from galgame2voice.services import audio_cleaner
from galgame2voice.services import tts_cache_manager as tcm


async def test_scheduled_cleanup_keeps_cache_clip_that_was_just_played(tmp_path, monkeypatch):
    db = tmp_path / "play.db"
    await init_db(db)
    audio = tmp_path / "audio"
    cache = audio / "cache"
    cache.mkdir(parents=True)
    tcm.reset_tts_cache_manager()
    manager = tcm.get_tts_cache_manager(cache_dir=cache, db_path=db)
    try:
        await manager.put("greeting", "おかえり", "おかえり", 1, "params", b"RIFF" + b"\x00" * 64)
        await manager._flush_dirty_touches()
        # The line was last heard over a week ago.
        async with get_db(db) as conn:
            await conn.execute(
                "UPDATE tts_cache_entries SET last_accessed_at = datetime('now', '-8 days')"
                " WHERE cache_key = 'greeting'",
            )
            await conn.commit()

        # The player hears it again now: the chat pipeline gets a cache hit.
        hit = await manager.get_file("greeting")
        assert hit is not None and hit[0] == "/audio/cache/greeting.wav"

        # The scheduled cleanup cycle happens to run seconds later.
        monkeypatch.setattr(audio_cleaner, "_resolve_get_db", lambda: lambda: get_db(db))
        await audio_cleaner._run_audio_cleanup_cycle(audio)

        assert (cache / "greeting.wav").exists(), "cleanup deleted a clip the player just played"
        assert await manager.get_file("greeting") is not None
    finally:
        await manager.aclose()
        tcm.reset_tts_cache_manager()
