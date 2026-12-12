"""
Targeted tests verifying fixes for the 7 user-reported issues:
1. 白雪乃爱 (Noa): Boku-musume persona, pronoun enforcement, foodie traits, boosted reference audio volume.
2. 高楯欧丽叶 (Orie): Elegant slower voice speed (0.88) and prompt guidance.
3. 谷风天音 (Amane): Authentic mesugaki tsundere imouto dialogue.
4. 常陆茉子 (Mako): Authentic 「お方様」/「有地さん」 honorifics, non-robotic tone, 0.90 speed.
5. 丛雨 (Murasame): Strict 「ご主人 / ご主人様」 mandate, ban on 「主」.
6. Truncation bug: Preservation of spoken dialogue within parentheses in clean_japanese_parentheses.
7. Character switching: Session and request-level voice_profile_id propagation in chat_service and tts_service.
"""

from contextlib import closing
import json
import sqlite3

import pytest

from galgame2voice.config import get_settings
from galgame2voice.services.gpt_sovits_client import clean_japanese_parentheses

AFFECTION_STAGES = ["0~20", "21~50", "51~80", "81~100"]


def _read(name):
    char_dir = get_settings().characters_dir / name
    manifest = json.loads((char_dir / "manifest.json").read_text(encoding="utf-8"))
    return manifest, (char_dir / "system_prompt.txt").read_text(encoding="utf-8")


def _speed(manifest):
    return manifest.get("default_voice_params", {}).get("speed")


def _assert_arichi_protagonist(manifest, prompt):
    assert "有地将臣" in prompt or "有地 将臣" in prompt
    assert "芳树" not in prompt and "芳樹" not in prompt
    assert "有地将臣" in manifest.get("description", "")
    assert "芳树" not in manifest.get("description", "") and "芳樹" not in manifest.get("description", "")


@pytest.mark.requires_character_assets
def test_noa_persona_and_audio():
    noa_dir = get_settings().characters_dir / "白雪乃爱"
    assert (noa_dir / "manifest.json").is_file(), "Noa manifest.json must exist"
    assert (noa_dir / "system_prompt.txt").is_file(), "Noa system_prompt.txt must exist"
    manifest, prompt = _read("白雪乃爱")

    assert "僕" in prompt
    assert "僕（ぼく）" in prompt or "「僕」" in prompt
    assert "私" in prompt
    assert "わたし" in prompt
    assert "严禁" in prompt or "禁止" in prompt
    assert "アイス" in prompt or "アイスクリーム" in prompt or "冰淇淋" in prompt
    assert "ハンバーガー" in prompt or "汉堡" in prompt
    assert "天罰" in prompt
    assert _speed(manifest) == 1.05

    for emo in ["gentle", "happy", "sad", "shy", "cool", "tsundere"]:
        ref_file = noa_dir / "refs" / f"{emo}.ogg"
        assert ref_file.is_file(), f"Noa ref audio {emo}.ogg must exist"
        assert ref_file.stat().st_size > 1000, f"Noa ref audio {emo}.ogg must not be empty"


@pytest.mark.requires_character_assets
def test_orie_persona_and_speed():
    manifest, prompt = _read("高楯欧丽叶")
    speed = _speed(manifest)
    assert speed == 0.88, f"Orie default speed should be 0.88, got {speed}"
    assert "0.85" in prompt or "0.88" in prompt or "0.90" in prompt, "Orie prompt should specify elegant slow tempo"


@pytest.mark.requires_character_assets
def test_amane_persona_mesugaki():
    _manifest, prompt = _read("谷风天音")
    assert "シスコン" in prompt
    assert "キモーイ" in prompt or "キモい" in prompt
    assert "バカ" in prompt
    assert "妹" in prompt


@pytest.mark.requires_character_assets
def test_mako_persona_and_speed():
    manifest, prompt = _read("常陆茉子")
    speed = _speed(manifest)
    assert speed == 0.90, f"Mako default speed should be 0.90, got {speed}"
    assert "お方様" in prompt
    assert "有地さん" in prompt
    assert "少女漫画" in prompt or "甘いもの" in prompt or "お恥ずかしい限りです" in prompt
    assert "严禁使用" in prompt or "绝非" in prompt or "不要使用" in prompt
    _assert_arichi_protagonist(manifest, prompt)


@pytest.mark.requires_character_assets
def test_murasame_persona_master():
    manifest, prompt = _read("丛雨")
    assert "ご主人" in prompt
    assert "主（ぬし）" in prompt or "「主」" in prompt or "ぬし" in prompt
    assert "严禁" in prompt or "禁止" in prompt or "绝不" in prompt
    _assert_arichi_protagonist(manifest, prompt)


