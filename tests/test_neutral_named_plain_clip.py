"""A pack whose plain clip is keyed "neutral" (joy/anger/sorrow/fun/neutral naming) must voice plain lines with it."""
import pytest

from galgame2voice.database import crud
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.tts_cache_manager import TtsCacheManager
from galgame2voice.services.tts_scheduler import TtsScheduler
from galgame2voice.services.tts_service import TtsService
from tests.test_voice_emotion_references import MockEngine, _create_character_package, _emo, _same_path, _setup_env


@pytest.mark.asyncio
async def test_plain_line_uses_neutral_clip_not_first_listed_clip(tmp_path, monkeypatch):
    _setup_env(tmp_path, monkeypatch)
    emotions = {
        "joy": _emo("joy.wav", "うれしいセリフです"),
        "neutral": _emo("neutral.wav", "ふつうのセリフです"),
        "sorrow": _emo("sorrow.wav", "かなしいセリフです"),
    }
    pkg = _create_character_package(tmp_path, "joychar", "JoyChar", emotions)
    db_path = str(tmp_path / "test.db")
    await init_db(db_path)
    async with get_db(db_path) as conn:
        await CharacterManager.get_instance().sync_with_db(conn)
        await conn.commit()
        profile = next(p for p in await crud.list_voice_profiles(conn) if p.name == "JoyChar")

    engine = MockEngine()
    client = GptSovitsClient(server=engine)
    scheduler = TtsScheduler()
    cache = TtsCacheManager(cache_dir=tmp_path / "cache", db_path=db_path)
    try:
        monkeypatch.setattr("galgame2voice.services.tts_service.get_tts_scheduler", lambda: scheduler)
        tts = TtsService(client=client, cache_manager=cache, db_path=db_path, audio_dir=tmp_path / "audio")
        # A chat line's emotion is always one of the seven canonical names; a plain line is "gentle".
        for emotion, wav in (("happy", "joy.wav"), ("sad", "sorrow.wav"), ("gentle", "neutral.wav")):
            await tts.synthesize("こんにちは。", options={
                "voice_profile_id": profile.id, "ai_adaptive_voice": True, "emotion": emotion,
            }, use_cache=False)
            sent = engine.tts_calls[-1]
            assert _same_path(sent["ref_audio_path"], pkg / wav), (emotion, sent["ref_audio_path"])
            assert sent["prompt_text"] == emotions[wav[:-4]]["text"]
    finally:
        await scheduler.aclose()
        await cache.aclose()
        await client.aclose()
