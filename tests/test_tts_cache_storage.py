"""Saved voice audio: hits, damage and repair, write failures, limits and clearing."""
# ruff: noqa: F401, F811 - the imported `tts` fixture is used by name
import asyncio
import builtins
from contextlib import aclosing
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models_config import SettingsUpdate
from galgame2voice.database.session import get_db
from galgame2voice.main import app
from galgame2voice.services import tts_cache_manager
from galgame2voice.services.tts_cache_manager import TtsCacheManager
from tests.helpers.tts_stack import ENGINE_DEFAULT, LINE, speak, tts, voice_wav

MODES = ["bytes", "file", "stream"]


async def _seed(tts, audio=None, text=LINE):
    """Saves audio for the line on disk only, as after a restart; returns its key and file."""
    options = await tts.service._populate_voice_profile_opts(dict(ENGINE_DEFAULT))
    options = tts.service._sanitize_dynamic_voice_options(options, text=text)
    key, clean, params = tts.cache.compute_cache_key(text, options)
    _, path, _ = await tts.cache.put(key, text, clean, 1, params, audio or tts.engine.audio)
    tts.cache._mem_cache_discard(key)
    return key, path


@pytest.mark.parametrize("mode", MODES)
async def test_a_repeated_line_is_played_from_the_saved_file(tts, monkeypatch, mode):
    audio, touch = tts.engine.audio, crud.batch_touch_tts_cache_entries
    assert [await speak(tts.service, mode) for _ in range(5)] == [audio] * 5
    key = next(tts.cache.cache_dir.glob("*.wav")).stem
    tts.cache._mem_cache_discard(key)  # from here on as after a restart
    assert [await speak(tts.service, mode) for _ in range(4)] == [audio] * 4
    assert len(tts.engine.calls) == 1
    # A play that could not be written down yet is not forgotten.
    monkeypatch.setattr(crud, "batch_touch_tts_cache_entries", AsyncMock(side_effect=OSError("database is locked")))
    await tts.cache._flush_dirty_touches()
    monkeypatch.setattr(crud, "batch_touch_tts_cache_entries", touch)
    stats = await tts.cache.get_stats()
    assert (stats["total_hits"], stats["total_misses"]) == (8, 1)
    async with get_db(tts.db) as conn:
        assert (await crud.get_tts_cache_entry(conn, key)).hit_count == 8


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("damage", [
    None, b"", b"\x00" * 128, b"RIFF" + (4000).to_bytes(4, "little") + b"WAVE" + b"\x00" * 88,
    b"RIFF" + (12).to_bytes(4, "little") + b"WAVEfmt ",
], ids=["deleted", "empty", "zeros", "cut short", "header only"])
async def test_damaged_saved_file_is_made_again(tts, mode, warm, damage):
    _, path = await _seed(tts, voice_wav(9))
    if warm and mode == "file":  # only the file itself is handed out; the other two may play the copy in memory
        await speak(tts.service, "bytes")
    path.unlink()
    if damage is not None:
        path.write_bytes(damage)
    assert await speak(tts.service, mode) == tts.engine.audio
    assert path.read_bytes() == tts.engine.audio
    assert len(tts.engine.calls) == 1


def _fail_reads(monkeypatch, path, *, after, error):
    """The saved file fails like a bad disk (or ends early) once `after` blocks were read."""
    real_open, handles = builtins.open, []

    class Reader:
        def __init__(self, handle):
            self.handle, self.reads = handle, 0

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def read(self, size):
            self.reads += 1
            if self.reads > after:
                if error is None:
                    return b""
                raise error
            return self.handle.read(size)

    def open_file(candidate, *args, **kwargs):
        if args[:1] != ("rb",) or Path(candidate) != path:
            return real_open(candidate, *args, **kwargs)
        if after is None:
            raise error
        handles.append(Reader(real_open(candidate, *args, **kwargs)))
        return handles[-1]

    def read_whole(candidate, real=Path.read_bytes):
        if candidate == path:
            raise error
        return real(candidate)

    monkeypatch.setattr(builtins, "open", open_file)
    if error:
        monkeypatch.setattr(Path, "read_bytes", read_whole)
    return handles


@pytest.mark.parametrize("mode,after,error", [
    ("stream", 1, OSError("bad sector")), ("stream", 1, None), ("stream", 0, OSError("bad sector")),
    ("stream", None, PermissionError("in use")), ("bytes", 0, OSError("bad sector"))])
async def test_read_failure_is_reported_once_and_the_next_request_recovers(
    tts, monkeypatch, mode, after, error,
):
    old = voice_wav(9)
    key, path = await _seed(tts, old)
    with monkeypatch.context() as fault:
        handles = _fail_reads(fault, path, after=after, error=error)
        if after == 1:
            async with aclosing(tts.service.stream_tts(LINE, ENGINE_DEFAULT, chunk_size=1024)) as stream:
                assert await anext(stream) == old[:1024]
                # Half of the old clip was played: a new one must not be appended to it.
                with pytest.raises(OSError, match="缓存.*重新请求"):
                    await anext(stream)
            assert tts.engine.calls == [] and path.stat().st_size == len(old)
        else:
            assert await speak(tts.service, mode) == tts.engine.audio
        assert all(handle.closed for handle in handles)
    for mode in MODES:
        assert await speak(tts.service, mode) == tts.engine.audio
    assert len(tts.engine.calls) == 1
    assert path.read_bytes() == tts.engine.audio


