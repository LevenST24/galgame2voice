"""Unit tests for galgame2voice.adapters.registry and galgame2voice.schemas.character_manifest."""

from __future__ import annotations

import json
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from galgame2voice.adapters.llm import (
    AnthropicAdapter,
    GeminiLLMAdapter,
    OpenAICompatibleLLMAdapter,
)
from galgame2voice.adapters.registry import (
    ADAPTER_CLASS_MAP,
    PROVIDER_PRESETS,
    get_llm_adapter,
    get_provider_preset,
    list_provider_presets,
)
from galgame2voice.schemas.character_manifest import (
    CharacterManifestV2,
    EmotionConfig,
    VoiceParamsConfig,
    clean_character_work,
    emotion_audio_duration_error,
    emotion_audio_missing_error,
    emotion_audio_unreadable_error,
    manifest_json_error,
    no_emotions_error,
    validate_character_package,
)


# ---------------------------------------------------------------------------
# Adapter Registry
# ---------------------------------------------------------------------------


def test_provider_presets_and_adapter_class_map_consistency():
    presets = list_provider_presets()
    assert len(presets) == len(PROVIDER_PRESETS)
    assert set(ADAPTER_CLASS_MAP.keys()) == set(PROVIDER_PRESETS.keys())
    for item in presets:
        assert "adapter_class" not in item
        assert "stt_adapter_class" not in item

    assert get_provider_preset("OpenAI")["id"] == "openai"
    assert get_provider_preset("nonexistent-provider") is None


def test_get_llm_adapter_by_id_dict_and_object_config():
    gemini = get_llm_adapter("GEMINI", api_key="k1")
    assert isinstance(gemini, GeminiLLMAdapter)
    assert gemini.default_model == PROVIDER_PRESETS["gemini"]["default_chat_model"]

    fallback = get_llm_adapter("unknown-llm", api_key="k2")
    assert isinstance(fallback, OpenAICompatibleLLMAdapter)
    assert fallback.base_url == "https://api.openai.com/v1"

    cfg_dict = {
        "provider_type": "anthropic",
        "api_key": "k-dict",
        "api_base_url": "https://custom.anthropic.local/v1",
        "custom_headers": {"X-Test": "1"},
    }
    anth = get_llm_adapter(cfg_dict)
    assert isinstance(anth, AnthropicAdapter)
    assert anth.api_key == "k-dict"
    assert anth.base_url == "https://custom.anthropic.local/v1"

    cfg_obj = SimpleNamespace(
        id="openai",
        provider_type="openai",
        api_key="k-obj",
        base_url="https://obj.example/v1",
        custom_headers=None,
        reasoning_effort="medium",
    )
    oa = get_llm_adapter(cfg_obj, api_key="override-key")
    assert isinstance(oa, OpenAICompatibleLLMAdapter)
    assert oa.api_key == "override-key"
    assert oa.base_url == "https://obj.example/v1"


# ---------------------------------------------------------------------------
# Character Manifest Schema
# ---------------------------------------------------------------------------


def test_clean_character_work():
    assert clean_character_work("pack_01-A") == "pack_01-A"
    assert clean_character_work("a" * 64) == "a" * 64
    assert clean_character_work("a" * 65) is None
    assert clean_character_work("") is None
    assert clean_character_work("bad/pack") is None
    assert clean_character_work(123) is None


def test_manifest_models_validation_and_defaults():
    vp = VoiceParamsConfig()
    assert vp.speed == 1.0
    with pytest.raises(ValidationError):
        VoiceParamsConfig(speed=0.05)

    manifest = CharacterManifestV2(
        id="heroine",
        name="Heroine",
        emotions={
            "gentle": EmotionConfig(audio="refs/gentle.wav", text="Hello"),
        },
    )
    assert manifest.manifest_version == "2.0"
    assert manifest.default_emotion == "gentle"

    with pytest.raises(ValidationError):
        CharacterManifestV2(id="", name="Heroine")


def test_validate_character_package_error_cases_and_success(tmp_path: Path, monkeypatch):
    # 1. Missing directory
    ok, errs = validate_character_package(tmp_path / "missing_dir")
    assert ok is False and len(errs) == 1

    # 2. Missing manifest.json
    pkg = tmp_path / "char_pkg"
    pkg.mkdir()
    ok, errs = validate_character_package(pkg)
    assert ok is False and "manifest.json" in errs[0]

    # 3. Invalid JSON
    manifest_file = pkg / "manifest.json"
    manifest_file.write_text("{not-json", encoding="utf-8")
    ok, errs = validate_character_package(pkg)
    assert ok is False and errs[0].startswith(manifest_json_error(ValueError("")).split(":")[0])

    # 4. Schema validation failure
    manifest_file.write_text(json.dumps({"id": "", "name": "X"}), encoding="utf-8")
    ok, errs = validate_character_package(pkg)
    assert ok is False and "manifest.json" in errs[0] and "id" in errs[0]

    # 5. No emotions
    manifest_file.write_text(json.dumps({"id": "c1", "name": "C1", "emotions": {}}), encoding="utf-8")
    ok, errs = validate_character_package(pkg)
    assert ok is False and errs == [no_emotions_error()]

    # 6. Missing audio file
    manifest_payload = {
        "id": "c1",
        "name": "C1",
        "emotions": {
            "gentle": {"audio": "refs/gentle.wav", "text": "Hi"},
        },
    }
    manifest_file.write_text(json.dumps(manifest_payload), encoding="utf-8-sig")
    ok, errs = validate_character_package(pkg)
    assert ok is False and errs == [emotion_audio_missing_error("gentle", "refs/gentle.wav")]

    # Create dummy audio file
    ref_audio = pkg / "refs" / "gentle.wav"
    ref_audio.parent.mkdir(parents=True)
    ref_audio.write_bytes(b"RIFF")

    # 7. Unreadable audio
    ok, errs = validate_character_package(pkg)
    assert ok is False and errs == [emotion_audio_unreadable_error("gentle", "refs/gentle.wav")]

    def _write_wav(path: Path, seconds: float, sample_rate: int = 8000) -> None:
        with wave.open(str(path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(b"\x00\x00" * int(seconds * sample_rate))

    # 8. Out-of-range duration
    _write_wav(ref_audio, 2.5)
    ok, errs = validate_character_package(pkg)
    assert ok is False and errs == [emotion_audio_duration_error("gentle", 2.5, "refs/gentle.wav")]

    # 9. Valid duration (inclusive boundary 3.0s)
    _write_wav(ref_audio, 3.0)
    ok, errs = validate_character_package(pkg)
    assert ok is True and errs == []
