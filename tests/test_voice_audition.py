"""Trying out a character's voice, emotion by emotion, before using it."""
# ruff: noqa: F401, F811 - the imported `tts` fixture is used by name
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient, ConnectError
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db
from galgame2voice.routers import voice_audition as audition_routes
from galgame2voice.services import voice_audition
from galgame2voice.services.builtin_characters import ensure_builtin_characters
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.voice_manager import get_voice_manager
from galgame2voice.utils import audio_spec
from tests.helpers.audio import write_test_wav
from tests.helpers.tts_stack import tts, voice_wav

# emotion: (clip seconds, its text, language, the problem shown, can it be played)
CLIPS = {
    "calm": (4.5, "こんにちは、今日はいい天気ですね。", "ja", None, True),
    "english": (5, "Hello there, it is so wonderful to see you again today!", "en", None, True),
    "chinese": (5, "你好呀，今天过得怎么样？", "zh", None, True),
    "gone": (None, "この音声ファイルは存在しません。", "ja", "missing", False),
    "damaged": (0, "壊れた音声ファイルです。", "ja", "unreadable", False),
    "short": (1.5, "短すぎるよ。", "ja", "too_short", False),
    "long": (12, "これは十秒を超える長い参考音声のテスト用セリフです。", "ja", "too_long", False),
    "wordless": (4, "   ", "ja", "text_empty", False),
    "slow": (6, "うん", "ja", "text_mismatch_suspect", True),
    "fast": (3.5, "あいうえお" * 12, "ja", "text_mismatch_suspect", True),
    "symbols": (4, "……！？", "ja", "text_mismatch_suspect", True),
}


@pytest.fixture
async def bench(tts, monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(tts.db))
    get_settings.cache_clear()
    manifest = json.loads((tts.pack / "manifest.json").read_text(encoding="utf-8"))
    for emotion, (seconds, text, lang, _, _) in CLIPS.items():
        manifest["emotions"][emotion] = {"audio": f"{emotion}.wav", "text": text, "lang": lang, "description": "说明"}
        if seconds:
            write_test_wav(tts.pack / f"{emotion}.wav", duration_sec=seconds, amplitude=9)
    (tts.pack / "damaged.wav").write_bytes(b"not a real wav file" * 20)
    (tts.pack / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    CharacterManager.reset_instance()
    health = {"connected": True}
    tts.engine.check_health = AsyncMock(return_value=health)
    app = FastAPI()
    app.include_router(audition_routes.router, prefix="/api/characters")
    app.dependency_overrides[get_voice_manager] = lambda: SimpleNamespace(tts_service=tts.service)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        def listen(emotion="calm", text="試聴テストです。", profile_id=tts.profile.id):
            return client.post(f"/api/characters/{profile_id}/voice-audition", json={"emotion": emotion, "text": text})

        async def overview(profile_id=tts.profile.id):
            response = await client.get(f"/api/characters/{profile_id}/voice-audition")
            assert response.status_code == 200, response.text
            return response.json()

        yield SimpleNamespace(**vars(tts), listen=listen, overview=overview, health=health)


async def _create_voice(bench, **fields):
    async with get_db(bench.db) as conn:
        return (await crud.create_voice_profile(conn, VoiceProfileCreate(**{
            "name": "自建音色", "gpt_weights_path": str(bench.pack / "one.ckpt"),
            "sovits_weights_path": str(bench.pack / "voice.pth"), "prompt_text": "你好呀，这是参考音频。",
            "prompt_lang": "zh", "text_lang": "zh", **fields}))).id


async def test_overview_shows_what_is_wrong_with_each_clip(bench):
    body = await bench.overview()
    assert (body["character_id"], body["kind"], body["text_only"]) == (bench.profile.id, "package", False)
    shown = {item["emotion"]: item for item in body["emotions"]}
    assert set(shown) == {"joy", "neutral", "sorrow", *CLIPS}
    for emotion, (seconds, text, lang, problem, playable) in CLIPS.items():
        item = shown[emotion]
        assert [issue["code"] for issue in item["issues"]] == ([problem] if problem else []), emotion
        assert (item["playable"], item["audio"], item["text"], item["lang"], item["description"]) == (
            playable, f"{emotion}.wav", text, lang, "说明")
        assert item["duration_s"] == (pytest.approx(seconds, abs=0.01) if seconds else None)
        assert all(issue["severity"] == ("warning" if playable else "error") for issue in item["issues"])
        assert not any(key.startswith("_") for key in item)
        if not playable:
            refused = await bench.listen(emotion)
            assert (refused.status_code, refused.json()["detail"]) == (422, item["issues"][0]["message"])
    assert "拒绝" in shown["short"]["issues"][0]["message"] and "拒绝" in shown["long"]["issues"][0]["message"]
    assert bench.engine.calls == []


@pytest.mark.parametrize("emotion,text,lang", [
    ("calm", "試聴テストです。", "ja"), ("CALM", "今天天气真不错啊", "zh"), ("slow", "Hello world", "en"),
])
async def test_sample_is_spoken_with_the_clip_of_that_emotion(bench, emotion, text, lang):
    response = await bench.listen(emotion, f" {text} ")
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["emotion"], body["text"], body["duration_s"]) == (emotion.lower(), text, 4)
    assert (bench.root / body["audio_url"].lstrip("/")).read_bytes() == bench.engine.audio
    assert body["size_bytes"] == len(bench.engine.audio)
    spoken, options = bench.engine.calls[-1]
    assert (spoken.strip("。"), options["text_lang"]) == (text.strip("。"), lang)
    assert Path(options["ref_audio_path"]).name == f"{emotion.lower()}.wav"
    assert options["prompt_text"] == CLIPS[emotion.lower()][1]


