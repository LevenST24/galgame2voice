import io
import json
import wave
from pathlib import Path

import httpx
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.emotion_classifier import VALID_EMOTIONS
from galgame2voice.services.emotion_references import normalize_emotion, resolve_emotion_reference
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.tts_cache_manager import TtsCacheManager
from galgame2voice.services.tts_scheduler import TtsScheduler
from galgame2voice.services.tts_service import TtsService
from galgame2voice.services.voice_resolver import VoiceProfileResolver


@pytest.mark.parametrize("raw,expected", [
    ("happy", "happy"), ("cheerful", "happy"), ("喜悦", "happy"), ("开心", "happy"), ("嬉しい", "happy"),
    ("楽しい", "happy"), ("sad", "sad"), ("难过", "sad"), ("悲しい", "sad"), ("寂しい", "sad"),
    ("tsundere", "tsundere"), ("傲娇", "tsundere"), ("ツンデレ", "tsundere"), ("angry", "angry"),
    ("生气", "angry"), ("愤怒", "angry"), ("怒り", "angry"), ("shy", "shy"), ("害羞", "shy"), ("照れ", "shy"),
    ("恥ずかしい", "shy"), ("cool", "cool"), ("高冷", "cool"), ("クール", "cool"), ("gentle", "gentle"),
    ("優しい", "gentle"), ("unknown_xyz", "gentle"), (None, "gentle"),
])
def test_normalize_emotion_synonyms(raw, expected):
    assert normalize_emotion(raw) == expected


@pytest.mark.requires_character_assets
@pytest.mark.parametrize("char,emotion,audio,not_audio,prompt_part", [
    ("四季夏目", "happy", "happy.ogg", None, "ありがとう"),
    ("四季ナツメ (Shiki Natsume)", "傲娇", "tsundere.ogg", "angry.ogg", "バカ"),
    ("四季夏目", "angry", "angry.ogg", "tsundere.ogg", None),
    ("四季夏目", "sad", "sad.ogg", None, None),
    ("siki", "shy", "shy.ogg", None, None),
    ("四季夏目", "cool", "cool.ogg", None, "勝手に仲間"),
])
def test_resolve_emotion_reference_natsume(char, emotion, audio, not_audio, prompt_part):
    res = resolve_emotion_reference(char, emotion)
    assert res is not None
    assert audio in res["ref_audio_path"]
    if not_audio:
        assert not_audio not in res["ref_audio_path"]
    if prompt_part:
        assert prompt_part in res["prompt_text"]
    if emotion == "happy":
        assert res["prompt_lang"] == "ja"
        # Another character must not resolve Natsume's audio.
        assert resolve_emotion_reference("Arona", "happy") is None


@pytest.mark.requires_character_assets
@pytest.mark.parametrize("char_name", ["四季夏目", "明月栞那", "西园寺风莉", "三司绫濑", "二条院羽月", "在原七海", "常陆茉子", "丛雨"])
def test_resolve_emotion_reference_all_eight_characters_independent(char_name):
    resolved = {}
    for emo in ["gentle", "happy", "sad", "tsundere", "angry", "shy", "cool"]:
        res = resolve_emotion_reference(char_name, emo)
        assert res is not None, f"Failed to resolve {emo} for {char_name}"
        assert res["emotion"] == emo
        assert f"{emo}.ogg" in res["ref_audio_path"]
        assert res["ref_audio_path"] not in resolved.values()
        resolved[emo] = res["ref_audio_path"]
    assert resolved["tsundere"] != resolved["angry"]


@pytest.mark.requires_character_assets
@pytest.mark.asyncio
async def test_tts_service_populates_emotion_reference(configured_voice):
    from galgame2voice.database.models import VoiceProfileUpdate
    from galgame2voice.services.character_voice_catalog import get_character_voice_catalog
    from galgame2voice.services.voice_manager import get_voice_manager
    async with get_db() as conn:
        await crud.update_voice_profile(conn, configured_voice.id, VoiceProfileUpdate(name="四季夏目"))
    tts = TtsService()
    vm = get_voice_manager()
    active = await get_character_voice_catalog().get_active_profile(db_factory=lambda: get_db(vm.db_path))
    expected = resolve_emotion_reference(getattr(active, "name", "") or "四季夏目", "tsundere")
    res = await tts._populate_voice_profile_opts({"emotion": "tsundere", "ai_adaptive_voice": True})
    assert "tsundere.ogg" in res["ref_audio_path"]
    if expected:
        assert res["prompt_text"] == expected["prompt_text"]
    else:
        assert "バカ" in res["prompt_text"]
    res_disabled = await tts._populate_voice_profile_opts({"emotion": "tsundere", "ai_adaptive_voice": False})
    assert "tsundere.ogg" not in res_disabled.get("ref_audio_path", "")