async def test_file_cut_or_replaced_while_it_plays(tts, monkeypatch):
    key, path = await _seed(tts, voice_wav(9))
    async with aclosing(tts.service.stream_tts(LINE, ENGINE_DEFAULT, chunk_size=1024)) as stream:
        await anext(stream)
        with path.open("r+b") as writer:
            writer.truncate(1200)
        with pytest.raises(OSError, match="缓存.*重新请求"):
            assert [part async for part in stream]
    assert await speak(tts.service, "bytes") == tts.engine.audio

    # A reader of the old file that fails late must not disable the newer good one.
    tts.cache._mem_cache_discard(key)
    with monkeypatch.context() as fault:
        handles = _fail_reads(fault, path, after=1, error=OSError("bad sector"))
        async with aclosing(tts.service.stream_tts(LINE, ENGINE_DEFAULT, chunk_size=1024)) as stream:
            await anext(stream)
            handles[0].close()  # Windows cannot replace a file that is open
            await _seed(tts, voice_wav(500))
            with pytest.raises(OSError, match="缓存.*重新请求"):
                await anext(stream)
    assert [await speak(tts.service, mode) for mode in ("file", "bytes")] == [voice_wav(500)] * 2
    assert len(tts.engine.calls) == 1


async def test_stopping_playback_closes_the_file_and_keeps_it(tts, monkeypatch):
    key, path = await _seed(tts)
    handles = _fail_reads(monkeypatch, path, after=99, error=None)
    async with aclosing(tts.service.stream_tts(LINE, ENGINE_DEFAULT, chunk_size=1024)) as stream:
        assert len(await anext(stream)) == 1024
    assert handles and all(handle.closed for handle in handles)
    assert key not in tts.cache._mem_cache
    assert await speak(tts.service, "bytes") == tts.engine.audio and tts.engine.calls == []


@pytest.mark.parametrize("failures", [2, 99])
async def test_locked_file_is_retried_and_never_blocks_the_line(tts, monkeypatch, failures):
    key, path = await _seed(tts, voice_wav(9))
    old, real_replace, attempts, outcome = path.read_bytes(), Path.replace, [], {}
    tts.cache._failed_reads[key] = tts.cache._file_revision(path.stat())  # reading it failed before

    def replace(candidate, target):
        attempts.append(candidate)
        if len(attempts) <= failures:
            raise PermissionError("synthetic Windows file lock")
        return real_replace(candidate, target)

    monkeypatch.setattr(Path, "replace", replace)
    options = {**ENGINE_DEFAULT, "_cache_outcome": outcome}
    url, played, size = await tts.service.synthesize_to_file(LINE, options)
    assert played.read_bytes() == tts.engine.audio and size == len(tts.engine.audio) and not outcome["cached"]
    assert (played == path) is (failures == 2)
    assert url == "/" + played.relative_to(tts.root).as_posix()
    async with get_db(tts.db) as conn:
        entry = await crud.get_tts_cache_entry(conn, key)
    assert entry.file_size == path.stat().st_size == (size if failures == 2 else len(old))
    assert not list(tts.cache.cache_dir.glob("*.tmp.*"))
    await tts.service.synthesize_to_file(LINE, options)
    assert outcome["cached"] is (failures == 2)


@pytest.mark.parametrize("error,saved", [("database is locked", True), ("disk I/O error", False)])
async def test_line_still_plays_when_the_database_refuses_the_entry(tts, monkeypatch, error, saved):
    upsert, attempts = crud.upsert_tts_cache_entry, []

    async def flaky(*args, **kwargs):
        attempts.append(kwargs)
        if len(attempts) < 3 or not saved:
            raise RuntimeError(error)
        return await upsert(*args, **kwargs)

    monkeypatch.setattr(crud, "upsert_tts_cache_entry", flaky)
    assert [await speak(tts.service, mode) for mode in MODES] == [tts.engine.audio] * 3
    assert len(list(tts.cache.cache_dir.glob("*.wav"))) == len(tts.cache._mem_cache) == int(saved)
    assert len(tts.engine.calls) == (1 if saved else 3)


async def test_private_mode_keeps_no_saved_voice(tts, monkeypatch):
    monkeypatch.setattr(get_settings(), "privacy_mode", True)
    urls = {(await tts.service.synthesize_to_file(LINE, ENGINE_DEFAULT))[0] for _ in range(2)}
    assert len(urls) == 2 and not any("/cache/" in url for url in urls)
    assert [await speak(tts.service, mode) for mode in ("bytes", "stream")] == [tts.engine.audio] * 2
    assert len(tts.engine.calls) == 4
    assert list(tts.cache.cache_dir.glob("*.wav")) == []
    assert (await tts.cache.get_stats())["total_files"] == 0


