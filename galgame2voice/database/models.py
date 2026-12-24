"""
Pydantic data models and schemas for SQLite entities in galgame2voice.
Includes DB representations, Create/Update DTOs, and Safe Response models.
"""

import json
from typing import Any, Literal
from pydantic import BaseModel, Field, ConfigDict, ValidationError, model_validator


from galgame2voice.database.models_config import (
    ProviderBase as ProviderBase,
    ProviderCreate as ProviderCreate,
    ProviderInDB as ProviderInDB,
    ProviderResponse as ProviderResponse,
    ProviderUpdate as ProviderUpdate,
    SettingsBase as SettingsBase,
    SettingsInDB as SettingsInDB,
    SettingsResponse as SettingsResponse,
    SettingsUpdate as SettingsUpdate,
    VoiceProfileBase as VoiceProfileBase,
    VoiceProfileCreate as VoiceProfileCreate,
    VoiceProfileInDB as VoiceProfileInDB,
    VoiceProfileResponse as VoiceProfileResponse,
    VoiceProfileUpdate as VoiceProfileUpdate,
)


# ==================== Session Models ====================

class SessionBase(BaseModel):
    id: str
    channel: str = "web"
    user_id: str = ""
    voice_profile_id: int | None = 1
    custom_system_prompt: str | None = None
    title: str = ""
    settings_json: str | None = None
    token_budget: int = 4096


class SessionInDB(SessionBase):
    created_at: str | None = None
    updated_at: str | None = None
    model_config = ConfigDict(from_attributes=True)


class SessionResponse(SessionInDB):
    pass


# ==================== Message Models ====================

class ReplyLineAct(BaseModel):
    model_config = ConfigDict(strict=True)

    face: str = ""
    pose: str = ""
    motion: Literal["nod", "bounce", "startle", "sigh", "fidget", "head-shake", "lean-in", "step-back"] | None = None
    move: Literal["approach", "retreat", "closeup", "left", "right", "center"] | None = None
    blush: bool = False
    fx: Literal["sweat", "anger", "heart", "sparkle", "question", "exclamation"] | None = None
    scene: str | None = None
    place: str | None = Field(default=None, max_length=20)
    aside: bool = False  # Narration, not the character speaking
    by: str = Field(default="", max_length=200)  # The guest who says this line, when it is not the character


class ReplyLineChunk(BaseModel):
    model_config = ConfigDict(strict=True)

    index: int = Field(ge=0)
    line: int = Field(ge=0)
    audio_url: str
    sentence: str


class ReplyLineAudio(BaseModel):
    model_config = ConfigDict(strict=True)

    status: Literal["ready", "skipped", "failed"]
    chunks: list[ReplyLineChunk]
    generated_at: int | None = Field(default=None, ge=0)
    voice_profile_id: int | None = Field(default=None, ge=1)
    voice_name: str | None = Field(default=None, max_length=100)


class ReplyLineRecord(BaseModel):
    """Shared complete record shape for persistence, history and backup export."""

    model_config = ConfigDict(strict=True)

    index: int = Field(ge=0)
    zh: str = Field(max_length=10000)
    ja: str = Field(max_length=10000)
    emotion: str = Field(max_length=32)
    act: ReplyLineAct
    audio: ReplyLineAudio


def decode_lines(raw: Any) -> list[dict[str, Any]] | None:
    """Validate the complete array, falling back to legacy text on malformed data."""
    if raw is None:
        return None
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(parsed, list):
            return None
        return [ReplyLineRecord.model_validate(item).model_dump(exclude_unset=True) for item in parsed]
    except (ValueError, TypeError, ValidationError):
        return None