def _make_wav(path: Path, amplitude: int = 1000, duration_s: float = 4.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(amplitude.to_bytes(2, "little", signed=True) * int(8000 * duration_s))
    return path


def _same_path(p1, p2) -> bool:
    return Path(p1).resolve() == Path(p2).resolve()


def _setup_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("GALGAME2VOICE_SKIP_MEM_CHECK", "1")
    get_settings.cache_clear()
    CharacterManager.reset_instance()


def _create_character_package(root: Path, char_id: str, name: str, emotions: dict[str, dict], **extra) -> Path:
    pkg = root / "characters" / char_id
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "gpt.ckpt").write_bytes(b"synthetic gpt model marker")
    (pkg / "sovits.pth").write_bytes(b"synthetic sovits model marker")
    for idx, cfg in enumerate(emotions.values(), start=1):
        _make_wav(pkg / cfg["audio"], amplitude=cfg.get("amplitude", idx * 500), duration_s=cfg.get("duration_s", 4.0))
    manifest = {
        "id": char_id, "name": name, "gpt_weights": "gpt.ckpt", "sovits_weights": "sovits.pth",
        "emotions": {e: {"audio": c["audio"], "text": c["text"], "lang": c.get("lang", "ja")} for e, c in emotions.items()},
        **extra,
    }
    (pkg / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return pkg


def _emo(audio, text, **extra):
    return {"audio": audio, "text": text, "lang": "ja", **extra}


TEST_CHAR_EMOTIONS = {
    "gentle": _emo("gentle.wav", "温柔台词"), "happy": _emo("happy.wav", "开心台词"), "sad": _emo("sad.wav", "悲伤台词"),
}


async def _create_profile(db_path: str, pkg: Path, name: str, prompt_text: str, *, set_active: bool = False):
    await init_db(db_path)
    async with get_db(db_path) as conn:
        profile = await crud.create_voice_profile(conn, VoiceProfileCreate(
            name=name, gpt_weights_path=str((pkg / "gpt.ckpt").resolve()),
            sovits_weights_path=str((pkg / "sovits.pth").resolve()),
            ref_audio_path=str((pkg / "gentle.wav").resolve()), prompt_text=prompt_text, prompt_lang="ja",
            is_default=True,
        ))
        if set_active:
            await crud.set_active_voice_profile(conn, profile.id)
    return profile


async def _package_context(tmp_path, monkeypatch, char_id, name, emotions, prompt_text="gentle text"):
    _setup_env(tmp_path, monkeypatch)
    pkg = _create_character_package(tmp_path, char_id, name, emotions)
    db_path = str(tmp_path / "test.db")
    profile = await _create_profile(db_path, pkg, name, prompt_text)
    ctx = await VoiceProfileResolver().resolve_context(db_path=db_path, profile_id=profile.id)
    assert ctx is not None
    return pkg, ctx


def _assert_ref(ref, wav_path, prompt_text=None):
    assert ref is not None
    assert _same_path(ref["ref_audio_path"], wav_path)
    if prompt_text is not None:
        assert ref["prompt_text"] == prompt_text


class MockEngine:
    def __init__(self):
        self.tts_calls = []

    async def handle_request(self, method, path, json_data=None, params=None, **kwargs) -> httpx.Response:
        if path in ("/control", "/health", "/"):
            return httpx.Response(200, json={"status": "running"})
        if path in ("/set_gpt_weights", "/set_sovits_weights", "/set_refer_audio"):
            return httpx.Response(200, json={"code": 0})
        if path == "/tts":
            self.tts_calls.append(json_data or params or {})
            buffer = io.BytesIO()
            with wave.open(buffer, "wb") as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(8000)
                audio.writeframes((1000).to_bytes(2, "little", signed=True) * 8000)
            return httpx.Response(200, content=buffer.getvalue(), headers={"Content-Type": "audio/wav"})
        return httpx.Response(404, json={"error": "not found"})


@pytest.mark.asyncio
async def test_ai_adaptive_voice_switches_emotion_references(tmp_path, monkeypatch):
    _setup_env(tmp_path, monkeypatch)
    pkg = _create_character_package(tmp_path, "testchar", "TestChar", TEST_CHAR_EMOTIONS, system_prompt="测试角色人设")
    db_path = str(tmp_path / "test.db")
    profile = await _create_profile(db_path, pkg, "TestChar", "温柔台词", set_active=True)
    engine = MockEngine()
    client = GptSovitsClient(server=engine)
    scheduler = TtsScheduler()
    cache = TtsCacheManager(cache_dir=tmp_path / "cache", db_path=db_path)
    try:
        assert await client.switch_voice_profile(profile)
        monkeypatch.setattr("galgame2voice.services.tts_service.get_tts_scheduler", lambda: scheduler)
        tts_service = TtsService(client=client, cache_manager=cache, db_path=db_path, audio_dir=tmp_path / "audio")
        steps = [
            ("こんにちは！", "happy", True, "happy.wav"),
            ("さようなら……", "sad", True, "sad.wav"),
            ("嬉しいです！", "joy", True, "happy.wav"),
            ("今天真开心！", "开心", True, "happy.wav"),
            ("未定义的情绪", "mysterious_unknown", True, "gentle.wav"),
            ("自适应关闭", "happy", False, "gentle.wav"),
        ]
        for count, (text, emotion, adaptive, wav_name) in enumerate(steps, start=1):
            await tts_service.synthesize(text, options={
                "character_name": "TestChar", "ai_adaptive_voice": adaptive, "emotion": emotion,
            }, use_cache=False)
            assert len(engine.tts_calls) == count
            assert _same_path(engine.tts_calls[-1]["ref_audio_path"], pkg / wav_name), (emotion, adaptive)
    finally:
        try:
            await scheduler.aclose()
        finally:
            try:
                await cache.aclose()
            finally:
                await client.aclose()


@pytest.mark.asyncio
async def test_resolved_voice_context_emotions_and_synonyms(tmp_path, monkeypatch):
    pkg, ctx = await _package_context(tmp_path, monkeypatch, "testchar", "TestChar", TEST_CHAR_EMOTIONS, "温柔台词")
    assert set(ctx.emotions.keys()) == {"gentle", "happy", "sad"}
    for canonical, synonyms in (("happy", ("joy", "开心", "cheerful")), ("sad", ("sorrow", "悲伤")), ("gentle", ("温柔",))):
        ref = ctx.get_emotion_ref(canonical)
        _assert_ref(ref, pkg / f"{canonical}.wav")
        for synonym in synonyms:
            assert ctx.get_emotion_ref(synonym) == ref
    for missing in ("nonexistent_emotion", "", None):
        assert ctx.get_emotion_ref(missing) is None


@pytest.mark.asyncio
async def test_all_valid_emotions_resolution(tmp_path, monkeypatch):
    emotions = {
        emo: _emo(f"{emo}.wav", f"{emo} prompt", amplitude=idx * 200)
        for idx, emo in enumerate(sorted(VALID_EMOTIONS), start=1)
    }
    pkg, ctx = await _package_context(tmp_path, monkeypatch, "fullchar", "FullChar", emotions, "gentle prompt")
    assert set(ctx.emotions.keys()) == VALID_EMOTIONS
    assert len(ctx.emotions) == 7
    for emo in VALID_EMOTIONS:
        _assert_ref(ctx.get_emotion_ref(emo), pkg / f"{emo}.wav", f"{emo} prompt")


@pytest.mark.asyncio
async def test_manifest_custom_emotions_resolution(tmp_path, monkeypatch):
    pkg, ctx = await _package_context(tmp_path, monkeypatch, "customchar", "CustomChar", {
        "gentle": _emo("gentle.wav", "gentle text"),
        "yandere": _emo("yandere.wav", "yandere text"),
        "custom_mood": _emo("custom_mood.wav", "custom mood text"),
    })
    assert {"gentle", "yandere", "custom_mood"} <= set(ctx.emotions)
    _assert_ref(ctx.get_emotion_ref("yandere"), pkg / "yandere.wav", "yandere text")
    _assert_ref(ctx.get_emotion_ref("custom_mood"), pkg / "custom_mood.wav", "custom mood text")


@pytest.mark.asyncio
async def test_conflicting_aliases_same_canonical_archetype(tmp_path, monkeypatch):
    pkg, ctx = await _package_context(tmp_path, monkeypatch, "aliaschar", "AliasChar", {
        "gentle": _emo("gentle.wav", "gentle text"),
        "happy": _emo("happy_long.wav", "canonical happy text", duration_s=6.0),
        "joy": _emo("joy_short.wav", "alias joy text"),
    })
    assert "happy" in ctx.emotions
    assert "joy" not in ctx.emotions
    assert len(ctx.emotions) == 2
    happy_ref = ctx.get_emotion_ref("happy")
    assert ctx.get_emotion_ref("joy") == happy_ref
    _assert_ref(happy_ref, pkg / "happy_long.wav", "canonical happy text")


def test_fallback_first_available_emotion_preserves_identity_when_no_gentle(tmp_path):
    pkg = _create_character_package(tmp_path, "nogentlechar", "NoGentleChar", {
        "happy": _emo("happy.wav", "开心台词", amplitude=1000),
        "sad": _emo("sad.wav", "悲伤台词", amplitude=1500),
    })
    mgr = CharacterManager(tmp_path / "characters")
    mgr.discover_characters()
    (pkg / "sad.wav").unlink()
    res = mgr.resolve_emotion_audio_path("nogentlechar", "sad")
    _assert_ref(res, pkg / "happy.wav", "开心台词")
    assert res["prompt_lang"] == "ja"
    assert res["emotion"] == "happy"
