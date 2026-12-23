import asyncio
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from galgame2voice.database import crud
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.tts_cache_manager import TtsCacheManager


@pytest.fixture
async def temp_db_and_cache_dir(tmp_path):
    db_path = str(tmp_path / "test_tts.db")
    cache_dir = tmp_path / "audio_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    await init_db(db_path)
    return db_path, cache_dir


async def _put_text(mgr, text, data):
    key, clean, params_hash = mgr.compute_cache_key(text)
    await mgr.put(key, text, clean, 1, params_hash, data)
    return key


async def _hit_counts(db_path, *keys):
    async with get_db(db_path) as conn:
        return [(await crud.get_tts_cache_entry(conn, key)).hit_count for key in keys]


@pytest.mark.asyncio
async def test_batch_touch_tts_cache_entries_crud(temp_db_and_cache_dir):
    db_path, _ = temp_db_and_cache_dir
    async with get_db(db_path) as conn:
        await crud.upsert_tts_cache_entry(conn, "key1", "hello", "hello", None, "h1", "/audio/cache/key1.wav", 1024)
        await crud.upsert_tts_cache_entry(conn, "key2", "world", "world", None, "h2", "/audio/cache/key2.wav", 2048)
    assert await _hit_counts(db_path, "key1", "key2") == [0, 0]

    for touches, expected in (
        ({"key1": 3, "key2": 5, "nonexistent": 2}, [3, 5]),
        ({"key1": 2}, [5, 5]),
        ({}, [5, 5]),
        ({"key1": 0, "key2": -1}, [5, 5]),
    ):
        async with get_db(db_path) as conn:
            await crud.batch_touch_tts_cache_entries(conn, touches)
        assert await _hit_counts(db_path, "key1", "key2") == expected


@pytest.mark.asyncio
async def test_stream_cached_bounded_chunks_and_memory_caching(temp_db_and_cache_dir):
    db_path, cache_dir = temp_db_and_cache_dir
    mgr = TtsCacheManager(cache_dir=cache_dir, db_path=db_path, max_mem_mb=1)
    audio_data_small = b"X" * 32768
    await mgr.put("key_small", "text", "text", None, "h_small", audio_data_small)
    async with mgr._lock:
        mgr._mem_cache.clear()
        mgr._mem_bytes_total = 0

    chunks = [chunk async for chunk in mgr.stream_cached("key_small", chunk_size=4096)]
    assert all(len(chunk) <= 4096 for chunk in chunks)
    assert b"".join(chunks) == audio_data_small
    assert len(chunks) == 8
    assert mgr._mem_cache["key_small"] == audio_data_small
    assert b"".join([c async for c in mgr.stream_cached("key_small", chunk_size=4096)]) == audio_data_small
    await mgr.aclose()


@pytest.mark.asyncio
async def test_dirty_touches_buffering_and_batch_flushing(temp_db_and_cache_dir):
    db_path, cache_dir = temp_db_and_cache_dir
    mgr = TtsCacheManager(cache_dir=cache_dir, db_path=db_path, max_mem_mb=5)
    await mgr.put("key_a", "txta", "txta", None, "ha", b"AUDIO_DATA")
    await mgr.put("key_b", "txtb", "txtb", None, "hb", b"AUDIO_DATA")
    # The tidy-up after a new voice also flushes; let it end before counting what is buffered.
    await asyncio.gather(*mgr._bg_tasks)
    assert await _hit_counts(db_path, "key_a", "key_b") == [0, 0]

    for _ in range(5):
        await mgr.get("key_a")
    for _ in range(3):
        await mgr.get("key_b")
    async with mgr._lock:
        assert mgr._dirty_touches.get("key_a") == 5
        assert mgr._dirty_touches.get("key_b") == 3
    assert await _hit_counts(db_path, "key_a") == [0]

    await mgr._flush_dirty_touches()
    async with mgr._lock:
        assert len(mgr._dirty_touches) == 0
    assert await _hit_counts(db_path, "key_a", "key_b") == [5, 3]

    for _ in range(2):
        async for _chunk in mgr.stream_cached("key_a", chunk_size=1024):
            pass
    async with mgr._lock:
        assert mgr._dirty_touches.get("key_a") == 2
    await mgr.aclose()
    assert await _hit_counts(db_path, "key_a") == [7]


