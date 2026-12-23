"""One character pack: which manifests, clips and models are accepted, and which clip each emotion speaks with."""

import json
from pathlib import Path
import shutil
from unittest.mock import AsyncMock

import pytest

from galgame2voice.schemas.character_manifest import EmotionConfig, clean_character_work, validate_character_package
from galgame2voice.services import character_manager
from galgame2voice.services.character_manager import get_character_default_tts_speed
from galgame2voice.services.tts_service import TtsService
from galgame2voice.services.voice_manager import VoiceManager
from tests.helpers.audio import make_test_wav_bytes
from tests.test_character_identity import _db, _write_wav, catalog, client, edit_manifest, install, own_rows, project
from tests.test_portrait_manifests import png


def _emotions(package, *names, **texts):
    """Gives the pack one clip for each emotion; every clip has its own sound."""
    emotions = {}
    for index, name in enumerate(names, start=2):
        _write_wav(package / "refs" / f"{name}.wav", frame=bytes([index, 0]))
        emotions[name] = {"audio": f"refs/{name}.wav", "text": texts.get(name, f"{name} words"), "lang": "ja"}
    return emotions


def _errors(package):
    valid, errors = validate_character_package(package)
    assert valid is not bool(errors)
    return "\n".join(errors)


def test_a_pack_folder_is_checked_step_by_step(tmp_path):
    package = tmp_path / "characters" / "ann"
    assert "目录不存在" in _errors(package)
    install(tmp_path, "ann", "Ann")
    assert _errors(package) == ""
    manifest = package / "manifest.json"
    good = manifest.read_bytes()
    for content, reason in (
        (b"{not json", "不是有效的 JSON（第 1 行附近）"), (b"[]", "格式不对"), (b"{}", "缺少 id、name"),
        (b'{"id": "", "name": "X"}', "id 的格式不对"), (b'{"id": "a", "name": "A"}', "未定义任何 emotions"),
        (b"\xff\xfe\xff", "文字编码无法识别"), (b" " * (1024 * 1024 + 1), "超过 1 MiB"),
    ):
        manifest.write_bytes(content)
        assert reason in _errors(package), content[:30]
    manifest.unlink()
    assert "缺少 manifest.json" in _errors(package)
    manifest.write_text(good.decode("utf-8"), encoding="utf-8-sig")
    assert _errors(package) == ""


@pytest.mark.parametrize("changes,reason", [
    ({"emotions": {"gentle": {"audio": "gone.wav", "text": "x"}}}, "参考音频不存在: gone.wav"),
    ({"emotions": {"gentle": {"audio": "../../cmd.exe", "text": "x"}}}, "路径穿越"),
    ({"emotions": {"gentle": {"audio": "gentle.wav", "text": "x", "lang": "klingon"}}}, "ja（日语）"),
    ({"emotions": {"gentle": {"audio": "gpt.ckpt", "text": "x"}}}, "无法读取或时长未知"),
    ({"emotions": {name: {"audio": "gentle.wav", "text": "x"} for name in ("gentle", "sad")}}, "指向同一个音频文件"),
    ({"emotions": {name: {"audio": f"{name}.wav", "text": "x"} for name in ("gentle", "copy")}}, "内容重复"),
    ({"emotions": {"gentle": {"audio": "short.wav", "text": "x"}}}, "2.00 秒，不在 3 到 10 秒范围内"),
    ({"emotions": {"gentle": {"audio": "long.wav", "text": "x"}}}, "12.00 秒"),
    ({"gpt_weights": "../../sensitive.ckpt"}, "路径穿越"),
    ({"gpt_weights": "empty.ckpt"}, "0 字节"),
    ({"gpt_weights": __file__}, "路径超出允许目录"),
    ({"default_voice_params": {"speed": 0.05}}, "default_voice_params.speed"),
])
def test_an_unusable_clip_model_or_setting_is_named(project, changes, reason):
    package = install(project, "ann", "Ann")
    _write_wav(package / "copy.wav")
    _write_wav(package / "short.wav", seconds=2)
    _write_wav(package / "long.wav", seconds=12)
    (package / "empty.ckpt").write_bytes(b"")
    edit_manifest(package, **changes)
    assert reason in _errors(package)