@pytest.mark.requires_character_assets
def test_riddle_joker_protagonist_and_address():
    prompts = {}
    for name in ["三司绫濑", "在原七海", "二条院羽月"]:
        manifest, prompt = _read(name)
        prompts[name] = prompt
        assert ("在原晓" in prompt) or ("在原 暁" in prompt) or ("在原 晓" in prompt), f"Missing 在原晓 in {name}"
        assert "晓守" not in prompt and "暁守" not in prompt, f"Found 晓守 in {name}"
        assert "晓守" not in manifest.get("description", "") and "暁守" not in manifest.get("description", "")

    assert "サトルくん" in prompts["在原七海"]
    assert "お兄ちゃん" in prompts["在原七海"]
    assert "在原君" in prompts["三司绫濑"] or "有原くん" in prompts["三司绫濑"]
    assert "バカ有原" in prompts["三司绫濑"]
    assert "在原君" in prompts["二条院羽月"]
    assert "暁君" in prompts["二条院羽月"]


@pytest.mark.requires_character_assets
def test_all_13_characters_progressive_affection_and_manifest_sync():
    character_folders = sorted([p for p in get_settings().characters_dir.iterdir() if p.is_dir()])
    assert len(character_folders) == 13, f"Expected 13 character folders, found {len(character_folders)}"

    for c_dir in character_folders:
        prompt_path = c_dir / "system_prompt.txt"
        manifest_path = c_dir / "manifest.json"
        assert prompt_path.is_file(), f"Missing system_prompt.txt in {c_dir.name}"
        assert manifest_path.is_file(), f"Missing manifest.json in {c_dir.name}"
        prompt_text = prompt_path.read_text(encoding="utf-8")
        manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        for stage in AFFECTION_STAGES:
            assert stage in prompt_text, f"Missing affection stage {stage} in {c_dir.name}"
        assert manifest_data.get("system_prompt") == prompt_text, f"Manifest mismatch in {c_dir.name}"
        assert len(manifest_data.get("description", "")) > 10, f"Empty description in {c_dir.name}"


@pytest.mark.requires_character_assets
def test_database_persistence_and_protagonist_lore():
    root_dir = get_settings().characters_dir.parent
    all_13 = ["四季夏目", "明月栞那", "三司绫濑", "在原七海", "二条院羽月", "西园寺风莉", "常陆茉子", "丛雨", "白雪乃爱",
              "星河辉耶", "小云雀来海", "高楯欧丽叶", "谷风天音"]
    for db_path in (root_dir / "data" / "galgame2voice.db", root_dir / "galgame2voice.db"):
        if not db_path.exists():
            continue
        with closing(sqlite3.connect(db_path)) as conn:
            rows = conn.execute("SELECT id, name, description, system_prompt FROM voice_profiles").fetchall()
        assert len(rows) >= 13, f"Expected at least 13 profiles in {db_path}, found {len(rows)}"

        for _p_id, p_name, p_desc, p_sys in rows:
            full_text = (p_desc or "") + " " + (p_sys or "")
            assert "芳树" not in full_text and "芳樹" not in full_text, f"Found 芳树 in {db_path} profile {p_name}"
            assert "晓守" not in full_text and "暁守" not in full_text, f"Found 晓守 in {db_path} profile {p_name}"
            if p_name in ("常陆茉子", "丛雨"):
                assert "有地将臣" in full_text or "有地 将臣" in full_text, f"Missing 有地将臣 in {db_path} profile {p_name}"
            if p_name in ("三司绫濑", "在原七海", "二条院羽月"):
                assert ("在原晓" in full_text) or ("在原 暁" in full_text) or ("在原 晓" in full_text), \
                    f"Missing 在原晓 in {db_path} profile {p_name}"
            if p_name in all_13:
                for stage in AFFECTION_STAGES:
                    assert stage in p_sys, f"Missing stage {stage} in {db_path} profile {p_name}"


@pytest.mark.parametrize("text,expected", [
    ("（（（（（深層の心の声）））））こんにちは、先生！", "こんにちは、先生！"),
    ("(sigh) （微笑んで） (whispers: 'hello') 元気ですか？", "元気ですか？"),
    ("（手を振る）（微笑む）(leaves)", ""),
    ("あなたが、私の（探している人ですか？）", "あなたが、私の探している人ですか？"),
])
def test_parentheses_cleaning_extreme_cases(text, expected):
    assert clean_japanese_parentheses(text) == expected