@pytest.mark.asyncio
async def test_a_flush_waits_for_the_one_already_writing(temp_db_and_cache_dir, monkeypatch):
    """The tidy-up after a new voice flushes too; whoever flushes next must find its counts saved."""
    db_path, cache_dir = temp_db_and_cache_dir
    mgr = TtsCacheManager(cache_dir=cache_dir, db_path=db_path)
    await mgr.put("key_a", "a", "a", None, "ha", b"AUDIO_DATA")
    await asyncio.gather(*mgr._bg_tasks)
    await mgr.get("key_a")
    writing, go_on, write = asyncio.Event(), asyncio.Event(), crud.batch_touch_tts_cache_entries

    async def slow_write(conn, touches):
        writing.set()
        await go_on.wait()
        await write(conn, touches)

    monkeypatch.setattr(crud, "batch_touch_tts_cache_entries", slow_write)
    first = asyncio.create_task(mgr._flush_dirty_touches())
    await writing.wait()
    second = asyncio.create_task(mgr._flush_dirty_touches())
    done, _ = await asyncio.wait({second}, timeout=0.05)
    go_on.set()
    await asyncio.gather(first, second)
    assert not done
    assert await _hit_counts(db_path, "key_a") == [1]
    await mgr.aclose()


@pytest.mark.asyncio
async def test_get_stats_flushes_dirty_touches(temp_db_and_cache_dir):
    db_path, cache_dir = temp_db_and_cache_dir
    mgr = TtsCacheManager(cache_dir=cache_dir, db_path=db_path)
    await mgr.put("key_stat", "stat", "stat", None, "h_stat", b"STAT_DATA")
    await mgr.get("key_stat")
    await mgr.get("key_stat")
    stats = await mgr.get_stats()
    assert stats["db_hits"] == 2
    assert stats["memory_hits"] == 2
    await mgr.aclose()


@pytest.mark.asyncio
async def test_memory_lru_access_order_evicts_cold_key(temp_db_and_cache_dir):
    db_path, cache_dir = temp_db_and_cache_dir
    mgr = TtsCacheManager(cache_dir=cache_dir, db_path=db_path, max_mem_entries=3)
    payloads = [b"DATA_" + bytes([i]) for i in range(3)] + [b"DATA_3"]
    keys = [await _put_text(mgr, f"entry_{i}", payloads[i]) for i in range(3)]
    await mgr.get(keys[0])
    keys.append(await _put_text(mgr, "entry_3", payloads[3]))

    # Disk still holds every key, so get() would hide memory eviction.
    for key in keys:
        (cache_dir / f"{key}.wav").unlink()
    assert await mgr.get(keys[1]) is None
    for i in (0, 2, 3):
        assert (await mgr.get(keys[i]))[0] == payloads[i]
    await mgr.aclose()


@pytest.mark.asyncio
async def test_memory_byte_budget_matches_cached_lengths(temp_db_and_cache_dir):
    db_path, cache_dir = temp_db_and_cache_dir
    mgr = TtsCacheManager(cache_dir=cache_dir, db_path=db_path, max_mem_entries=100)
    mgr.max_mem_bytes = 1500
    payload = b"B" * 500
    keys = [await _put_text(mgr, f"byte_item_{i}", payload) for i in range(5)]
    for key in keys:
        (cache_dir / f"{key}.wav").unlink()

    assert [await mgr.get(key) for key in keys[:2]] == [None, None]
    for key in keys[2:]:
        assert (await mgr.get(key))[0] == payload
    assert len(mgr._mem_cache) <= 3
    assert mgr._mem_bytes_total <= 1500
    assert mgr._mem_bytes_total == sum(len(v) for v in mgr._mem_cache.values())
    await mgr.aclose()