def test_a_huge_clip_is_refused_unread_and_a_changed_clip_is_measured_again(project, monkeypatch):
    package = install(project, "ann", "Ann")
    assert _errors(package) == ""
    measured, real = [], TtsService.get_audio_duration
    monkeypatch.setattr(TtsService, "get_audio_duration", staticmethod(lambda path: measured.append(1) or real(path)))
    assert _errors(package) == "" and measured == []
    _write_wav(package / "gentle.wav", seconds=5)
    assert _errors(package) == "" and measured == [1]
    monkeypatch.setattr(character_manager, "MAX_REFERENCE_AUDIO_BYTES", 1024)
    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail("the file must not be read"))
    assert "文件太大" in _errors(package) and measured == [1]


def test_file_names_may_differ_from_the_manifest_in_letter_case_only_when_clear(project):
    package = install(project, "ann", "Ann")
    emotions = _emotions(package, "gentle", "happy")
    emotions["happy"]["audio"] = "Refs\\Happy.wav"
    edit_manifest(package, emotions=emotions, gpt_weights="GPT.ckpt")
    pack = catalog(project).get_character("ann")
    assert pack.is_valid, pack.validation_errors
    assert pack.resolve_audio_path("Refs/Happy.wav").samefile(package / "refs" / "happy.wav")
    assert (project / pack.resolve_weight_path("gpt_weights")).samefile(package / "gpt.ckpt")
    if (package / "refs" / "HAPPY.WAV").exists():
        pytest.skip("this file system ignores letter case")
    _write_wav(package / "refs" / "HAPPY.wav", frame=b"\x09\x00")
    assert "文件名大小写不一致（Linux 区分大小写）" in _errors(package)


@pytest.mark.parametrize("default,expected", [
    ("CALM", "calm"), ("cheerful", "happy"), (None, "gentle"), ("does_not_exist", "gentle"),
])
def test_an_emotion_speaks_with_its_own_clip_and_words_or_the_default(project, default, expected):
    package = install(project, "ann", "Ann")
    emotions = _emotions(package, "angry", "gentle", "calm", "happy", "Tsundere")
    emotions["angry"]["voice_params"] = {"speed": 1.3}
    edit_manifest(package, emotions=emotions, default_emotion=default)
    manager = catalog(project)

    def clip(query, name="Ann"):
        found = manager.resolve_emotion_audio_path(name, query)
        assert found["prompt_text"] == f"{found['emotion']} words" and found["prompt_lang"] == "ja"
        assert Path(found["ref_audio_path"]) == (package / "refs" / f"{found['emotion']}.wav").resolve()
        return found["emotion"]

    for query, emotion in (("angry", "angry"), ("生气", "angry"), ("开心", "happy"), ("tsundere", "Tsundere"),
                           (None, expected), ("sad", expected), ("unknown_mood", expected)):
        assert clip(query) == emotion, query
    assert clip("calm", name="default") == clip("calm", name="") == "calm"
    assert manager.resolve_emotion_audio_path("Ann", "angry")["voice_params"]["speed"] == 1.3
    assert manager.resolve_emotion_audio_path("Nobody", "angry") is None
    (package / "refs" / "angry.wav").unlink()
    (package / "refs" / "calm.wav").unlink()
    assert clip("angry") == ("gentle" if expected == "calm" else expected)
    (package / "refs" / "gentle.wav").unlink()
    (package / "refs" / "happy.wav").unlink()
    assert clip("angry") == "Tsundere"


async def test_the_voice_row_starts_with_the_packs_default_emotion(project, isolate_test_database):
    package = install(project, "ann", "Ann", description="简介", is_default=True)
    install(project, "art", "Art", system_prompt="", gpt_weights=None, sovits_weights=" ")
    (package / "system_prompt.txt").write_text("记事本里的人设", encoding="utf-8-sig")
    edit_manifest(package, emotions=_emotions(package, "angry", "calm"), default_emotion="calm", system_prompt="")
    manager = catalog(project)
    async with _db(isolate_test_database) as conn:
        assert await manager.sync_with_db(conn) >= 2
        rows = {row.name: row for row in await own_rows(conn)}
        ann, art = rows["Ann"], rows["Art"]
        assert (ann.ref_audio_path, ann.prompt_text) == ("characters/ann/refs/calm.wav", "calm words")
        assert (ann.description, ann.is_default, ann.system_prompt) == ("简介", True, "记事本里的人设")
        assert (art.gpt_weights_path, art.sovits_weights_path, art.is_default) == ("", "", False)
        assert manager.get_default_character().id == "ann"
        # An updated pack brings new words for the same clip; a clip deleted from it gives way to the default.
        edit_manifest(package, emotions=_emotions(package, "angry", "calm", calm="fixed words"))
        manager.discover_characters()
        await manager.sync_with_db(conn)
        assert (await own_rows(conn))[0].prompt_text == "fixed words"
        (package / "refs" / "calm.wav").unlink()
        (package / "gpt.ckpt").unlink()  # And a pack updated to a light one no longer brings its model.
        edit_manifest(package, emotions=_emotions(package, "angry"), gpt_weights=None)
        manager.discover_characters()
        await manager.sync_with_db(conn)
        updated = (await own_rows(conn))[0]
        assert (updated.ref_audio_path, updated.prompt_text) == ("characters/ann/refs/angry.wav", "angry words")
        assert (updated.gpt_weights_path, updated.sovits_weights_path) == ("", "characters/ann/sovits.pth")


