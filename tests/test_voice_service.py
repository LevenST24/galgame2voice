import asyncio
from typing import AsyncGenerator
from unittest.mock import AsyncMock, patch
import aiosqlite
import pytest

from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.character_voice_catalog import get_character_voice_catalog
from galgame2voice.services.voice_manager import VoiceManager
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.tts_scheduler import get_tts_scheduler, TtsPriority
from galgame2voice.services.tts_cache_manager import get_tts_cache_manager


@pytest.fixture
async def mock_client(temp_db_path):
    from galgame2voice.database import crud
    from galgame2voice.database.models import VoiceProfileCreate

    async with get_db(temp_db_path) as conn:
        profile = await crud.create_voice_profile(conn, VoiceProfileCreate(
            name="流式测试音色", gpt_weights_path="models/mock.ckpt", sovits_weights_path="models/mock.pth",
            ref_audio_path="ref/test.wav", prompt_text="テスト", prompt_lang="ja",
        ))
    assert profile.id == 1
    client = AsyncMock(spec=GptSovitsClient)
    client.current_refer_audio = "ref/test.wav"
    client.is_healthy = AsyncMock(return_value=True)

    stream_call_count = 0

    async def mock_stream_tts(text, options=None, chunk_size=4096) -> AsyncGenerator[bytes, None]:
        nonlocal stream_call_count
        stream_call_count += 1
        yield b"RIFF" + b"\x00" * 40
        yield b"DATA" + b"\x01\x02\x03\x04"
        yield b"EXTRA" + b"\x05\x06\x07\x08"

    client.stream_tts = mock_stream_tts
    client.get_stream_calls = lambda: stream_call_count
    return client


async def _cached_manager(mock_client, temp_db_path, cache_dir):
    cache_mgr = get_tts_cache_manager(cache_dir=str(cache_dir), db_path=temp_db_path)
    await cache_mgr.clear()
    vm = VoiceManager(gpt_sovits_client_or_server=mock_client, db_path=temp_db_path)
    vm.tts_service.cache_manager = cache_mgr
    return vm, cache_mgr


async def _cached_audio(vm, cache_mgr, text, options):
    resolved = await vm.tts_service._populate_voice_profile_opts(dict(options))
    resolved = vm.tts_service._sanitize_dynamic_voice_options(resolved, text=text)
    return await cache_mgr.get(cache_mgr.compute_cache_key(text, options=resolved)[0])


@pytest.mark.asyncio
async def test_stream_tts_cache_miss_routes_scheduler_and_populates_cache(temp_db_path, mock_client, tmp_path):
    vm, cache_mgr = await _cached_manager(mock_client, temp_db_path, tmp_path / "cache")
    text = "テスト音声ストリーミングです。"
    options = {"voice_profile_id": 1, "prompt_lang": "ja", "text_lang": "ja"}
    full_miss_audio = b"".join([chunk async for chunk in vm.stream_tts(text, options=options)])
    assert full_miss_audio.startswith(b"RIFF")
    assert mock_client.get_stream_calls() == 1
    await asyncio.sleep(0.1)  # background cache write
    cached_entry = await _cached_audio(vm, cache_mgr, text, options)
    assert cached_entry is not None
    assert cached_entry[0] == full_miss_audio
    # The second call is a cache hit with no further engine stream.
    assert b"".join([chunk async for chunk in vm.stream_tts(text, options=options)]) == full_miss_audio
    assert mock_client.get_stream_calls() == 1


@pytest.mark.asyncio
async def test_stream_tts_cache_disabled(temp_db_path, mock_client, tmp_path):
    vm, cache_mgr = await _cached_manager(mock_client, temp_db_path, tmp_path / "cache_disabled")
    text, options = "キャッシュ無効化テスト。", {"voice_profile_id": 1}
    chunks = [chunk async for chunk in vm.stream_tts(text, options=options, use_cache=False)]
    assert b"".join(chunks).startswith(b"RIFF")
    assert mock_client.get_stream_calls() == 1
    await asyncio.sleep(0.05)
    assert await _cached_audio(vm, cache_mgr, text, options) is None