@pytest.mark.asyncio
async def test_zero_byte_disk_file_is_unlinked_and_counts_one_miss(temp_db_and_cache_dir):
    db_path, cache_dir = temp_db_and_cache_dir
    mgr = TtsCacheManager(cache_dir=cache_dir, db_path=db_path)
    text = "zero_byte_sentence"
    key = await _put_text(mgr, text, b"ORIGINAL_VALID_AUDIO")
    disk_file = cache_dir / f"{key}.wav"
    disk_file.write_bytes(b"")
    mgr._mem_cache_discard(key)

    assert await mgr.get(key) is None
    assert not disk_file.exists()
    assert (await mgr.get_stats())["total_misses"] == 1

    await _put_text(mgr, text, b"RECOVERED_AUDIO")
    assert await mgr.get(key) == (b"RECOVERED_AUDIO", f"/audio/cache/{key}.wav", len(b"RECOVERED_AUDIO"))
    await mgr.aclose()


@pytest.mark.asyncio
async def test_unreadable_disk_cache_counts_one_miss(temp_db_and_cache_dir):
    db_path, cache_dir = temp_db_and_cache_dir
    mgr = TtsCacheManager(cache_dir=cache_dir, db_path=db_path)
    key = await _put_text(mgr, "unreadable_disk_sector", b"VALID_AUDIO")
    mgr._mem_cache_discard(key)
    with patch.object(Path, "read_bytes", side_effect=OSError("Disk read error")):
        assert await mgr.get(key) is None
    assert (await mgr.get_stats())["total_misses"] == 1
    await mgr.aclose()


@pytest.mark.asyncio
async def test_concurrent_distinct_keys_keep_counter_and_file_count(temp_db_and_cache_dir):
    db_path, cache_dir = temp_db_and_cache_dir
    mgr = TtsCacheManager(cache_dir=cache_dir, db_path=db_path, max_mem_entries=128)

    async def worker(worker_id: int):
        for i in range(20):
            data = f"AUDIO_{worker_id}_{i}".encode("utf-8") * 50
            key = await _put_text(mgr, f"task_{worker_id}_line_{i}", data)
            hit = await mgr.get(key)
            assert hit is not None and hit[0] == data

    await asyncio.gather(*[asyncio.create_task(worker(i)) for i in range(50)])
    await mgr.aclose()
    assert mgr._mem_bytes_total == sum(len(v) for v in mgr._mem_cache.values())
    stats = await mgr.get_stats()
    assert stats["total_files"] == 1000
    assert stats["total_hits"] >= 1000
    await mgr.aclose()


@pytest.mark.asyncio
async def test_concurrent_shared_key_overwrites_do_not_raise(temp_db_and_cache_dir):
    db_path, cache_dir = temp_db_and_cache_dir
    mgr = TtsCacheManager(cache_dir=cache_dir, db_path=db_path, max_mem_entries=64)

    async def worker(worker_id: int):
        for i in range(10):
            data = f"WORKER_{worker_id}_HOT_{i % 5}".encode("utf-8") * 50
            assert await mgr.get(await _put_text(mgr, f"hot_key_{i % 5}", data)) is not None

    await asyncio.gather(*[asyncio.create_task(worker(i)) for i in range(50)])
    await mgr.aclose()


@pytest.mark.asyncio
async def test_burst_put_and_prune_stays_within_entry_bound(temp_db_and_cache_dir):
    db_path, cache_dir = temp_db_and_cache_dir
    mgr = TtsCacheManager(cache_dir=cache_dir, db_path=db_path, max_cache_mb=1, max_entries=5)

    async def worker(idx: int):
        key = await _put_text(mgr, f"Burst Test Audio Sentence {idx}", b"RIFF" + b"\x00" * 200000)
        assert await mgr.get(key) is not None

    await asyncio.gather(*[worker(i) for i in range(20)])
    await mgr.aclose()
    assert (await mgr.get_stats())["total_files"] <= 10