async def _put(cache, name, size=100):
    await cache.put(name, name, name, 1, "params", name.encode().ljust(size, b"."))


async def test_least_recently_played_voices_go_first(tts):
    for index in range(10):
        await _put(tts.cache, f"line{index}", 100_000)
    await asyncio.gather(*tts.cache._bg_tasks)
    async with get_db(tts.db) as conn:
        await conn.execute("UPDATE tts_cache_entries SET last_accessed_at=datetime('now', '-9 minutes')")
        await conn.commit()
    assert await tts.cache.get("line0") is not None  # played again just now
    assert await tts.cache.prune(max_entries=5) == 6
    left = {path.stem for path in tts.cache.cache_dir.iterdir()}
    assert "line0" in left and len(left) == 4 and (await tts.cache.get_stats())["total_files"] == 4
    assert [bool(await tts.cache.get(f"line{index}")) for index in range(10)] == [
        f"line{index}" in left for index in range(10)]
    for index in range(20, 32):
        await _put(tts.cache, f"line{index}", 100_000)
    assert await tts.cache.prune(max_mb=1) > 0
    assert (await tts.cache.get_stats())["total_size_bytes"] <= 0.8 * 1024 * 1024
    deleted, freed_mb = await tts.cache.clear()
    assert deleted > 0 and freed_mb > 0 and list(tts.cache.cache_dir.iterdir()) == []
    stats = await tts.cache.get_stats()
    assert (stats["total_files"], stats["total_size_bytes"], len(tts.cache._mem_cache)) == (0, 0, 0)


@pytest.mark.parametrize("keep_days,left", [(7, 4), (30, 8), (0, 8)])
async def test_size_limit_applies_only_while_voices_are_kept_for_the_default_week(tts, keep_days, left):
    tts.cache.max_entries = 5
    async with get_db(tts.db) as conn:
        await crud.update_settings(conn, SettingsUpdate(voice_keep_days=keep_days))
        await conn.executemany(
            "INSERT INTO tts_cache_entries (cache_key, text, clean_text, params_hash, file_path, file_size) "
            "VALUES (?, 'a', 'a', 'p', '', 5)", [(f"line{index}",) for index in range(7)])
        await conn.commit()
    await _put(tts.cache, "line7")  # saving a voice over the limit tidies up by itself
    await asyncio.gather(*tts.cache._bg_tasks)
    assert (await tts.cache.get_stats())["total_files"] == left


async def test_memory_copy_stays_within_its_limits(tts):
    cache = tts.cache
    cache.max_mem_entries, cache.max_mem_bytes = 3, 1500
    for name in ("a", "b", "c"):
        await _put(cache, name, 400)
    await cache.get("a")
    await _put(cache, "d", 400)
    assert list(cache._mem_cache) == ["c", "a", "d"]
    await _put(cache, "e", 1000)
    assert list(cache._mem_cache) == ["d", "e"] and cache._mem_bytes_total == 1400
    await _put(cache, "huge", 1501)
    assert (await cache.get("huge"))[2] == 1501
    assert list(cache._mem_cache) == ["d", "e"]


async def test_simultaneous_saves_and_a_clear_leave_correct_totals(tts):
    async def save_and_play(index):
        await _put(tts.cache, f"line{index % 5}", 100 + index)
        assert await tts.cache.get(f"line{index % 5}")

    await asyncio.gather(*(save_and_play(index) for index in range(40)))
    await tts.cache.aclose()
    files = list(tts.cache.cache_dir.glob("*.wav"))
    stats = await tts.cache.get_stats()
    assert stats["total_files"] == tts.cache._disk_files_total == len(files) == 5
    assert stats["total_size_bytes"] == tts.cache._disk_bytes_total == sum(path.stat().st_size for path in files)
    await asyncio.gather(*(_put(tts.cache, f"late{index}") for index in range(6)), tts.cache.clear())
    assert (await tts.cache.get_stats())["total_files"] == len(list(tts.cache.cache_dir.glob("*.wav")))


def test_settings_page_shows_and_clears_the_saved_voices(tmp_path, monkeypatch):
    cache = TtsCacheManager(cache_dir=tmp_path / "cache", db_path=str(tmp_path / "api.db"))
    monkeypatch.setattr(tts_cache_manager, "_tts_cache_manager_instance", cache)
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        client.portal.call(_put, cache, "line", 2000)
        stats = client.get("/api/cache/stats").json()
        assert (stats["total_files"], stats["total_size_bytes"], stats["hit_rate_percent"]) == (1, 2000, 0.0)
        cleared = client.post("/api/cache/clear").json()
        assert (cleared["status"], cleared["deleted_files"]) == ("cleared", 1)
        assert client.get("/api/cache/stats").json()["total_files"] == 0
