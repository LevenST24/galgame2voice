"""Making a character in the creation wizard, and fixing one emotion's reference clip afterwards."""

from __future__ import annotations

import json

import pytest

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.services.character_voice_catalog import CharacterVoiceCatalog
from tests.test_character_package_import import _files, _manifest_of, _wav_bytes, env  # noqa: F401
from tests.test_character_pack_export import _rescan_and_get_id, write_pack

PNG = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR\0\0\0\x02\0\0\0\x03" + b"\0" * 16
WEBP = b"RIFF\x1a\0\0\0WEBPVP8L\x0d\0\0\0\x2f\0\0\0\0\x88\x88\x08" + b"\0" * 5
GENTLE, HAPPY = _wav_bytes(4.0, 100), _wav_bytes(5.0, 200)


def _form(**changes) -> dict[str, str]:
    emotions = changes.pop("emotions", [
        {"name": "gentle", "text": "こんにちは。", "lang": "ja", "description": "温柔"},
        {"name": "开心", "text": "やったあ！", "lang": "ja"},
    ])
    return {
        "name": "星野 凛", "character_id": "", "work": "starlight", "description": "测试角色", "system_prompt": "你是星野 凛。",
        "default_emotion": "gentle", "emotions": json.dumps(emotions, ensure_ascii=False), **changes,
    }


def _uploads(**changes) -> dict[str, tuple[str, bytes]]:
    files = {
        "portrait_default": ("默认.png", PNG), "portrait_emotion_1": ("happy.webp", WEBP),
        "emotion_audio_0": ("gentle.wav", GENTLE), "emotion_audio_1": ("happy.wav", HAPPY), **changes,
    }
    return {name: upload for name, upload in files.items() if upload is not None}


async def test_created_character_is_listed_with_its_portrait_and_its_export_imports_again(env):  # noqa: F811
    res = await env.client.post("/api/characters/create", data=_form(character_id="rin"), files=_uploads())
    assert res.status_code == 200, res.text
    made = res.json()
    assert (made["name"], made["package_id"], made["folder"]) == ("星野 凛", "rin", "rin")
    assert [i["code"] for i in made["check"]["issues"]] == ["emotion_name_unused", "text_only_no_weights"]
    pack = env.chars / "rin"
    manifest = _manifest_of(pack)
    assert (manifest["work"], manifest["system_prompt"]) == ("starlight", "你是星野 凛。")
    clips = {name: (pack / e["audio"]).read_bytes() for name, e in manifest["emotions"].items()}
    assert clips == {"gentle": GENTLE, "开心": HAPPY}
    portrait = json.loads((pack / "portrait" / "expressions.json").read_text("utf-8"))
    face = portrait["expression_sets"]["开心"][0]["id"]
    sprite = portrait["costumes"]["default"]["sprites"][face]["file"]
    assert (pack / "portrait" / "default" / sprite).read_bytes() == WEBP
    listed = (await env.client.get("/api/characters")).json()["characters"]
    assert next(c for c in listed if c["id"] == made["character_id"])["portrait"]["enabled"] is True
    exported = await env.client.get(f"/api/characters/{made['character_id']}/export")
    before = _files(pack)
    assert (await env.install(exported.content, "rin.zip", overwrite=True))["profile_id"] == made["character_id"]
    assert _files(pack).keys() == before.keys()


async def test_creating_a_character_whose_name_or_id_is_taken_is_refused(env):  # noqa: F811
    first = await env.client.post("/api/characters/create", data=_form(), files=_uploads(portrait_emotion_1=None))
    assert first.status_code == 200 and first.json()["folder"] == "星野 凛"
    before = _files(env.chars)
    for name, char_id in (("星野 凛", "other"), ("别人", "星野 凛"), ("澄川 栞", "mine"), ("别人", "builtin_shiori")):
        form = _form(name=name, character_id=char_id)
        res = await env.client.post("/api/characters/create", data=form, files=_uploads())
        assert res.status_code == 409 and res.json()["code"] == "package_exists", name
    assert _files(env.chars) == before


