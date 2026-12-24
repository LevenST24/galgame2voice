"""
Character Package Manifest Schema v2 for Galgame2Voice.
Defines formal JSON schema validation for character packages, emotion audio definitions,
and package integrity verification.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError, field_validator

from galgame2voice.utils.audio_spec import (
    REFERENCE_AUDIO_MAX_SECONDS,
    REFERENCE_AUDIO_MIN_SECONDS,
)
from galgame2voice.text_encoding import decode_text

# A work id is the background pack folder name; characters declare which work they belong to.
CHARACTER_WORK_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
CHARACTER_IDENTITY_MAX_LENGTH = 100

# GPT-SoVITS api_v2 answers any other language with HTTP 400 on every line.
SOVITS_LANGUAGES = frozenset({"auto", "auto_yue", "en", "zh", "ja", "yue", "ko", "all_zh", "all_ja", "all_yue", "all_ko"})
_LANGUAGE_ALIASES = {
    "jp": "ja", "japanese": "ja", "日文": "ja", "日语": "ja",
    "cn": "zh", "zh-cn": "zh", "chinese": "zh", "中文": "zh",
    "english": "en", "英文": "en", "英语": "en",
}
UNSUPPORTED_LANG_ERROR = "语言只能填 ja（日语）、zh（中文）、en（英语）等 GPT-SoVITS 支持的代码"


def _forward_slashes(value: object) -> object:
    """Accept Windows-style separators ("refs\\gentle.wav") on every platform."""
    return value.replace("\\", "/") if isinstance(value, str) else value


def clean_character_work(value: object) -> str | None:
    """Return the work id when it matches the pack pattern, else None (absent)."""
    if isinstance(value, str) and CHARACTER_WORK_RE.fullmatch(value):
        return value
    return None


class VoiceParamsConfig(BaseModel):
    """Default voice generation parameters for a character."""
    speed: float = Field(default=1.0, ge=0.1, le=3.0, description="Default speech speed factor")
    temperature: float = Field(default=0.8, ge=0.0, le=2.0, description="Default sampling temperature")
    top_k: int | None = Field(default=15, ge=1, le=100, description="Top-k sampling parameter")
    top_p: float | None = Field(default=1.0, ge=0.0, le=1.0, description="Top-p sampling parameter")


class EmotionConfig(BaseModel):
    """Reference audio definition and metadata for a specific emotion."""
    audio: str = Field(..., min_length=1, description="Relative path to reference audio, e.g., 'refs/gentle.ogg'")
    text: str = Field(..., min_length=1, description="Transcript of the reference audio")
    lang: str = Field(default="ja", description="Language code of reference audio (ja, zh, en)")
    description: str | None = Field(default=None, description="Human-readable description of this emotion")
    voice_params: VoiceParamsConfig | None = Field(default=None, description="Optional custom voice parameters for this emotion")

    _audio_separators = field_validator("audio", mode="before")(_forward_slashes)

    @field_validator("lang", mode="before")
    @classmethod
    def _engine_language(cls, value: object) -> object:
        """Accept hand-written spellings ("jp", "日文", "JA") and refuse codes the engine would reject."""
        if not isinstance(value, str):
            return value
        lang = value.strip().lower() or "ja"
        lang = _LANGUAGE_ALIASES.get(lang, lang)
        if lang not in SOVITS_LANGUAGES:
            raise ValueError(UNSUPPORTED_LANG_ERROR)
        return lang


def is_manifest_weight_undeclared(value: Any) -> bool:
    """True when a manifest weight field is omitted, null, or blank."""
    return value is None or (isinstance(value, str) and not value.strip())


class CharacterManifest(BaseModel):
    """Validated schema for character package manifest.json."""
    id: str = Field(..., min_length=1, max_length=CHARACTER_IDENTITY_MAX_LENGTH, description="Unique machine-readable character identifier")
    name: str = Field(..., min_length=1, max_length=CHARACTER_IDENTITY_MAX_LENGTH, description="Display name of the character")
    version: str = Field(default="1.0.0", description="Character package semantic version")
    description: str = Field(default="", description="Character background or lore description")
    system_prompt: str | None = Field(default="", description="Personality prompt template")
    default_emotion: str | None = Field(default="gentle", description="Default emotion identifier")
    default_voice_params: VoiceParamsConfig = Field(default_factory=VoiceParamsConfig)
    gpt_weights: str | None = Field(default=None, description="Path or pointer to GPT model weights")
    sovits_weights: str | None = Field(default=None, description="Path or pointer to SoVITS model weights")
    weights_included: bool | None = Field(default=None, description="Whether voice model weights are bundled in this package")
    emotions: dict[str, EmotionConfig] = Field(default_factory=dict, description="Emotion to reference audio mapping")
    text_only: bool = Field(default=False, description="Made without a voice on purpose, so emotions may be empty")
    is_default: bool = Field(default=False, description="Whether this character is the default character")
    aliases: list[str] = Field(default_factory=list, description="Optional alternate names or aliases for matching")
    portrait: dict[str, Any] | None = Field(default=None, description="Optional portrait metadata")
    # Cleaned on read (clean_character_work): a bad optional value must not invalidate the package.
    work: str | None = Field(default=None, description="Background work/pack this character belongs to")

    _weight_separators = field_validator("gpt_weights", "sovits_weights", mode="before")(_forward_slashes)


class CharacterManifestV2(CharacterManifest):
    """
    Formal Character Package Manifest Schema v2.
    Fully backward-compatible with v1 manifests while supporting schema versioning,
    enhanced voice parameters, and strict reference audio constraints.
    """
    manifest_version: str = Field(default="2.0", description="Manifest schema version (e.g. 2.0)")
    default_emotion: str | None = Field(default="gentle", description="Default emotion identifier")


MAX_MANIFEST_BYTES = 1024 * 1024
# Layered portrait indexes (portrait/layers.json) list every face/layer of every look
# and legitimately grow past 1 MiB in real packs.
MAX_PORTRAIT_INDEX_BYTES = 16 * 1024 * 1024


class ManifestTooLargeError(ValueError):
    """Raised when manifest.json exceeds MAX_MANIFEST_BYTES."""


def read_manifest_text(path: Path, *, max_bytes: int = MAX_MANIFEST_BYTES) -> str:
    """Reads a pack's JSON file saved as UTF-8, UTF-16 or ANSI (GBK) by a Windows editor."""
    if path.stat().st_size > max_bytes:
        limit = f"{max_bytes // (1024 * 1024)} MiB"
        raise ManifestTooLargeError(f"{path.name} 太大（超过 {limit}），不是正常的角色包清单")
    with path.open("rb") as fh:
        return decode_text(fh.read())


