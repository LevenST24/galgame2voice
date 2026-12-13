import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from galgame2voice.config import get_settings
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.chat_pipelines.tts_pipeline import TtsStreamPipeline
from galgame2voice.services.tts_cache_manager import TtsCacheManager
from galgame2voice.services.tts_service import TtsService, async_get_audio_duration
from galgame2voice.utils.audio_spec import _AUDIO_SPEC_CACHE, AudioSpecCache
from tests.helpers.audio import write_test_wav


def _make_test_wav(file_path: Path, duration_sec: float = 4.0, sample_rate: int = 16000) -> Path:
    return write_test_wav(
        file_path,
        duration_sec=duration_sec,
        sample_rate=sample_rate,
        amplitude=3000,
        waveform="square",
        half_period=100,
    )


def setup_function():
    _AUDIO_SPEC_CACHE.clear()


def test_get_audio_duration_stat_cache(tmp_path):
    for missing in (None, "", tmp_path / "missing.wav"):
        assert TtsService.get_audio_duration(missing) is None
    wav_path = _make_test_wav(tmp_path / "duration_test.wav", duration_sec=4.5)
    dur1 = TtsService.get_audio_duration(wav_path)
    assert dur1 is not None and abs(dur1 - 4.5) < 0.1
    st = wav_path.stat()
    assert (str(wav_path.resolve()), st.st_mtime_ns, st.st_size) in _AUDIO_SPEC_CACHE._cache
    with patch.object(AudioSpecCache, "_probe") as mock_probe:
        assert TtsService.get_audio_duration(wav_path) == dur1
        mock_probe.assert_not_called()
    # Rewriting the file changes size/mtime and forces a re-probe.
    _make_test_wav(wav_path, duration_sec=6.0)
    dur3 = TtsService.get_audio_duration(wav_path)
    assert dur3 is not None and abs(dur3 - 6.0) < 0.1


@pytest.mark.asyncio
async def test_async_get_audio_duration(tmp_path):
    wav_path = _make_test_wav(tmp_path / "async_test.wav", duration_sec=5.0)
    dur = await async_get_audio_duration(wav_path)
    assert dur is not None and abs(dur - 5.0) < 0.1
    assert await TtsService.async_get_audio_duration(wav_path) == dur
    # Cached metadata stays off the event loop and decoding is reused.
    with patch("asyncio.to_thread", wraps=asyncio.to_thread) as mock_thread:
        assert await async_get_audio_duration(wav_path) == dur
        mock_thread.assert_awaited_once()
    for missing in (None, "", tmp_path / "ghost.wav"):
        assert await async_get_audio_duration(missing) is None


@pytest.mark.asyncio
async def test_populate_voice_profile_opts_async_duration(tmp_path):
    valid_wav = _make_test_wav(tmp_path / "ref_valid.wav", duration_sec=4.0)
    invalid_wav = _make_test_wav(tmp_path / "ref_invalid.wav", duration_sec=1.5)
    service = TtsService(client=MagicMock(), audio_dir=tmp_path)
    mock_ctx = MagicMock(
        ref_audio_path=tmp_path / "fallback_ref.wav", prompt_text="fallback prompt", prompt_lang="ja",
        text_lang="ja", profile_id=1, gpt_weights_path=str(tmp_path / "test.ckpt"),
        sovits_weights_path=str(tmp_path / "test.pth"),
    )
    mock_ctx.get_emotion_ref.return_value = None
    with patch("galgame2voice.services.voice_resolver.get_voice_resolver") as mock_get_res:
        mock_get_res.return_value.resolve_context = AsyncMock(return_value=mock_ctx)
        # References inside 3-10s are kept; shorter ones fall back to the profile reference.
        for ref, expected in ((valid_wav, str(valid_wav)), (invalid_wav, str(tmp_path / "fallback_ref.wav"))):
            res = await service._populate_voice_profile_opts({
                "ref_audio_path": str(ref), "voice_profile_id": 1, "ai_adaptive_voice": True, "emotion": "happy",
            })
            assert res.get("ref_audio_path") == expected


class _MockGptSovitsForTest:
    def __init__(self, wav_bytes: bytes):
        self.wav_bytes = wav_bytes
        self.call_count = 0

    async def synthesize(self, text, options=None) -> bytes:
        self.call_count += 1
        return self.wav_bytes


async def _privacy_service(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "privacy_mode", True)
    db_p = tmp_path / "privacy_test.db"
    await init_db(db_p)
    mgr = TtsCacheManager(cache_dir=tmp_path / "audio" / "cache", db_path=str(db_p))
    client = _MockGptSovitsForTest(_make_test_wav(tmp_path / "seed.wav", duration_sec=1.0).read_bytes())
    return db_p, mgr, client, TtsService(client=client, audio_dir=tmp_path / "audio", cache_manager=mgr)