class MessageBase(BaseModel):
    session_id: str
    role: str
    content_chinese: str
    content_japanese: str = ""
    audio_url: str = ""
    latency_ms: int = 0
    lines: list[dict[str, Any]] | None = None
    reply_to_message_id: int | None = None
    picture: str = ""  # A picture the player showed, by its name in audio/pictures

    @model_validator(mode="before")
    @classmethod
    def _validate_lines(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "lines" not in data and "lines_json" in data:
                data = {**data, "lines": decode_lines(data.get("lines_json"))}
            elif "lines" in data:
                data = {**data, "lines": decode_lines(data["lines"])}
        return data


class MessageCreate(MessageBase):
    pass


class MessageInDB(MessageBase):
    id: int
    created_at: str | None = None
    model_config = ConfigDict(from_attributes=True)


class MessageResponse(MessageInDB):
    pass


# ==================== TTS Options Helper ====================

class TtsOptions(BaseModel):
    speed_factor: float = Field(default=1.0, ge=0.1, le=3.0)
    temperature: float = Field(default=1.0, ge=0.0, le=2.0)
    top_k: int = Field(default=15, ge=1, le=100)
    top_p: float = Field(default=1.0, ge=0.0, le=1.0)
    seed: int = -1
    batch_size: int = Field(default=1, ge=1, le=16)
    text_split_method: str = "cut1"
    fragment_interval: float = Field(default=0.3, ge=0.0, le=5.0)


# ==================== TTS Cache & Metrics Models ====================

class TtsCacheEntry(BaseModel):
    cache_key: str
    text: str
    clean_text: str
    voice_profile_id: int | None = 1
    params_hash: str
    file_path: str
    file_size: int
    duration_ms: int = 0
    hit_count: int = 0
    created_at: str | None = None
    last_accessed_at: str | None = None
    model_config = ConfigDict(from_attributes=True)


class CacheStatsResponse(BaseModel):
    total_files: int = 0
    # Alias consumed by the dashboard (global_settings.js); kept in sync with
    # total_files so the frontend's `total_entries` read resolves correctly.
    total_entries: int = 0
    total_size_bytes: int = 0
    total_size_mb: float = 0.0
    total_hits: int = 0
    total_misses: int = 0
    hit_rate_percent: float = 0.0
    memory_hits: int = 0
    db_hits: int = 0
    estimated_saved_seconds: float = 0.0


# ==================== Memory & Affection Models ====================

class UserMemoryBase(BaseModel):
    user_id: str = "default_user"
    character_id: int | None = 1
    category: str = "preference"  # 'nickname', 'preference', 'promise', 'identity', 'event', 'taboo'
    fact_key: str
    fact_value: str
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    source_message_id: int | None = None
    recall_count: int = 0
    last_recalled_at: str | None = None
    fulfilled_at: str | None = None


class UserMemoryCreate(UserMemoryBase):
    pass


class UserMemoryInDB(UserMemoryBase):
    id: int
    created_at: str | None = None
    updated_at: str | None = None
    model_config = ConfigDict(from_attributes=True)


class UserMemoryResponse(UserMemoryInDB):
    pass


class CharacterAffectionBase(BaseModel):
    user_id: str = "default_user"
    character_id: int = 1
    affection_score: int = Field(default=0, ge=0, le=100)
    affection_level: int = Field(default=1, ge=1, le=5)
    current_emotion: str = "normal"
    interaction_count: int = 0
    daily_points_earned: int = 0
    last_interaction_date: str = ""
    unlocked_dialogues: list[str] = Field(default_factory=list)
    custom_nickname: str | None = None


class CharacterAffectionUpdate(BaseModel):
    affection_score: int | None = Field(default=None, ge=0, le=100)
    affection_level: int | None = Field(default=None, ge=1, le=5)
    current_emotion: str | None = None
    interaction_count: int | None = None
    daily_points_earned: int | None = None
    last_interaction_date: str | None = None
    unlocked_dialogues: list[str] | None = None
    custom_nickname: str | None = None


class CharacterAffectionResponse(CharacterAffectionBase):
    id: int
    level_name: str = "初识/生疏"
    created_at: str | None = None
    updated_at: str | None = None
    model_config = ConfigDict(from_attributes=True)