def test_optional_fields_accept_common_spellings_and_drop_bad_values(project, monkeypatch):
    for raw, lang in {" JP ": "ja", "日文": "ja", "Japanese": "ja", "zh-CN": "zh", "中文": "zh", "英语": "en",
                      "yue": "yue", "": "ja"}.items():
        assert EmotionConfig(audio="a.wav", text="t", lang=raw).lang == lang
    for raw, work in {"A_-09": "A_-09", "a" * 65: None, "../cafe": None, "咖啡店": None, "cafe\n": None, 7: None}.items():
        assert clean_character_work(raw) == work
    install(project, "ann", "Ann", default_voice_params={"speed": 0.88})
    (install(project, "bad", "Bad", default_voice_params={"speed": 0.5}) / "gentle.wav").unlink()
    catalog(project, monkeypatch)
    assert [get_character_default_tts_speed(name) for name in ("Ann", "Bad", "Nobody", "")] == [0.88, None, None, None]


async def test_a_pack_made_in_the_page_can_be_shared_and_imported_again(project, client, monkeypatch):
    form = {"name": "雨音", "character_id": "amane", "system_prompt": "你是雨音。", "default_emotion": "gentle",
            "emotions": json.dumps([{"name": "gentle", "text": "こんにちは", "lang": "ja"}])}
    clip = make_test_wav_bytes(duration_sec=4, sample_rate=8000, frame=b"\x05\x00")
    created = await client.post("/api/characters/create", data=form, files={
        "portrait_default": ("a.png", png(5, 9), "image/png"), "emotion_audio_0": ("g.wav", clip, "audio/wav")})
    assert created.status_code == 200, created.text
    url, folder = f"/api/characters/{created.json()['character_id']}", project / "characters" / created.json()["folder"]
    light = {"include_weights": "false"}
    assert (await client.get(f"{url}/check", params=light)).json()["errors"] == 0
    exported = await client.get(f"{url}/export", params=light)
    assert exported.status_code == 200 and "zip" in exported.headers["content-disposition"]

    async def import_pack(**params):
        params["filename"] = "a.zip"
        return await client.post("/api/characters/import", params=params, content=exported.content)

    assert (await import_pack()).status_code == 409
    shutil.rmtree(folder / "refs")
    refused = await client.get(f"{url}/export")
    assert refused.status_code == 422 and refused.json()["detail"]["errors"] >= 1
    again = await import_pack(overwrite="true")
    assert again.json()["imported"][0]["profile_id"] == created.json()["character_id"], again.text
    assert (await client.get(f"{url}/check", params=light)).json()["errors"] == 0
    for route in ("check", "export"):
        assert (await client.get(f"/api/characters/999999/{route}")).status_code == 404
    unreadable = await client.post("/api/characters/redeem/list", json={"code": "G2V1.bad!.x"})
    assert unreadable.status_code == 400 and "兑换码不完整或有误" in unreadable.json()["detail"]
    monkeypatch.setattr(VoiceManager, "switch_profile", AsyncMock(return_value=True))
    for name, status in (("雨音", 200), ("amane", 200), ("nobody", 404)):
        switched = await client.post("/api/characters/switch", json={"character_name": name})
        assert switched.status_code == status, switched.text
        assert status == 404 or switched.json() == {
            "status": "switched", "character": "雨音", "character_id": created.json()["character_id"]}