@pytest.mark.parametrize(("expected", "form", "files"), [
    ("角色名不能为空", {"name": " "}, {}),
    ("人设文字不能为空", {"system_prompt": ""}, {}),
    ("不能包含路径分隔符", {"character_id": "../x"}, {}),
    ("系统保留名称", {"character_id": "CON"}, {}),
    ("作品 ID 只能包含", {"work": "星光"}, {}),
    ("请选择一个默认情绪", {"default_emotion": ""}, {}),
    ("默认情绪「sad」不在情绪列表中", {"default_emotion": "sad"}, {}),
    ("请至少添加一个情绪", {"emotions": []}, {}),
    ("「gentle」的参考文本不能为空", {"emotions": [{"name": "gentle", "text": " "}]}, {}),
    ("「Gentle」重复", {"emotions": [{"name": "gentle", "text": "a"}, {"name": "Gentle", "text": "b"}]}, {}),
    ("第 1 个情绪的名称不能为空", {"emotions": [{"name": "", "text": "a"}]}, {}),
    ("语言「fr」不受支持", {"emotions": [{"name": "gentle", "text": "a", "lang": "fr"}]}, {}),
    ("默认立绘不是有效的", {}, {"portrait_default": ("a.png", b"NOT_AN_IMAGE")}),
    ("请至少上传一张默认立绘", {}, {"portrait_default": None}),
    ("「开心」的立绘格式不支持（.gif）", {}, {"portrait_emotion_1": ("a.gif", b"GIF89a")}),
    ("「gentle」缺少参考音频", {}, {"emotion_audio_0": None}),
    ("「gentle」的音频格式不支持（.exe）", {}, {"emotion_audio_0": ("a.exe", GENTLE)}),
    ("gentle", {}, {"emotion_audio_0": ("a.wav", _wav_bytes(1.5))}),
    ("gentle", {}, {"emotion_audio_0": ("a.wav", _wav_bytes(12.0))}),
    ("内容重复", {}, {"emotion_audio_1": ("b.wav", GENTLE)}),
    ("设定资料无效", {"lore": '[{"content": "没有关键词"}]'}, {}),
    ("开场无效", {"openings": '[{"text": " "}]'}, {}),
    ("数量过多", {}, {f"extra{i}": ("a.bin", b"x") for i in range(120)}),
])
async def test_an_incomplete_form_says_what_to_fix_and_leaves_nothing(env, expected, form, files):  # noqa: F811
    res = await env.client.post("/api/characters/create", data=_form(**form), files=_uploads(**files))
    assert res.status_code == 422 and expected in res.json()["detail"], res.text
    # The author can fix it right here, so the note for people who got the package from someone else is left out.
    assert "发给对方修改" not in res.text
    assert not env.chars.exists() or list(env.chars.iterdir()) == []
    assert list((get_settings().data_dir / "character_create").iterdir()) == []


async def _put(env, cid: int, emotion: str, text: str, audio: bytes | None = None, name: str = "a.wav"):  # noqa: F811
    files = {"audio": (name, audio)} if audio is not None else {"_": ("", b"")}
    form = {"emotion": emotion, "text": text, "lang": "ja"}
    return await env.client.put(f"/api/characters/{cid}/emotions", data=form, files=files)


async def _profile(cid: int):
    async with get_db() as conn:
        return await crud.get_voice_profile(conn, cid)


async def test_a_character_made_without_audio_has_faces_can_be_shared_and_gets_a_voice_later(env):  # noqa: F811
    form = _form(character_id="rin", text_only="1", emotions=[{"name": "gentle"}, {"name": "开心"}],
                 lore='[{"keywords": ["年糕"], "content": "年糕是橘猫。"}]', openings='[{"text": "下雨了。"}]')
    made = await env.client.post("/api/characters/create", data=form,
                                 files=_uploads(emotion_audio_0=None, emotion_audio_1=None))
    assert made.status_code == 200 and made.json()["check"]["errors"] == 0, made.text
    pack, cid = env.chars / "rin", made.json()["character_id"]
    assert _manifest_of(pack)["emotions"] == {}
    assert "开心" in json.loads((pack / "portrait" / "expressions.json").read_text("utf-8"))["expression_sets"]
    exported = await env.client.get(f"/api/characters/{cid}/export")
    assert (await env.install(exported.content, "rin.zip", overwrite=True))["profile_id"] == cid
    behavior = (await env.client.get(f"/api/characters/{cid}/behavior")).json()["config"]
    assert behavior["openings"] == [{"title": "", "text": "下雨了。"}]
    assert behavior["lore"] == [{"keywords": ["年糕"], "content": "年糕是橘猫。"}]
    listed = (await env.client.get("/api/characters")).json()["characters"]
    assert next(c for c in listed if c["id"] == cid)["text_only"] is True
    assert (await _put(env, cid, "gentle", "こんにちは。", GENTLE)).status_code == 200
    voice = await _profile(cid)
    assert voice.ref_audio_path and voice.prompt_text == "こんにちは。", "the new clip is what the character speaks with"


