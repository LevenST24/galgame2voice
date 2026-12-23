"""The check before an export: what stops it, what only warns, and what the author is told."""

from __future__ import annotations

import json

import pytest

from tests.test_character_pack_export import PORTRAIT, _rescan_and_get_id, write_pack
from tests.test_character_package_import import _wav_bytes, env  # noqa: F401

LAYERS = "portrait/layers.json"
EXPRESSIONS = "portrait/expressions.json"
V2 = {
    "default_costume": "c", "costumes": {"c": {"sprites": {"smile": {"file": "gone.png"}}}},
    "faces": {"smile": {"label": "笑"}}, "expression_sets": {"happy": [{"id": "smile"}]},
}


def _emotion(audio: object = "refs/gentle.wav", text: str = "声。", **extra) -> dict:
    return {"emotions": {"gentle": {"audio": audio, "text": text, "lang": "ja", **extra}}}


def _two(name: str, audio: str = "refs/2.wav") -> dict:
    return {"emotions": {**_emotion()["emotions"], name: {"audio": audio, "text": "声。", "lang": "ja"}}}


NO_MODELS = {"gpt.ckpt": None, "sovits.pth": None}
UNDECLARED = {"gpt_weights": "", "sovits_weights": None}


# (expected "error:code" / "warning:code", words the author reads, changed files, changed manifest keys, has models)
@pytest.mark.parametrize(("expected", "words", "files", "manifest", "weights"), [
    ([], "", {}, {"manifest_version": "2.0", "version": "1.0.0", "portrait": {"default_costume": "default"}}, True),
    (["error:manifest_missing"], "缺少 manifest.json", {"manifest.json": None}, {}, True),
    (["error:manifest_invalid_json"], "JSON", {"manifest.json": b"{ broken"}, {}, True),
    (["error:manifest_invalid_json"], "根节点必须是", {"manifest.json": b"[]"}, {}, True),
    (["error:manifest_invalid_schema"], "lang", {}, _emotion(lang="xx"), True),
    (["error:unsupported_manifest_version"], "manifest_version 改为 2.0", {}, {"manifest_version": "3.0"}, True),
    (["warning:version_format"], "1.0.0", {}, {"version": "1.0"}, True),
    # Voice models: a missing or empty one stops a full export, one kept elsewhere is only left out.
    (["error:weight_missing", "error:weight_missing"], "引用的 GPT 权重文件不存在（gpt.ckpt）", NO_MODELS, {}, True),
    (["error:weight_empty"], "SoVITS 权重文件「sovits.pth」是空文件", {"sovits.pth": b""}, {}, True),
    (["error:weight_empty"], "「sovits.pth」是空文件", {"sovits.pth": b""}, UNDECLARED, True),
    (["warning:weight_outside_pack"] * 2, "对方需要自己配置", NO_MODELS,
     {"gpt_weights": "C:/GPT/x.ckpt", "sovits_weights": "../shared/x.pth"}, True),
    (["error:pack_path_escape"], "越界路径", {}, {"gpt_weights": "%2e%2e/%2e%2e/gpt.ckpt"}, True),
    (["warning:profile_weight_missing"] * 2, "「gpt.ckpt」找不到，导出的角色包不含该权重", NO_MODELS, UNDECLARED, True),
    (["warning:text_only_no_weights"], "只能文字聊天", {}, {}, False),
    (["warning:text_only_no_weights"], "缺少 sovits_weights", {"gpt.ckpt": b"G"}, {"gpt_weights": "GPT.ckpt"}, False),
    # Reference clips: what the voice engine or the importer would refuse.
    (["error:no_emotions"], "至少配置一个情绪", {}, {"emotions": {}}, True),
    (["error:emotion_text_empty"], "参考文本为空", {}, _emotion(text="  "), True),
    (["error:emotion_audio_missing"], "请补齐该音频文件", {"refs/gentle.wav": None}, {}, True),
    (["error:emotion_audio_missing"], "不在角色包目录内", {}, _emotion("C:/host/a.wav"), True),
    (["error:pack_path_escape"], "越界路径", {}, _emotion("../outside.wav"), True),
    (["error:emotion_audio_unreadable"], "请检查文件是否损坏", {"refs/gentle.wav": b"NOT AUDIO"}, {}, True),
    (["error:emotion_audio_duration"], "3–10 秒", {"refs/gentle.wav": _wav_bytes(1.5)}, {}, True),
    (["error:emotion_audio_duration"], "3–10 秒", {"refs/gentle.wav": _wav_bytes(12.0)}, {}, True),
    (["error:emotion_audio_duplicate"], "内容完全重复", {"refs/2.wav": _wav_bytes()}, _two("happy"), True),
    (["error:emotion_audio_duplicate"] * 2, "指向同一个参考音频文件", {}, _two("happy", "refs/gentle.wav"), True),
    (["warning:default_emotion_missing"], "默认情绪「angry」不在", {}, {"default_emotion": "angry"}, True),
    (["warning:emotion_name_unused"], "把名字改成 happy", {"refs/2.wav": _wav_bytes(5.0)}, _two("开心"), True),
    (["warning:emotion_name_unused"], "仅使用这 7 种", {"refs/2.wav": _wav_bytes(5.0)}, _two("surprised"), True),
    ([], "", {"refs/2.wav": _wav_bytes(5.0)}, {**_two("normal"), "default_emotion": "normal"}, True),
    (["warning:behavior_invalid"], "导出时会被略去", {"behavior.json": b"{ broken"}, {}, True),
    # Portraits only warn: the character still talks without them.
    (["warning:portrait_manifest_invalid"], "缺少 layers.json",
     {"portrait/manifest.json": None}, {"portrait": {"default_costume": "x"}}, True),
    ([], "", {LAYERS: b"{ broken"}, {"portrait": {"enabled": False}}, True),
    (["warning:portrait_manifest_invalid"], "不是合法的 JSON", {LAYERS: b"{ broken"}, {}, True),
    (["warning:portrait_default_missing"], "默认服装或默认表情配置无效", {LAYERS: {"version": 3}}, {}, True),
    (["warning:portrait_manifest_invalid"], "不是合法的 JSON", {EXPRESSIONS: b"[]"}, {}, True),
    (["warning:portrait_manifest_invalid"], "缺少有效的 costumes", {EXPRESSIONS: {**V2, "costumes": 1}}, {}, True),
    (["warning:portrait_manifest_invalid"], "缺少有效的 faces", {EXPRESSIONS: {**V2, "faces": {}}}, {}, True),
    (["warning:portrait_assets_missing"], "portrait/c/gone.png", {EXPRESSIONS: V2}, {}, True),
    (["warning:portrait_default_missing"] * 4, "默认表情「angry」不存在",
     {"portrait/manifest.json": {**PORTRAIT, "default_costume": "summer", "default_face": "angry"}},
     {"portrait": {"default_costume": "x", "default_face": "y"}}, True),
])
async def test_each_problem_is_reported_and_only_errors_stop_the_export(
    env, expected, words, files, manifest, weights,  # noqa: F811
):
    given = {"weights": ("gpt.ckpt", "sovits.pth") if weights else None}
    pack = write_pack(env.chars, "clean", "晴空", **given)
    cid = await _rescan_and_get_id(env.client, "晴空")
    data = json.loads((pack / "manifest.json").read_text("utf-8"))
    changes = {"manifest.json": {**data, **manifest}, **files}
    for rel, content in changes.items():
        if content is None:
            (pack / rel).unlink()
            continue
        (pack / rel).parent.mkdir(parents=True, exist_ok=True)
        (pack / rel).write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())
    report = (await env.client.get(f"/api/characters/{cid}/check")).json()
    assert sorted(f"{i['severity']}:{i['code']}" for i in report["issues"]) == sorted(expected), report
    assert not expected or any(words in issue["message"] for issue in report["issues"]), report
    assert str(env.root) not in json.dumps(report, ensure_ascii=False)
    errors = [i for i in report["issues"] if i["severity"] == "error"]
    assert (report["ok"], report["errors"]) == (not errors, len(errors))
    export = await env.client.get(f"/api/characters/{cid}/export")
    assert export.status_code == (200 if not errors else 400 if errors[0]["code"] == "pack_path_escape" else 422)
    if export.status_code == 422:
        assert export.json()["detail"]["issues"] == report["issues"] and "角色包导出前检查未通过" in export.text
    # A light pack is not held up by the models.
    light = (await env.client.get(f"/api/characters/{cid}/check", params={"include_weights": "false"})).json()
    assert [i["code"] for i in light["issues"]] == [
        i["code"] for i in report["issues"] if "权重" not in i["message"]
    ]