def text_encoding_error(filename: str) -> str:
    return f"{filename} 的文字编码无法识别，请用记事本打开后“另存为”，编码选 UTF-8"


def manifest_json_error(exc: Exception) -> str:
    if isinstance(exc, ManifestTooLargeError):
        return "manifest.json 太大（超过 1 MiB），不是正常的角色包清单"
    if isinstance(exc, UnicodeDecodeError):
        return text_encoding_error("manifest.json")
    if isinstance(exc, json.JSONDecodeError):
        return f"manifest.json 不是有效的 JSON（第 {exc.lineno} 行附近）"
    return "manifest.json 不是有效的 JSON"


def manifest_schema_error(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        missing: list[str] = []
        invalid: list[str] = []
        for err in exc.errors():
            field = ".".join(str(part) for part in err.get("loc", ()))
            if field and field not in missing and field not in invalid:
                reason = (err.get("ctx") or {}).get("error")
                if str(reason) == UNSUPPORTED_LANG_ERROR:
                    field = f"{field}（{reason}）"
                (missing if err.get("type") == "missing" else invalid).append(field)
        parts = [
            *([f"缺少 {'、'.join(missing)}"] if missing else []),
            *([f"{'、'.join(invalid)} 的格式不对"] if invalid else []),
        ]
        if parts:
            return ("manifest.json " if missing else "manifest.json 中 ") + "；".join(parts)
    return "manifest.json 的格式不对"


def no_emotions_error() -> str:
    return "未定义任何 emotions 情感参考音频配置"


def emotion_audio_missing_error(emotion: str, audio: str) -> str:
    return f"情感 '{emotion}' 的参考音频不存在: {audio}"


def emotion_audio_unreadable_error(emotion: str, audio: str) -> str:
    return f"情感 '{emotion}' 的音频文件无法读取或时长未知: {audio}"


def emotion_audio_duration_error(emotion: str, duration: float, audio: str) -> str:
    return (
        f"情感 '{emotion}' 的参考音频时长 {duration:.2f} 秒，不在 "
        f"{REFERENCE_AUDIO_MIN_SECONDS:g} 到 {REFERENCE_AUDIO_MAX_SECONDS:g} 秒范围内: {audio}"
    )


def validate_character_package(character_dir: Path) -> tuple[bool, list[str]]:
    """
    Validates a character package directory on disk with the same checks the app
    runs when it loads or imports the package, so a package that passes here is
    one players can use.
    Returns (is_valid, list_of_errors).
    """
    char_dir = Path(character_dir).resolve()
    if not char_dir.is_dir():
        return False, [f"目录不存在: {char_dir}"]

    manifest_path = char_dir / "manifest.json"
    if not manifest_path.is_file():
        return False, [f"缺少 manifest.json 配置文件: {manifest_path}"]

    # Imported here: the character manager imports this module.
    from galgame2voice.services.character_manager import CharacterManager

    pkg = CharacterManager(char_dir.parent)._load_and_validate_package(
        char_dir, manifest_path, package_only=True
    )
    return pkg.is_valid, pkg.validation_errors


__all__ = [
    "VoiceParamsConfig",
    "EmotionConfig",
    "CharacterManifest",
    "CharacterManifestV2",
    "CHARACTER_IDENTITY_MAX_LENGTH",
    "CHARACTER_WORK_RE",
    "clean_character_work",
    "is_manifest_weight_undeclared",
    "emotion_audio_duration_error",
    "emotion_audio_missing_error",
    "emotion_audio_unreadable_error",
    "manifest_json_error",
    "manifest_schema_error",
    "no_emotions_error",
    "validate_character_package",
]
