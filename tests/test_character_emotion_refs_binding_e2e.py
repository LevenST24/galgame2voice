"""E2E tests for character emotion reference binding, synonym normalization, and fallback validation."""

from __future__ import annotations

import json
from pathlib import Path
import struct
import wave

import pytest

from galgame2voice.config import get_settings
from galgame2voice.services.character_manager import CharacterManager, get_character_manager
from galgame2voice.services.emotion_references import normalize_emotion, resolve_emotion_reference


def _write_wav(path: Path, duration_sec: float = 4.0, sample_rate: int = 8000, fill_value: int = 0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(duration_sec * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack("<h", fill_value) * n_frames)


def _create_emotion_pack(chars_dir: Path, folder_name: str, *, char_id: str, name: str) -> Path:
    pack_dir = chars_dir / folder_name
    pack_dir.mkdir(parents=True, exist_ok=True)
    _write_wav(pack_dir / "refs" / "gentle.wav", fill_value=10)
    _write_wav(pack_dir / "refs" / "happy.wav", fill_value=20)
    _write_wav(pack_dir / "refs" / "sad.wav", fill_value=30)
    manifest = {
        "id": char_id,
        "name": name,
        "aliases": [folder_name],
        "default_emotion": "gentle",
        "system_prompt": f"You are {name}.",
        "emotions": {
            "gentle": {
                "audio": "refs/gentle.wav",
                "text": "こんにちは。",
                "lang": "ja",
            },
            "happy": {
                "audio": "refs/happy.wav",
                "text": "わーい！嬉しいです！",
                "lang": "ja",
            },
            "sad": {
                "audio": "refs/sad.wav",
                "text": "ちょっと寂しいですね。",
                "lang": "ja",
            },
        },
    }
    (pack_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return pack_dir


@pytest.fixture
def emotion_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    chars_dir = tmp_path / "characters"
    chars_dir.mkdir(parents=True, exist_ok=True)
    settings = get_settings()
    monkeypatch.setattr(type(settings), "characters_dir", property(lambda _self: chars_dir))
    monkeypatch.setenv("CHARACTERS_DIR", str(chars_dir))
    CharacterManager.reset_instance()

    _create_emotion_pack(chars_dir, "yuzu_pack", char_id="yuzu", name="Yuzu")
    mgr = get_character_manager()
    mgr.discover_characters()
    yield chars_dir, mgr
    CharacterManager.reset_instance()


def test_emotion_synonym_normalization() -> None:
    assert normalize_emotion("cheerful") == "happy"
    assert normalize_emotion("开心") == "happy"
    assert normalize_emotion("悲しい") == "sad"
    assert normalize_emotion("unknown_mood") == "gentle"
    assert normalize_emotion(None) == "gentle"


def test_emotion_reference_binding_and_fallback(emotion_env) -> None:
    chars_dir, _ = emotion_env

    # Direct emotion binding
    happy_ref = resolve_emotion_reference("yuzu", "happy", base_dir=chars_dir)
    assert happy_ref is not None
    assert happy_ref["emotion"] == "happy"
    assert happy_ref["prompt_lang"] == "ja"
    assert Path(happy_ref["ref_audio_path"]).name == "happy.wav"
    assert Path(happy_ref["ref_audio_path"]).is_file()

    # Synonym binding (Japanese/Chinese/English -> canonical)
    synonym_ref = resolve_emotion_reference("yuzu", "嬉しい", base_dir=chars_dir)
    assert synonym_ref is not None
    assert synonym_ref["emotion"] == "happy"
    assert Path(synonym_ref["ref_audio_path"]).name == "happy.wav"

    # Missing emotion falls back to default_emotion ("gentle")
    fallback_ref = resolve_emotion_reference("yuzu", "angry", base_dir=chars_dir)
    assert fallback_ref is not None
    assert fallback_ref["emotion"] == "gentle"
    assert Path(fallback_ref["ref_audio_path"]).name == "gentle.wav"

    # Unknown character falls back to discovered character or returns None cleanly
    unknown_char_ref = resolve_emotion_reference("nonexistent_char", "happy", base_dir=chars_dir)
    assert unknown_char_ref is None or Path(unknown_char_ref["ref_audio_path"]).is_file()
