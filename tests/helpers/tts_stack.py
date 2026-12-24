"""The real speech service, cache, scheduler and voice database around a fake engine."""

import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

import pytest

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.tts_cache_manager import TtsCacheManager
from galgame2voice.services.tts_scheduler import get_tts_scheduler
from galgame2voice.services.tts_service import TtsService
from tests.helpers.audio import make_test_wav_bytes, write_test_wav

LINE = "こんにちは。"
ENGINE_DEFAULT = {"_pre_resolved": True}  # no voice chosen: the engine speaks with whatever it has loaded


def voice_wav(amplitude: int, seconds: float = 4.0) -> bytes:
    return make_test_wav_bytes(duration_sec=seconds, sample_rate=8000, amplitude=amplitude)


class FakeEngine:
    """Returns `audio`, after raising the `failures`; while `release` is unset every synthesis waits."""

    def __init__(self):
        self.base_url = "http://engine-one.test"
        self.current_refer_audio = self.current_gpt_weights = self.current_sovits_weights = None
        self.audio, self.calls, self.failures = voice_wav(200), [], []
        self.started, self.release = asyncio.Event(), asyncio.Event()
        self.release.set()

    async def synthesize(self, text, options=None):
        self.calls.append((text, options))
        self.started.set()
        await self.release.wait()
        if self.failures:
            raise self.failures.pop()
        return self.audio

    async def stream_tts(self, text, options=None, chunk_size=4096):
        audio = await self.synthesize(text, options)
        for start in range(0, len(audio), chunk_size):
            yield audio[start:start + chunk_size]


async def speak(service, mode, options=None, text=LINE, **kwargs) -> bytes:
    """The audio of one line through each of the three ways the app asks for it."""
    options = dict(ENGINE_DEFAULT if options is None else options)
    if mode == "bytes":
        return await service.synthesize(text, options, **kwargs)
    if mode == "file":
        return (await service.synthesize_to_file(text, options, **kwargs))[1].read_bytes()
    return b"".join([part async for part in service.stream_tts(text, options, **kwargs)])


@asynccontextmanager
async def open_stack(tmp_path, monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    CharacterManager.reset_instance()
    pack = tmp_path / "characters" / "hero"
    emotions = {"joy": "うれしい", "neutral": "ふつう", "sorrow": "かなしい"}
    for index, name in enumerate(emotions, start=1):
        write_test_wav(pack / f"{name}.wav", duration_sec=4, sample_rate=8000, amplitude=index)
    for name in ("one.ckpt", "two.ckpt", "voice.pth"):
        (pack / name).write_bytes(b"synthetic model marker")
    (pack / "manifest.json").write_text(json.dumps({
        "id": "hero", "name": "Hero", "gpt_weights": "one.ckpt", "sovits_weights": "voice.pth",
        "emotions": {name: {"audio": f"{name}.wav", "text": text, "lang": "ja"} for name, text in emotions.items()},
    }, ensure_ascii=False), encoding="utf-8")
    db = tmp_path / "voices.db"
    await init_db(db)
    async with get_db(db) as conn:
        await CharacterManager.get_instance().sync_with_db(conn)
        await conn.commit()
        profile = next(p for p in await crud.list_voice_profiles(conn) if p.name == "Hero")
    monkeypatch.setattr("galgame2voice.services.tts_scheduler._GLOBAL_TTS_SCHEDULER", None)
    engine, scheduler = FakeEngine(), get_tts_scheduler()
    cache = TtsCacheManager(cache_dir=tmp_path / "audio/cache", db_path=str(db), max_mem_mb=1)
    service = TtsService(client=engine, cache_manager=cache, audio_dir=tmp_path / "audio")
    try:
        yield SimpleNamespace(root=tmp_path, pack=pack, db=db, profile=profile, engine=engine, scheduler=scheduler,
                              cache=cache, service=service, audio_dir=tmp_path / "audio")
    finally:
        engine.release.set()
        await scheduler.aclose()
        await cache.aclose()
        CharacterManager.reset_instance()


@pytest.fixture
async def tts(tmp_path, monkeypatch):
    async with open_stack(tmp_path, monkeypatch) as stack:
        yield stack