@pytest.mark.asyncio
async def test_privacy_mode_synthesize_to_file_writes_ephemeral_audio(tmp_path, monkeypatch):
    db_p, mgr, client, service = await _privacy_service(tmp_path, monkeypatch)
    size = len(client.wav_bytes)
    text = "こんにちは、マスター。"
    url_path, local_path, count = await service.synthesize_to_file(text, use_cache=True)
    assert url_path.startswith("/audio/")
    assert "/audio/cache/" not in url_path
    assert local_path.is_file()
    assert local_path.stat().st_size == size
    assert count == size
    assert list((tmp_path / "audio" / "cache").glob("*.wav")) == []
    assert not (tmp_path / "audio" / "cache" / "index.json").exists()
    assert (await mgr.get_stats())["total_files"] == 0

    # A repeat re-synthesizes into a distinct ephemeral file instead of hitting the cache.
    url_path2, local_path2, count2 = await service.synthesize_to_file(text, use_cache=True)
    assert url_path2 != "" and url_path2 != url_path
    assert local_path2 != local_path and local_path2.is_file()
    assert count2 == size
    assert client.call_count == 2
    assert (await mgr.get_stats())["total_files"] == 0
    async with get_db(str(db_p)) as conn:
        cursor = await conn.execute("SELECT COUNT(*) FROM tts_cache_entries")
        assert (await cursor.fetchone())[0] == 0


@pytest.mark.asyncio
async def test_privacy_mode_tts_stream_pipeline_chunk(tmp_path, monkeypatch):
    _, _, _, service = await _privacy_service(tmp_path, monkeypatch)
    chunk_data, err = await TtsStreamPipeline(service, "gen_privacy_1").synthesize_chunk(
        "テスト台词です。", 0, options={"_pre_resolved": True}
    )
    assert err is None
    assert chunk_data is not None
    assert chunk_data["audio_url"].startswith("/audio/")
    assert not chunk_data["is_cached"]
    assert Path(chunk_data["local_path"]).is_file()  # noqa: ASYNC240


@pytest.mark.asyncio
async def test_stream_chunk_counts_only_cache_reuse_as_cached(tmp_path, monkeypatch):
    # The cache serves a fresh synthesis under /audio/cache/ too, so the URL
    # alone counted every newly synthesized line as a cache hit.
    monkeypatch.setattr(get_settings(), "privacy_mode", False)
    db_p = tmp_path / "cache_hit.db"
    await init_db(db_p)
    mgr = TtsCacheManager(cache_dir=tmp_path / "audio" / "cache", db_path=str(db_p))
    client = _MockGptSovitsForTest(_make_test_wav(tmp_path / "seed.wav", duration_sec=1.0).read_bytes())
    service = TtsService(client=client, audio_dir=tmp_path / "audio", cache_manager=mgr)
    pipeline = TtsStreamPipeline(service, "gen_cache_hit")
    first, err = await pipeline.synthesize_chunk("はじめまして。", 0, options={"_pre_resolved": True})
    assert err is None and first["audio_url"].startswith("/audio/cache/")
    assert first["is_cached"] is False
    again, err = await pipeline.synthesize_chunk("はじめまして。", 1, options={"_pre_resolved": True})
    assert err is None and again["is_cached"] is True
    assert client.call_count == 1


@pytest.mark.asyncio
async def test_tts_service_bypasses_sqlite_when_pre_resolved():
    opts = {"_pre_resolved": True, "ref_audio_path": "refs/gentle.ogg", "prompt_text": "テストです", "prompt_lang": "ja"}
    with patch("galgame2voice.database.session.get_db") as mock_get_db:
        res = await TtsService()._populate_voice_profile_opts(opts)
        mock_get_db.assert_not_called()
        assert {k: res.get(k) for k in ("ref_audio_path", "prompt_text", "prompt_lang")} == {
            "ref_audio_path": "refs/gentle.ogg", "prompt_text": "テストです", "prompt_lang": "ja",
        }


@pytest.mark.asyncio
async def test_tts_service_memoizes_db_lookups():
    svc = TtsService()
    fake_profile = MagicMock(
        id=42, name="TestChar", prompt_text="テストプロンプト", prompt_lang="ja", text_lang="ja",
        ref_audio_path="refs/test.ogg", speed=1.0, temperature=0.8,
    )
    with patch("galgame2voice.database.session.get_db") as mock_get_db, \
            patch("galgame2voice.database.crud.get_voice_profile", new_callable=AsyncMock) as mock_get_prof:
        mock_get_db.return_value.__aenter__.return_value = AsyncMock()
        mock_get_prof.return_value = fake_profile
        for _ in range(2):
            res = await svc._populate_voice_profile_opts({"voice_profile_id": 42})
            assert res.get("prompt_text") == "テストプロンプト"
            assert mock_get_prof.call_count == 1
