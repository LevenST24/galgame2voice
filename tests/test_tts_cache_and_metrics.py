import asyncio
import io
import struct
import time
import wave
from typing import Any

import pytest
from fastapi.testclient import TestClient

import galgame2voice.services.metrics_collector as mc_mod
import galgame2voice.services.tts_cache_manager as tc_mod
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import app
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.metrics_collector import MetricsCollector
from galgame2voice.services.tts_cache_manager import TtsCacheManager
from galgame2voice.services.tts_service import TtsService


def make_test_wav_bytes(duration_sec: float = 0.5, sample_rate: int = 32000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(b"".join(
            struct.pack("<h", 3000 if (i // 100) % 2 == 0 else -3000) for i in range(int(sample_rate * duration_sec))
        ))
    return buf.getvalue()


class MockGptSovitsForCache:
    def __init__(self):
        self.call_count = 0
        self.current_refer_audio = "siki.ogg"

    async def synthesize(self, text: str, options: Any = None) -> bytes:
        self.call_count += 1
        await asyncio.sleep(0.01)
        return make_test_wav_bytes(duration_sec=0.2)

    async def stream_tts(self, text: str, options: Any = None, chunk_size: int = 4096):
        self.call_count += 1
        data = make_test_wav_bytes(duration_sec=0.2)
        for i in range(0, len(data), chunk_size):
            yield data[i:i + chunk_size]


async def _cache_stack(tmp_path, **mgr_kwargs):
    db_p = tmp_path / "cache_test.db"
    await init_db(db_p)
    mgr = TtsCacheManager(cache_dir=tmp_path / "audio" / "cache", db_path=str(db_p), **mgr_kwargs)
    client = MockGptSovitsForCache()
    return db_p, mgr, client, TtsService(client=client, audio_dir=tmp_path / "audio", cache_manager=mgr)


async def _put_text(mgr, text, data):
    key, clean, params_hash = mgr.compute_cache_key(text)
    await mgr.put(key, text, clean, 1, params_hash, data)
    return key


def test_canonical_hash_key_determinism(tmp_path):
    mgr = TtsCacheManager(cache_dir=tmp_path / "cache", db_path=str(tmp_path / "test.db"))
    opts1 = {"speed_factor": 1.0, "temperature": 1.0, "top_k": 15, "top_p": 1.0}
    opts2 = {"top_p": 1.0, "speed_factor": 1.0, "top_k": 15, "temperature": 1.0}
    k1, clean1, p1 = mgr.compute_cache_key("こんにちは！", options=opts1)
    k2, clean2, p2 = mgr.compute_cache_key("こんにちは！", options=opts2)
    assert k1 == k2
    assert clean1 == clean2 == "こんにちは！"
    assert p1 == p2
    for variant in ("   こんにちは！   ", "\t\nこんにちは！\n\r", "  \t  こんにちは！  \t  "):
        assert mgr.compute_cache_key(variant, options=opts1)[:2] == (k1, "こんにちは！")


def test_canonical_hash_sensitivity_to_text_and_params(tmp_path):
    mgr = TtsCacheManager(cache_dir=tmp_path / "cache", db_path=str(tmp_path / "test.db"))
    base_opts = {"speed_factor": 1.0, "temperature": 1.0, "top_k": 15}
    k_base = mgr.compute_cache_key("こんにちは", options=base_opts)[0]
    assert k_base != mgr.compute_cache_key("こんばんは", options=base_opts)[0]
    assert k_base != mgr.compute_cache_key("こんにちは", options={**base_opts, "speed_factor": 1.2})[0]
    assert k_base != mgr.compute_cache_key("こんにちは", options={**base_opts, "temperature": 0.8})[0]


# Asserts sub-50ms single-shot cache hit wall-clock latency; sensitive to multi-worker disk/CPU contention.
@pytest.mark.serial
@pytest.mark.wall_clock
@pytest.mark.asyncio
async def test_cache_hit_and_miss_lifecycle(tmp_path):
    _, mgr, mock_client, tts_svc = await _cache_stack(tmp_path)
    text = "先生、今日もお疲れ様です。"
    audio1 = await tts_svc.synthesize(text)
    assert len(audio1) > 0
    assert mock_client.call_count == 1

    t0 = time.perf_counter()
    audio2 = await tts_svc.synthesize(text)
    hit_latency_ms = (time.perf_counter() - t0) * 1000.0
    assert audio1 == audio2
    assert mock_client.call_count == 1
    assert hit_latency_ms < 50.0, f"Cache hit took too long: {hit_latency_ms:.2f}ms (must be < 50ms)"

    stats = await mgr.get_stats()
    assert stats["total_files"] == 1
    assert stats["total_hits"] >= 1
    assert stats["hit_rate_percent"] > 0


@pytest.mark.asyncio
async def test_corrupt_file_auto_recovery(tmp_path):
    _, mgr, mock_client, tts_svc = await _cache_stack(tmp_path)
    text = "異常検知テストです。"
    _url, path, _ = await tts_svc.synthesize_to_file(text)
    assert mock_client.call_count == 1
    assert path.is_file()
    path.write_bytes(b"")
    mgr._mem_cache_discard(path.stem)

    assert len(await tts_svc.synthesize(text)) > 0
    assert mock_client.call_count == 2


@pytest.mark.asyncio
async def test_lru_pruning_by_entry_limit(tmp_path):
    db_p, mgr, _, _ = await _cache_stack(tmp_path, max_entries=100, max_cache_mb=100)
    cache_dir = tmp_path / "audio" / "cache"
    keys = [await _put_text(mgr, f"台詞_{i}", make_test_wav_bytes(duration_sec=0.1)) for i in range(10)]
    await mgr.aclose()
    assert (await mgr.get_stats())["total_files"] == 10

    # Key 0 is old by insert order but touched again; keys 1-6 stay old; keys 7-9 are newest.
    async with get_db(db_p) as conn:
        for i, key in enumerate(keys):
            stamp_sql = "datetime('now')" if i == 0 or i >= 7 else "datetime('now', '-100 seconds')"
            await conn.execute(
                f"UPDATE tts_cache_entries SET last_accessed_at = {stamp_sql} WHERE cache_key = ?", (key,)
            )
        await conn.commit()

    # Limit 5 targets 80% = 4.
    assert await mgr.prune(max_entries=5) == 6
    assert (await mgr.get_stats())["total_files"] == 4
    for key in keys[1:7]:
        assert await mgr.get(key) is None
        assert not (cache_dir / f"{key}.wav").exists()
    for key in (keys[0], *keys[7:]):
        hit = await mgr.get(key)
        assert hit is not None and len(hit[0]) > 0
        assert (cache_dir / f"{key}.wav").exists()
    await mgr.aclose()


@pytest.mark.asyncio
async def test_lru_pruning_by_size_watermark(tmp_path):
    _, mgr, _, _ = await _cache_stack(tmp_path, max_entries=10000, max_cache_mb=100)
    for i in range(15):
        await _put_text(mgr, f"ロング台詞_{i:03d}", b"B" * 100_000)
    await mgr.aclose()
    assert (await mgr.get_stats())["total_size_bytes"] > 1024 * 1024

    assert await mgr.prune(max_mb=1) > 0
    assert (await mgr.get_stats())["total_size_bytes"] <= int(1 * 1024 * 1024 * 0.8)
    await mgr.aclose()


@pytest.mark.asyncio
async def test_cache_clear_action(tmp_path):
    _, mgr, _, _ = await _cache_stack(tmp_path)
    keys = [await _put_text(mgr, f"テキスト_{i}", make_test_wav_bytes(duration_sec=0.1)) for i in range(3)]
    assert (await mgr.get_stats())["total_files"] == 3

    deleted, _freed_mb = await mgr.clear()
    assert deleted == 3
    assert await mgr.get(keys[0]) is None
    stats_after = await mgr.get_stats()
    assert stats_after["total_files"] == 0
    assert stats_after["total_size_mb"] == 0.0
    # get_stats() has no memory-byte field; a counter that was not reset only shows here.
    assert mgr._mem_bytes_total == sum(len(v) for v in mgr._mem_cache.values()) == 0
    await mgr.aclose()


@pytest.mark.parametrize(
    "provider,model,prompt,completion,usd,cny",
    [
        ("deepseek", "deepseek-chat", 1_000_000, 1_000_000, 0.42, round(0.42 * 7.20, 2)),
        ("openai", "gpt-4o-mini", 500_000, 500_000, 0.375, None),
        ("gemini", "gemini-1.5-flash", 1_000_000, 0, 0.075, None),
        ("gemini", "gemini-3.8-flash", 1_000_000, 2_000_000, 8.25, None),
        ("gemini", "gemini-3.5-flash-lite", 1_000_000, 2_000_000, 5.30, None),
        ("xai", "grok-4.7", 1_000_000, 2_000_000, 14.00, None),
        ("xai", "grok-4.20-0309-non-reasoning", 1_000_000, 2_000_000, 6.25, None),
    ],
)
def test_pricing_calculation_rounded(tmp_path, provider, model, prompt, completion, usd, cny):
    cost_usd, cost_cny = MetricsCollector(db_path=str(tmp_path / "m.db")).calculate_cost(
        provider, model, prompt, completion
    )
    assert round(cost_usd, 4) == usd
    if cny is not None:
        assert round(cost_cny, 2) == cny


@pytest.mark.parametrize(
    "provider,model,prompt,completion,usd,cny",
    [
        # Unknown provider and unknown model use the documented fallback rates.
        ("unknown_ai_provider", "super_model_v1", 1_000_000, 1_000_000, 0.75, round(0.75 * 7.20, 4)),
        ("openai", "gpt-future-99", 1_000_000, 1_000_000, 0.75, None),
        ("anthropic", "claude-future-x", 1_000_000, 1_000_000, 18.0, None),
        ("", "", 1_000_000, 1_000_000, 0.75, None),
        (None, None, 1_000_000, 1_000_000, 0.75, None),
        ("deepseek", "deepseek-chat", 1_000_000_000, 500_000_000, 280.0, round(280.0 * 7.20, 4)),
        ("deepseek", "deepseek-chat", 0, 0, 0.0, 0.0),
        # Negative and missing token counts must not produce a negative bill.
        ("deepseek", "deepseek-chat", -50, -100, 0.0, 0.0),
        ("deepseek", "deepseek-chat", None, None, 0.0, 0.0),
    ],
)
def test_pricing_calculation_exact(tmp_path, provider, model, prompt, completion, usd, cny):
    cost_usd, cost_cny = MetricsCollector(db_path=str(tmp_path / "m.db")).calculate_cost(
        provider, model, prompt, completion
    )
    assert cost_usd == usd
    if cny is not None:
        assert cost_cny == cny


@pytest.mark.asyncio
async def test_record_metric_rejects_negative_tokens_and_bad_latencies(tmp_path):
    db_p = tmp_path / "defensive_metrics.db"
    await init_db(db_p)
    rec = await MetricsCollector(db_path=str(db_p)).record_metric(
        session_id=None,
        channel=None,
        prompt_tokens=-5,
        completion_tokens=-10,
        ttft_ms="invalid",
        tts_first_chunk_ms=None,
        total_latency_ms="999.5",
    )
    assert rec["prompt_tokens"] == 0
    assert rec["completion_tokens"] == 0
    assert rec["ttft_ms"] == 0.0
    assert rec["total_latency_ms"] == 999.5


@pytest.mark.asyncio
async def test_concurrent_telemetry_recording_exact_sums(tmp_path):
    db_p = tmp_path / "concurrent_telemetry.db"
    await init_db(db_p)
    collector = MetricsCollector(db_path=str(db_p))

    async def record_task(idx: int):
        even = idx % 2 == 0
        return await collector.record_metric(
            session_id=f"sess_{idx}",
            channel="web",
            provider_id="deepseek" if even else "openai",
            model_name="deepseek-chat" if even else "gpt-4o-mini",
            prompt_tokens=1000,
            completion_tokens=400,
            ttft_ms=150.0 + idx,
            tts_first_chunk_ms=200.0 + idx,
            total_latency_ms=600.0 + idx,
            tts_cached_chunks=1 if idx % 3 == 0 else 0,
            tts_generated_chunks=2,
        )

    assert len(await asyncio.gather(*[record_task(i) for i in range(50)])) == 50
    async with get_db(db_p) as conn:
        cur = await conn.execute("SELECT provider_id, COUNT(*) FROM token_usage_metrics GROUP BY provider_id")
        assert dict(await cur.fetchall()) == {"deepseek": 25, "openai": 25}


@pytest.fixture
def api_client(tmp_path):
    db_p = tmp_path / "api_test.db"
    asyncio.run(init_db(db_p))
    tc_mod._tts_cache_manager_instance = TtsCacheManager(cache_dir=tmp_path / "audio" / "cache", db_path=str(db_p))
    mc_mod._metrics_collector_instance = MetricsCollector(db_path=str(db_p))
    yield TestClient(app, base_url="http://127.0.0.1:8080")
    tc_mod._tts_cache_manager_instance = None
    mc_mod._metrics_collector_instance = None


def test_cache_stats_and_clear_api(api_client):
    resp = api_client.get("/api/cache/stats")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_files"] == 0
    assert "total_size_mb" in data
    assert data["hit_rate_percent"] == 0.0

    resp = api_client.post("/api/cache/clear")
    assert resp.status_code == 200
    data = resp.json()
    assert (data["status"], data["deleted_files"], data["freed_mb"]) == ("cleared", 0, 0.0)


@pytest.mark.asyncio
async def test_stream_chat_telemetry_emission(tmp_path):
    from tests.test_chat_streaming_m4 import MockStreamingLLMAdapter

    db_p, _, _, tts_svc = await _cache_stack(tmp_path)
    chat_svc = ChatService(tts_service=tts_svc, db_path=str(db_p), metrics_collector=MetricsCollector(db_path=str(db_p)))
    mock_adapter = MockStreamingLLMAdapter(stream_chunks=[
        '{"chinese": "指挥官，今天也辛苦了！',
        '", "japanese": "指揮官、今日もお疲れ様でした！',
        '"}'
    ])

    async def mock_get_adapter(conn=None, provider_id=None):
        return mock_adapter, "deepseek-chat"

    chat_svc._get_active_llm_adapter = mock_get_adapter
    events = [ev async for ev in chat_svc.stream_chat("你好！", session_id="test_stream_sess")]
    assert len(events) >= 2
    done_event = next(e for e in events if e.get("event") == "done")
    metrics = done_event["data"]["metrics"]
    assert metrics["prompt_tokens"] > 0
    assert metrics["completion_tokens"] > 0
    assert metrics["ttft_ms"] >= 0
    assert metrics["total_latency_ms"] >= 0
    assert metrics["estimated_cost_usd"] >= 0

    async with get_db(db_p) as conn:
        rows = await (await conn.execute("SELECT * FROM token_usage_metrics")).fetchall()
    assert len(rows) >= 1
    assert rows[0]["session_id"] == "test_stream_sess"
    assert rows[0]["model_name"] == "deepseek-chat"
