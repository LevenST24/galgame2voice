"""A pack's reference language written as "jp", "日文" or "JA" works; an unknown one is refused in Chinese."""

import json
from pathlib import Path

import pytest

from galgame2voice.config import get_settings
from galgame2voice.schemas.character_manifest import EmotionConfig
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.gpt_sovits_client import describe_tts_synthesis_error
from tests.test_character_voice_catalog import _app_http, _init_isolated_env, _install_character_package


async def _rescan_with_lang(tmp_path: Path, monkeypatch, db: str, lang: str):
    await _init_isolated_env(monkeypatch, tmp_path, db)
    CharacterManager.reset_instance()
    try:
        package = _install_character_package(tmp_path, "mei", "Mei")
        manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
        manifest["emotions"]["gentle"]["lang"] = lang
        (package / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        async with _app_http() as http:
            rescan = (await http.post("/api/characters/rescan")).json()
            profiles = (await http.get("/api/voice/profiles")).json()["profiles"]
        return rescan, next((p for p in profiles if p["name"] == "Mei"), None)
    finally:
        CharacterManager.reset_instance()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_pack_with_jp_lang_gets_ja_voice(tmp_path, isolate_test_database, monkeypatch):
    _, mei = await _rescan_with_lang(tmp_path, monkeypatch, isolate_test_database, " JP ")
    assert mei is not None
    assert mei["prompt_lang"] == "ja"


@pytest.mark.asyncio
async def test_pack_with_unknown_lang_is_refused_in_chinese(tmp_path, isolate_test_database, monkeypatch):
    rescan, mei = await _rescan_with_lang(tmp_path, monkeypatch, isolate_test_database, "klingon")
    assert mei is None
    assert "emotions.gentle.lang" in rescan["catalog_warning"]
    assert "ja（日语）" in rescan["catalog_warning"]


@pytest.mark.parametrize("raw,expected", [
    ("jp", "ja"), ("Japanese", "ja"), ("日文", "ja"), ("日语", "ja"), ("JA", "ja"),
    ("cn", "zh"), ("zh-CN", "zh"), ("chinese", "zh"), ("中文", "zh"),
    ("english", "en"), ("英文", "en"), ("英语", "en"), ("all_ja", "all_ja"), ("yue", "yue"),
])
def test_emotion_lang_aliases(raw, expected):
    assert EmotionConfig(audio="a.wav", text="t", lang=raw).lang == expected


def test_unsupported_language_engine_error_points_at_pack_lang():
    hint = describe_tts_synthesis_error(
        "TTS synthesis failed with status 400: prompt_lang: jp is not supported in version v2"
    )
    assert hint and "lang" in hint and "角色包" in hint