@pytest.mark.asyncio
async def test_concurrent_get_throttle_mutation(temp_db_and_cache_dir):
    db_path, cache_dir = temp_db_and_cache_dir
    manager = TtsCacheManager(cache_dir=cache_dir, db_path=db_path, max_mem_entries=32)
    for i in range(10):
        await manager.put(f"key_{i}", f"text_{i}", f"text_{i}", 1, "hash", b"RIFF....data....")

    async def reader(idx: int):
        for step in range(50):
            await manager.get(f"key_{step % 150}")

    await asyncio.gather(*[asyncio.create_task(reader(i)) for i in range(30)])
    await manager.aclose()


@pytest.mark.asyncio
async def test_prune_one_call_drains_past_single_batch(temp_db_and_cache_dir):
    db_path, cache_dir = temp_db_and_cache_dir
    mgr = TtsCacheManager(cache_dir=cache_dir, db_path=db_path, max_entries=5000, max_cache_mb=1024)
    payload = b"RIFF" + b"\x00" * 16
    async with get_db(db_path) as conn:
        for i in range(250):
            file_path = cache_dir / f"batch_{i}.wav"
            file_path.write_bytes(payload)
            await crud.upsert_tts_cache_entry(
                conn, f"batch_{i}", f"text_{i}", f"text_{i}", 1, "h", str(file_path), len(payload)
            )
    await mgr.aclose()

    assert await mgr.prune(max_entries=10, max_mb=1024) == 242
    assert (await mgr.get_stats())["total_files"] == 8
    await mgr.aclose()


@pytest.mark.asyncio
async def test_prune_drops_rows_whose_cache_files_are_already_missing(temp_db_and_cache_dir):
    db_path, cache_dir = temp_db_and_cache_dir
    mgr = TtsCacheManager(cache_dir=cache_dir, db_path=db_path, max_entries=100)
    keys = [await _put_text(mgr, f"ファイル_{i}", b"RIFF" + bytes([i])) for i in range(15)]
    for key in keys[:5]:
        (cache_dir / f"{key}.wav").unlink()
    await mgr.aclose()
    async with get_db(db_path) as conn:
        for key in keys[:5]:
            await conn.execute(
                "UPDATE tts_cache_entries SET last_accessed_at = datetime('now', '-1 day') WHERE cache_key = ?",
                (key,),
            )
        await conn.commit()

    assert await mgr.prune(max_entries=10) == 7
    assert (await mgr.get_stats())["total_files"] == 8
    async with get_db(db_path) as conn:
        for key in keys[:5]:
            assert await crud.get_tts_cache_entry(conn, key) is None
            assert await mgr.get(key) is None
    await mgr.aclose()


@pytest.mark.asyncio
async def test_clear_concurrent_with_put_does_not_raise(temp_db_and_cache_dir):
    db_path, cache_dir = temp_db_and_cache_dir
    mgr = TtsCacheManager(cache_dir=cache_dir, db_path=db_path, max_cache_mb=10, max_entries=50)

    async def put_task(i: int):
        await mgr.put(f"key_{i}", f"text_{i}", f"clean_{i}", 1, f"hash_{i}", b"RIFF" + b"\x00" * 200 + bytes([i % 256]))

    async def clear_task():
        await asyncio.sleep(0.01)
        return await mgr.clear()

    await asyncio.gather(*[put_task(i) for i in range(15)], clear_task(), clear_task())
    stats = await mgr.get_stats()
    assert stats["total_files"] >= 0
    assert stats["hit_rate_percent"] >= 0.0
    await mgr.aclose()