@pytest.mark.asyncio
async def test_stream_tts_aborted_not_cached(temp_db_path, mock_client, tmp_path):
    vm, cache_mgr = await _cached_manager(mock_client, temp_db_path, tmp_path / "cache_abort")
    text, options = "中断テスト文章。", {"voice_profile_id": 1}
    async for _ in vm.stream_tts(text, options=options):
        break
    await asyncio.sleep(0.08)
    assert await _cached_audio(vm, cache_mgr, text, options) is None


@pytest.mark.asyncio
async def test_stream_tts_routes_through_scheduler_priority(temp_db_path, mock_client, tmp_path):
    scheduler = get_tts_scheduler()
    scheduler.reset_metrics()

    vm = VoiceManager(gpt_sovits_client_or_server=mock_client, db_path=temp_db_path)
    options = {"_priority": int(TtsPriority.HIGH), "voice_profile_id": 1}

    with patch.object(scheduler, "schedule_stream", wraps=scheduler.schedule_stream) as mock_sched:
        _ = [chunk async for chunk in vm.stream_tts("プライオリティテスト", options=options, use_cache=False)]
        assert mock_sched.called
        assert mock_sched.call_args[1].get("priority") == TtsPriority.HIGH


async def _insert_profile(db_path, profile, is_default):
    async with aiosqlite.connect(db_path) as db:
        cursor = await db.execute(
            "INSERT INTO voice_profiles (name, gpt_weights_path, sovits_weights_path, ref_audio_path, "
            "prompt_text, prompt_lang, is_default) VALUES (?, ?, ?, ?, ?, ?, ?);",
            (*(profile[k] for k in ("name", "gpt_weights_path", "sovits_weights_path", "ref_audio_path",
                                   "prompt_text", "prompt_lang")), is_default),
        )
        await db.commit()
        return cursor.lastrowid


class TestVoiceManagerPersistence:
    @pytest.mark.asyncio
    async def test_switch_profile_by_db_id(self, temp_db_path, mock_gpt_sovits, sample_voice_profile):
        # A schema-only fixture has no singleton settings row; production init does.
        await init_db(temp_db_path)
        manager = VoiceManager(gpt_sovits_client_or_server=mock_gpt_sovits, db_path=temp_db_path)
        profile_id = await _insert_profile(temp_db_path, sample_voice_profile, 1)
        assert await manager.switch_profile(profile_id, persist=True) is True
        assert mock_gpt_sovits.current_gpt_weights == sample_voice_profile["gpt_weights_path"]
        active_prof = await get_character_voice_catalog().get_active_profile(db_factory=lambda: get_db(manager.db_path))
        assert active_prof is not None
        assert active_prof.id == profile_id

    @pytest.mark.asyncio
    async def test_switch_profile_by_name(self, temp_db_path, mock_gpt_sovits, sample_voice_profile):
        manager = VoiceManager(gpt_sovits_client_or_server=mock_gpt_sovits, db_path=temp_db_path)
        await _insert_profile(temp_db_path, sample_voice_profile, 0)
        assert await manager.switch_profile("Arona", persist=False) is True
        assert mock_gpt_sovits.current_gpt_weights == sample_voice_profile["gpt_weights_path"]

    @pytest.mark.asyncio
    async def test_failed_switch_skips_redundant_health_probe(self, temp_db_path, sample_voice_profile):
        client = AsyncMock(spec=GptSovitsClient)
        client.active_profile = None
        client.switch_voice_profile = AsyncMock(return_value=False)
        client.check_health = AsyncMock(return_value={"connected": False})

        manager = VoiceManager(gpt_sovits_client_or_server=client, db_path=temp_db_path)
        assert await manager.switch_profile(sample_voice_profile, persist=False) is False
        client.switch_voice_profile.assert_awaited_once()
        client.check_health.assert_not_awaited()
