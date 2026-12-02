"""Streamed speech must not mix a turn's stale profile with newer weights."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import wave

import pytest

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate, VoiceProfileUpdate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services import voice_resolver
from galgame2voice.services.character_voice_catalog import get_character_voice_catalog
from galgame2voice.services.chat_pipelines.tts_pipeline import TtsStreamPipeline
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.tts_cache_manager import _extract_voice_profile_cache_fields
from galgame2voice.services.tts_options import resolve_tts_options
from galgame2voice.services.tts_service import TtsService
from galgame2voice.services.voice_manager import VoiceManager


def make_wave(path, frames=8000 * 4):
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\x01\x00" * frames)


@pytest.fixture
async def voice(tmp_path, monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    for name in ("old.wav", "new.wav", "custom.wav"):
        make_wave(tmp_path / name)
    for name in ("old.ckpt", "old.pth", "new.ckpt", "new.pth"):
        (tmp_path / name).write_bytes(b"synthetic weights")
    database = tmp_path / "voices.db"
    await init_db(database)
    async with get_db(database) as conn:
        old = await crud.create_voice_profile(conn, VoiceProfileCreate(
            name="SyntheticVoice", gpt_weights_path=str(tmp_path / "old.ckpt"),
            sovits_weights_path=str(tmp_path / "old.pth"), ref_audio_path=str(tmp_path / "old.wav"),
            prompt_text="old transcript", prompt_lang="zh", text_lang="zh",
        ))
        await crud.update_voice_profile(conn, old.id, VoiceProfileUpdate(
            gpt_weights_path=str(tmp_path / "new.ckpt"), sovits_weights_path=str(tmp_path / "new.pth"),
            ref_audio_path=str(tmp_path / "new.wav"), prompt_text="new transcript", prompt_lang="ja", text_lang="ja",
        ))
    service = TtsService(client=SimpleNamespace(server=object()), audio_dir=tmp_path / "audio",
                         cache_manager=SimpleNamespace(db_path=str(database)), db_path=str(database))
    return SimpleNamespace(root=tmp_path, old=old, service=service, pipe=TtsStreamPipeline(service, "synthetic"))


async def _update_old(voice, active=False, **fields):
    async with get_db(voice.root / "voices.db") as conn:
        await crud.update_voice_profile(conn, voice.old.id, VoiceProfileUpdate(**fields))
        if active:
            await crud.set_active_voice_profile(conn, voice.old.id)


def _resolve_chunk(voice, options, text="hello", profile=True):
    prepared = voice.pipe.prepare_chunk_options(options, voice.old if profile else None, 0, text)
    return voice.service._populate_voice_profile_opts(prepared)


async def _patch_context(voice, monkeypatch, **changes):
    context = await voice_resolver.get_voice_resolver().resolve_context(str(voice.root / "voices.db"), profile_id=voice.old.id)
    emotions = changes.pop("emotions", {})
    for key, value in changes.items():
        setattr(context, key, value)
    context.emotions.update(emotions)
    monkeypatch.setattr(voice_resolver, "get_voice_resolver", lambda: SimpleNamespace(resolve_context=AsyncMock(return_value=context)))


@pytest.mark.parametrize("adaptive", [False, True])
async def test_stream_uses_one_current_profile_after_mid_turn_update(voice, adaptive):
    # `old` is the profile captured when the chat turn began; a later edit has
    # committed before this sentence is prepared and the TTS context is read.
    resolved = await _resolve_chunk(voice, {"ai_adaptive_voice": adaptive, "emotion": "no_matching_reference"}, "こんにちは")
    assert Path(resolved["gpt_weights_path"]) == voice.root / "new.ckpt"
    assert Path(resolved["sovits_weights_path"]) == voice.root / "new.pth"
    assert Path(resolved["ref_audio_path"]) == voice.root / "new.wav"
    assert (resolved["prompt_text"], resolved["prompt_lang"], resolved["text_lang"]) == ("new transcript", "ja", "ja")


@pytest.mark.parametrize("aliases", [False, True])
@pytest.mark.parametrize("adaptive", [False, True])
async def test_explicit_reference_override_survives_profile_refresh(voice, aliases, adaptive):
    custom = str(voice.root / "custom.wav")
    explicit = ({"refer_audio_path": custom, "refer_text": "custom transcript", "refer_language": "en", "text_language": "en"}
                if aliases else
                {"ref_audio_path": custom, "prompt_text": "custom transcript", "prompt_lang": "en", "text_lang": "en"})
    resolved = await _resolve_chunk(voice, {**explicit, "ai_adaptive_voice": adaptive, "emotion": "no_matching_reference"})
    engine = resolve_tts_options(resolved)
    assert Path(resolved["gpt_weights_path"]) == voice.root / "new.ckpt"
    assert Path(resolved["sovits_weights_path"]) == voice.root / "new.pth"
    assert Path(engine["ref_audio_path"]) == voice.root / "custom.wav"
    assert (engine["prompt_text"], engine["prompt_lang"], engine["text_lang"]) == ("custom transcript", "en", "en")


@pytest.mark.parametrize("aliases", [False, True])
async def test_reference_only_uses_text_from_the_resolved_profile(voice, aliases):
    # The engine's previously loaded transcript must not be borrowed for a new reference.
    voice.service.client.current_refer_text = "unrelated engine transcript"
    key = "refer_audio_path" if aliases else "ref_audio_path"
    engine = resolve_tts_options(await _resolve_chunk(voice, {key: str(voice.root / "custom.wav"), "ai_adaptive_voice": False}))
    assert Path(engine["ref_audio_path"]) == voice.root / "custom.wav"
    assert (engine["prompt_text"], engine["prompt_lang"], engine["text_lang"]) == ("new transcript", "ja", "ja")


async def test_matching_adaptive_emotion_keeps_existing_precedence(voice, monkeypatch):
    emotion_audio = voice.root / "happy.wav"
    make_wave(emotion_audio)
    await _patch_context(voice, monkeypatch, emotions={"happy": {
        "ref_audio_path": str(emotion_audio), "prompt_text": "happy transcript", "prompt_lang": "ja"}})
    resolved = await _resolve_chunk(voice, {
        "ref_audio_path": str(voice.root / "custom.wav"), "prompt_text": "custom transcript",
        "ai_adaptive_voice": True, "emotion": "happy",
    })
    assert Path(resolved["ref_audio_path"]) == emotion_audio
    assert (resolved["prompt_text"], resolved["prompt_lang"]) == ("happy transcript", "ja")


@pytest.mark.parametrize("explicit", [False, True])
async def test_empty_profile_prompt_does_not_borrow_previous_engine_text(voice, explicit):
    await _update_old(voice, active=True, prompt_text="")
    client = GptSovitsClient(server=object())
    client.current_refer_text = "unrelated previous voice"
    client.current_refer_audio = str(voice.root / "old.wav")
    voice.service.client = client
    try:
        resolved = await _resolve_chunk(voice, {"ai_adaptive_voice": False}, profile=explicit)
        payload = client._build_tts_payload("hello", resolved)
        assert Path(payload["ref_audio_path"]) == voice.root / "new.wav"
        assert payload["prompt_text"] == ""
    finally:
        await client.aclose()


def test_cache_identity_keeps_resolved_empty_prompt_even_with_legacy_fallback():
    options = {"_profile_prompt_resolved": True, "prompt_text": "", "refer_text": "stale alias"}
    assert _extract_voice_profile_cache_fields(options, {"prompt_text": "old profile text"})["prompt_text"] == ""


@pytest.mark.parametrize("selector", ["active", "id", "name"])
async def test_missing_profile_reference_never_borrows_another_engine_voice(voice, selector):
    await _update_old(voice, active=True, ref_audio_path="")
    voice.service.client.current_refer_audio = str(voice.root / "old.wav")
    voice.service.client.current_refer_text = "previous voice"
    voice.service.client.synthesize = AsyncMock(return_value=b"wrong voice")
    options = {"ai_adaptive_voice": False, **{
        "active": {}, "id": {"voice_profile_id": voice.old.id}, "name": {"character_name": voice.old.name}}[selector]}
    with pytest.raises(ValueError, match="参考音频"):
        await voice.service.synthesize("hello", options=options, use_cache=False)
    voice.service.client.synthesize.assert_not_awaited()


async def test_valid_explicit_reference_works_when_profile_reference_is_empty(voice):
    await _update_old(voice, ref_audio_path="")
    resolved = await _resolve_chunk(voice, {
        "ai_adaptive_voice": False, "ref_audio_path": str(voice.root / "custom.wav"), "prompt_text": "explicit reference"})
    assert Path(resolved["ref_audio_path"]) == voice.root / "custom.wav"
    assert resolved["prompt_text"] == "explicit reference"


@pytest.mark.parametrize("alias", [False, True])
async def test_invalid_override_cannot_borrow_engine_reference(voice, alias):
    await _update_old(voice, ref_audio_path="")
    short = voice.root / "short.wav"
    make_wave(short, 4000)
    voice.service.client.current_refer_audio = str(voice.root / "old.wav")
    key = "refer_audio_path" if alias else "ref_audio_path"
    with pytest.raises(ValueError, match="参考音频"):
        await _resolve_chunk(voice, {key: str(short), "ai_adaptive_voice": False})


async def test_pre_resolved_voice_with_no_reference_does_not_borrow_engine(voice):
    voice.service.client.current_refer_audio = str(voice.root / "old.wav")
    options = {"_pre_resolved": True, "voice_profile_id": voice.old.id,
               "gpt_weights_path": str(voice.root / "new.ckpt"), "sovits_weights_path": str(voice.root / "new.pth")}
    with pytest.raises(ValueError, match="参考音频"):
        await voice.service._populate_voice_profile_opts(options)


async def test_pre_resolved_engine_without_voice_selection_keeps_default(voice):
    voice.service.client.current_refer_audio = str(voice.root / "old.wav")
    result = await voice.service._populate_voice_profile_opts({"_pre_resolved": True})
    assert Path(result["ref_audio_path"]) == voice.root / "old.wav"


async def test_no_profile_keeps_engine_default_reference(voice):
    database = voice.root / "no-voices.db"
    await init_db(database)
    voice.service.db_path = str(database)
    voice.service.client.current_refer_audio = str(voice.root / "old.wav")
    voice.service.client.current_refer_text = "engine default"
    result = await voice.service._populate_voice_profile_opts({})
    assert Path(result["ref_audio_path"]) == voice.root / "old.wav"
    assert result["prompt_text"] == "engine default"


async def test_emotion_reference_works_when_profile_reference_is_empty(voice, monkeypatch):
    await _patch_context(voice, monkeypatch, ref_audio_path="", emotions={"happy": {
        "ref_audio_path": str(voice.root / "custom.wav"), "prompt_text": "happy", "prompt_lang": "ja"}})
    result = await voice.service._populate_voice_profile_opts({
        "voice_profile_id": voice.old.id, "ai_adaptive_voice": True, "emotion": "happy"})
    assert Path(result["ref_audio_path"]) == voice.root / "custom.wav"


async def test_nonlocal_profile_reference_is_not_rejected(voice, monkeypatch):
    await _patch_context(voice, monkeypatch, ref_audio_path="Z:/remote-engine/reference.wav")
    result = await voice.service._populate_voice_profile_opts({"voice_profile_id": voice.old.id})
    assert result["ref_audio_path"] == "Z:/remote-engine/reference.wav"


@pytest.mark.parametrize("engine_has_reference", [False, True])
async def test_voice_manager_keeps_selection_explicit_and_does_not_copy_stale_profile(voice, engine_has_reference, monkeypatch):
    manager = VoiceManager.__new__(VoiceManager)
    manager.client = SimpleNamespace(current_refer_audio=str(voice.root / "old.wav") if engine_has_reference else None)
    catalog = get_character_voice_catalog()
    get_profile, get_active_profile = AsyncMock(return_value=voice.old), AsyncMock(return_value=voice.old)
    monkeypatch.setattr(catalog, "get_profile", get_profile)
    monkeypatch.setattr(catalog, "get_active_profile", get_active_profile)
    assert "voice_profile_id" not in await manager._resolve_active_options({"character_name": "Other"})
    by_alias = await manager._resolve_active_options({"profile_id": voice.old.id})
    assert by_alias["voice_profile_id"] == voice.old.id
    assert not {"gpt_weights_path", "sovits_weights_path", "ref_audio_path", "prompt_text"}.intersection(by_alias)
    resolved = await voice.service._populate_voice_profile_opts(by_alias)
    assert Path(resolved["gpt_weights_path"]) == voice.root / "new.ckpt"
    assert Path(resolved["ref_audio_path"]) == voice.root / "new.wav"
    get_profile.assert_not_awaited()
    get_active_profile.assert_not_awaited()


async def test_legacy_id_and_canonical_id_keep_selection_precedence(voice):
    manager = VoiceManager.__new__(VoiceManager)
    options = await manager._resolve_active_options({"profile_id": 999, "voice_profile_id": voice.old.id})
    assert options["voice_profile_id"] == voice.old.id
    invalid = await manager._resolve_active_options({"profile_id": 999})
    with pytest.raises(ValueError, match="所选音色"):
        await voice.service._populate_voice_profile_opts(invalid)


async def test_named_voice_does_not_fall_back_to_another_active_voice(voice):
    async with get_db(voice.root / "voices.db") as conn:
        await crud.set_active_voice_profile(conn, voice.old.id)
        other = await crud.create_voice_profile(conn, VoiceProfileCreate(
            name="OtherVoice", gpt_weights_path=str(voice.root / "old.ckpt"),
            sovits_weights_path=str(voice.root / "old.pth"), ref_audio_path=str(voice.root / "custom.wav"),
            prompt_text="other voice", prompt_lang="ja",
        ))
    options = await VoiceManager.__new__(VoiceManager)._resolve_active_options({"character_name": "OtherVoice"})
    resolved = await voice.service._populate_voice_profile_opts(options)
    assert resolved["voice_profile_id"] == other.id
    assert Path(resolved["ref_audio_path"]) == voice.root / "custom.wav"