@pytest.mark.asyncio
async def test_put_database_failure_does_not_leave_a_memory_hit(temp_db_and_cache_dir):
    db_path, cache_dir = temp_db_and_cache_dir
    mgr = TtsCacheManager(cache_dir=cache_dir, db_path=db_path)
    with patch(
        "galgame2voice.database.crud.upsert_tts_cache_entry",
        side_effect=RuntimeError("Disk write simulated DB failure"),
    ):
        with pytest.raises(RuntimeError, match="Disk write simulated DB failure"):
            await mgr.put("fail_key_xyz", "fail text", "fail", 1, "hash_bad", b"RIFF" + b"\x00" * 200)
    assert await mgr.get("fail_key_xyz") is None
    await mgr.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt_bytes", [
    b"RIFF" + (4000).to_bytes(4, "little") + b"WAVE" + b"\x00" * 88,
    b"RIFF" + (12).to_bytes(4, "little") + b"WAVEfmt ",
    b"\x00" * 128,
])
async def test_corrupt_or_truncated_wav_cache_is_discarded_and_recovers(temp_db_and_cache_dir, corrupt_bytes):
    db_path, cache_dir = temp_db_and_cache_dir
    mgr = TtsCacheManager(cache_dir=cache_dir, db_path=db_path)
    key, clean, params_hash = mgr.compute_cache_key("damaged_wav_line")
    disk_file = cache_dir / f"{key}.wav"
    for mode in ("file", "bytes", "stream"):
        disk_file.write_bytes(corrupt_bytes)
        mgr._mem_cache_discard(key)
        if mode == "file":
            assert await mgr.get_file(key) is None
        elif mode == "bytes":
            assert await mgr.get(key) is None
        else:
            assert [c async for c in mgr.stream_cached(key, record_miss=True)] == []
        assert not disk_file.exists()
        assert key not in mgr._mem_cache
    valid_wav = b"RIFF" + (40).to_bytes(4, "little") + b"WAVE" + b"\x01" * 36
    await mgr.put(key, "damaged_wav_line", clean, 1, params_hash, valid_wav)
    assert (await mgr.get_file(key))[2] == len(valid_wav)
    assert (await mgr.get(key))[0] == valid_wav
    await mgr.aclose()


def test_touch_throttle_hard_cap_prunes_oldest_fresh_entries(tmp_path):
    """Under high key churn within 60s, the throttle map drops expired keys and prunes oldest fresh entries."""
    mgr = TtsCacheManager(cache_dir=tmp_path / "cache", db_path=str(tmp_path / "tts.db"), max_mem_entries=32)
    now = time.time()
    mgr._touch_throttle["stale"] = now - 120.0
    for i in range(132):
        mgr._touch_throttle[f"k{i}"] = now - 10.0 + i * 0.01

    assert mgr._throttle_touch("brand_new") is True
    assert "stale" not in mgr._touch_throttle
    assert "brand_new" in mgr._touch_throttle
    assert len(mgr._touch_throttle) == 129
    for i in range(4):
        assert f"k{i}" not in mgr._touch_throttle
    for i in range(4, 132):
        assert f"k{i}" in mgr._touch_throttle
    assert mgr._throttle_touch("brand_new") is False


def test_tts_cache_manager_stays_compact() -> None:
    svc_dir = Path(__file__).resolve().parents[1] / "galgame2voice" / "services"
    assert len((svc_dir / "tts_cache_manager.py").read_text(encoding="utf-8").splitlines()) < 950
    assert len((svc_dir / "tts_cache_key.py").read_text(encoding="utf-8").splitlines()) < 300


@pytest.mark.asyncio
async def test_tts_cache_manager_offloads_mkdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    cache_dir = tmp_path / "missing_cache_dir"
    db_path = tmp_path / "cache.db"
    from galgame2voice.database.session import init_db
    await init_db(db_path)

    event_loop_tid = threading.get_ident()
    mkdir_tids: list[int] = []
    orig_mkdir = Path.mkdir

    def spy_mkdir(self, *args, **kwargs):
        if self == cache_dir:
            mkdir_tids.append(threading.get_ident())
        return orig_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", spy_mkdir)
    mgr = TtsCacheManager(cache_dir=cache_dir, db_path=db_path)
    try:
        key, clean, params_hash = mgr.compute_cache_key("テスト")
        await mgr.put(key, "テスト", clean, 1, params_hash, b"RIFF" + b"\x00" * 44)
        assert cache_dir.is_dir()
        assert mkdir_tids and all(tid != event_loop_tid for tid in mkdir_tids)
    finally:
        await mgr.aclose()