async def test_own_voice_is_tried_with_its_single_clip(bench):
    clip = write_test_wav(bench.audio_dir / "mine.wav", duration_sec=4.8, amplitude=9)
    voice = await _create_voice(bench, ref_audio_path=str(clip))
    body = await bench.overview(voice)
    assert (body["kind"], body["default_lang"], len(body["emotions"])) == ("custom", "zh", 1)
    row = body["emotions"][0]
    assert (row["issues"], row["playable"], row["duration_s"]) == ([], True, 4.8)
    assert (await bench.listen(row["emotion"], "你好，这是试听。", voice)).status_code == 200
    assert Path(bench.engine.calls[-1][1]["ref_audio_path"]) == clip.resolve()
    broken = await _create_voice(bench, name="缺音频", ref_audio_path="")
    assert (await bench.overview(broken))["emotions"][0]["issues"][0]["code"] == "missing"


async def test_text_only_characters_say_so(bench):
    async with get_db(bench.db) as conn:
        await ensure_builtin_characters(conn)
        builtin = next(p.id for p in await crud.list_voice_profiles(conn) if p.package_id == "builtin_shiori")
        await conn.execute("UPDATE voice_profiles SET sovits_weights_path='' WHERE id=?", (bench.profile.id,))
        await conn.commit()
    for profile_id, message, count in ((builtin, "是内置文字角色", 0), (
            bench.profile.id, "没有配置 GPT/SoVITS 语音权重", 3 + len(CLIPS))):
        body = await bench.overview(profile_id)
        assert body["text_only"] is True and message in body["message"]
        assert [item["playable"] for item in body["emotions"]] == [False] * count
        refused = await bench.listen("calm", profile_id=profile_id)
        assert (refused.status_code, refused.json()["detail"]) == (422, body["message"])
    assert bench.engine.calls == []


@pytest.mark.parametrize("request_,status,hint", [
    ({"text": "あ" * 101}, 422, "最多 100 字"), ({"text": "  "}, 422, "不能为空"), ({"text": "……！"}, 422, "没有可朗读"),
    ({"emotion": ""}, 422, "情绪"), ({"emotion": "nobody"}, 404, "nobody"), ({"profile_id": 999}, 404, "找不到"),
    ({"profile_id": 0}, 404, "找不到"),
])
async def test_unusable_sample_is_refused_with_the_reason(bench, request_, status, hint):
    response = await bench.listen(**request_)
    assert response.status_code == status and hint in response.json()["detail"]
    assert bench.engine.calls == []


@pytest.mark.parametrize("failure,status,hint", [
    ("offline", 503, "启动或连接引擎"), (ConnectError("All connection attempts failed"), 503, "启动或连接引擎"),
    (RuntimeError(audio_spec.SILENT_AUDIO_ERROR), 502, audio_spec.SILENT_AUDIO_USER_GUIDANCE_EXTERNAL),
    (ValueError("模型权重不匹配。"), 502, "模型权重不匹配"),
    (OSError(28, "No space left on device"), 507, "磁盘"), (RuntimeError("boom"), 502, "检查语音引擎"),
    ("empty", 502, "为空"),
])
async def test_failed_sample_says_what_to_do(bench, failure, status, hint):
    if failure == "offline":
        bench.health.update(connected=False, status="offline")
    elif failure == "empty":
        bench.engine.audio = b""
    else:
        bench.engine.failures.append(failure)
    response = await bench.listen()
    assert response.status_code == status and hint in response.json()["detail"]
    assert list(bench.audio_dir.glob("*.wav")) == []


async def test_only_one_sample_is_made_at_a_time(bench):
    bench.engine.release.clear()
    first = asyncio.create_task(bench.listen())
    await asyncio.wait_for(bench.engine.started.wait(), 5)
    second = await bench.listen("english", "Hello there")
    assert (second.status_code, second.json()["detail"]) == (409, voice_audition.AUDITION_BUSY_MESSAGE)
    bench.engine.release.set()
    assert (await first).status_code == 200
    assert (await bench.listen("english", "Hello there")).status_code == 200


@pytest.mark.parametrize("finished", [False, True])
async def test_closing_the_page_drops_the_sample(bench, finished):
    synthesize_to_file, gone = bench.service.synthesize_to_file, asyncio.Event()

    async def leave_meanwhile(*args, **kwargs):
        result = await synthesize_to_file(*args, **kwargs) if finished else None
        gone.set()
        return result or await asyncio.Event().wait()

    async def receive():
        await gone.wait()
        return {"type": "http.disconnect"}

    bench.service.synthesize_to_file = leave_meanwhile
    request = SimpleNamespace(receive=receive, app=SimpleNamespace(state=SimpleNamespace()))
    with pytest.raises(HTTPException) as error:
        await asyncio.wait_for(voice_audition.synthesize_character_audition(
            character_id=bench.profile.id, emotion="calm", text="試聴です。", request=request,
            manager=SimpleNamespace(tts_service=bench.service)), 5)
    assert error.value.status_code == 499
    assert list(bench.audio_dir.glob("*.wav")) == []