async def test_an_emotion_clip_is_added_replaced_corrected_and_repaired(env):  # noqa: F811
    pack = write_pack(env.chars, "ruri", "琉璃", manifest={"custom_note": "保留", "default_emotion": "gentle"})
    cid = await _rescan_and_get_id(env.client, "琉璃")
    assert (await _put(env, cid, "happy", "やったー！", HAPPY)).status_code == 200
    rows = (await env.client.get(f"/api/characters/{cid}/voice-audition")).json()["emotions"]
    assert [(r["emotion"], r["duration_s"]) for r in rows] == [("gentle", 4.0), ("happy", 5.0)]

    # The default emotion's clip is what the voice speaks with, so the voice follows it; the old clip goes away.
    new = _wav_bytes(6.0, 300)
    assert (await _put(env, cid, "Gentle", "新しい声です。", new)).status_code == 200
    manifest = _manifest_of(pack)
    assert list(manifest["emotions"]) == ["gentle", "happy"] and manifest["custom_note"] == "保留"
    audio = manifest["emotions"]["gentle"]["audio"]
    assert (pack / audio).read_bytes() == new and not (pack / "refs" / "gentle.wav").exists()
    voice = await _profile(cid)
    assert (voice.ref_audio_path, voice.prompt_text) == (f"characters/ruri/{audio}", "新しい声です。")

    assert (await _put(env, cid, "gentle", "直した文字です。")).status_code == 200
    assert _manifest_of(pack)["emotions"]["gentle"]["audio"] == audio
    assert (await _profile(cid)).prompt_text == "直した文字です。"

    (pack / audio).unlink()
    refused = await _put(env, cid, "gentle", "直した文字です。")
    assert refused.status_code == 422 and "请选择一段" in refused.json()["detail"]
    assert (await _put(env, cid, "gentle", "直した文字です。", new)).status_code == 200
    assert (await env.client.get(f"/api/characters/{cid}/check")).json()["errors"] == 0


async def test_a_clip_that_cannot_be_used_or_saved_changes_nothing(env, monkeypatch):  # noqa: F811
    pack = write_pack(env.chars, "ruri", "琉璃")
    cid = await _rescan_and_get_id(env.client, "琉璃")
    before = _files(pack)
    for emotion, text, clip, name, expected in (
        ("happy", "やった", _wav_bytes(1.0), "a.wav", "1.0 秒"),
        ("happy", "やった", _wav_bytes(12.0), "a.wav", "12.0 秒"),
        ("happy", "やった", b"not audio", "a.wav", "读不出来"),
        ("happy", "やった", b"", "a.wav", "是空文件"),
        ("happy", "", HAPPY, "a.wav", "参考文本不能为空"),
        ("../x", "やった", HAPPY, "a.wav", "路径分隔符"),
        ("happy", "やった", HAPPY, "a.exe", "格式不支持"),
        ("happy", "やった", before["refs/gentle.wav"], "a.wav", "已经用在情绪「gentle」"),
    ):
        res = await _put(env, cid, emotion, text, clip, name)
        assert res.status_code == 422 and expected in res.json()["detail"], res.text
        assert _files(pack) == before
    real, calls = CharacterVoiceCatalog.rescan_packages_unlocked, []

    async def fails_once(self, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("database is locked")
        return await real(self, **kwargs)

    monkeypatch.setattr(CharacterVoiceCatalog, "rescan_packages_unlocked", fails_once)
    res = await _put(env, cid, "happy", "やった", HAPPY)
    assert res.status_code == 500 and "已恢复原样" in res.json()["detail"]
    assert _files(pack) == before
    builtin = next(c["id"] for c in (await env.client.get("/api/characters")).json()["characters"] if c["id"] != cid)
    assert (await _put(env, builtin, "happy", "やった", HAPPY)).status_code == 422
    assert (await _put(env, 9999, "happy", "やった", HAPPY)).status_code == 404
