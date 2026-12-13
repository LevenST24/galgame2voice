"""A package zipped by Explorer on Japanese Windows (cp932 names, no UTF-8 flag) keeps its Japanese folder name
when only the folder name is non-ASCII (clip and weight files have plain names)."""

from __future__ import annotations

import json

import pytest

from tests.test_character_package_import import _legacy_zip, _wav_bytes, env  # noqa: F401


@pytest.mark.parametrize(("folder", "name"), [("アリス", "アリス"), ("四季ナツメ", "Natsume"), ("夏目", "夏目")])
async def test_japanese_windows_zip_with_ascii_clip_names_keeps_folder_name(env, folder, name):  # noqa: F811
    manifest = {
        "id": "alice", "name": name, "system_prompt": "あなたはアリス",
        "gpt_weights": "gpt.ckpt", "sovits_weights": "sovits.pth",
        "emotions": {"gentle": {"audio": "refs/gentle.wav", "text": "優しい声。", "lang": "ja"}},
    }
    blob = _legacy_zip({
        f"{folder}/manifest.json": json.dumps(manifest, ensure_ascii=False).encode(),
        f"{folder}/refs/gentle.wav": _wav_bytes(),
        f"{folder}/gpt.ckpt": b"x" * 1024,
        f"{folder}/sovits.pth": b"y" * 1024,
    }, "cp932")
    response = await env.post(blob, f"{folder}.zip")
    assert response.status_code == 200, response.text
    assert response.json()["imported"][0]["folder"] == folder
    assert sorted(p.name for p in (env.root / "characters").iterdir()) == [folder]


async def test_chinese_windows_zip_with_ascii_clip_names_stays_gbk(env):  # noqa: F811
    manifest = {
        "id": "yuzu", "name": "柚子", "system_prompt": "你是柚子",
        "gpt_weights": "gpt.ckpt", "sovits_weights": "sovits.pth",
        "emotions": {"gentle": {"audio": "refs/gentle.wav", "text": "温柔的声音。", "lang": "zh"}},
    }
    blob = _legacy_zip({
        "四季夏目/manifest.json": json.dumps(manifest, ensure_ascii=False).encode(),
        "四季夏目/refs/gentle.wav": _wav_bytes(),
        "四季夏目/gpt.ckpt": b"x" * 1024,
        "四季夏目/sovits.pth": b"y" * 1024,
    }, "gbk")
    response = await env.post(blob, "四季夏目.zip")
    assert response.status_code == 200, response.text
    assert response.json()["imported"][0]["folder"] == "四季夏目"
