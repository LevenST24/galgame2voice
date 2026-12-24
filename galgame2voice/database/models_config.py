"""
Configuration, provider, and voice profile Pydantic models for galgame2voice.
"""

from typing import Any, Literal
from pydantic import BaseModel, Field, ConfigDict, model_validator


# ==================== Settings Models ====================

class SettingsBase(BaseModel):
    active_provider_id: str = "deepseek"
    active_voice_profile_id: int | None = None
    gpt_sovits_url: str = "http://127.0.0.1:9880"
    audio_output_dir: str = "audio"
    audio_retention_minutes: int = Field(default=30, ge=1)
    voice_keep_days: int = Field(default=7, ge=0)  # Chat voices not played for this long are removed; 0 keeps them
    audio_cleanup_interval_sec: int = Field(default=600, ge=10)
    speed_factor: float = Field(default=1.0, ge=0.1, le=3.0)
    temperature: float = Field(default=1.0, ge=0.0, le=2.0)
    top_k: int = Field(default=15, ge=1, le=100)
    top_p: float = Field(default=1.0, ge=0.0, le=1.0)
    seed: int = Field(default=-1)
    batch_size: int = Field(default=1, ge=1, le=16)
    text_split_method: str = "cut1"
    fragment_interval: float = Field(default=0.3, ge=0.0, le=5.0)
    allow_private_llm_endpoints: bool = False  # Permit private/loopback LLM provider base URLs
    console_url: str = ""
    max_history_messages: int = Field(default=10, ge=1, le=100)
    inference_precision: str = "auto"  # "auto" (probe), "fp16" (half), "fp32" (single), or "cpu" (force CPU fp32)
    stt_engine: str | None = "browser"


class SettingsUpdate(BaseModel):
    active_provider_id: str | None = None
    active_voice_profile_id: int | None = None
    gpt_sovits_url: str | None = None
    audio_output_dir: str | None = None
    audio_retention_minutes: int | None = Field(default=None, ge=1, le=10080)
    voice_keep_days: int | None = Field(default=None, ge=0, le=3650)
    audio_cleanup_interval_sec: int | None = Field(default=None, ge=10)
    speed_factor: float | None = Field(default=None, ge=0.1, le=3.0)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    top_k: int | None = Field(default=None, ge=1, le=100)
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    seed: int | None = None
    batch_size: int | None = Field(default=None, ge=1, le=16)
    text_split_method: str | None = None
    fragment_interval: float | None = Field(default=None, ge=0.0, le=5.0)
    allow_private_llm_endpoints: bool | None = None
    console_url: str | None = None
    max_history_messages: int | None = Field(default=None, ge=1, le=100)
    inference_precision: str | None = None
    stt_engine: str | None = None
    console_token: str | None = None


class SettingsInDB(SettingsBase):
    id: int = 1
    console_token: str = ""
    created_at: str | None = None
    updated_at: str | None = None
    model_config = ConfigDict(from_attributes=True)


class SettingsResponse(SettingsBase):
    console_token: str = ""
    stt_engine: str | None = "browser"
    updated_at: str | None = None
    model_config = ConfigDict(from_attributes=True)


# ==================== Provider Models ====================

class ProviderBase(BaseModel):
    id: str
    name: str
    api_base_url: str
    chat_model: str
    stt_model: str = ""
    is_active: bool = False
    custom_headers: dict[str, Any] = Field(default_factory=dict)
    reasoning_effort: Literal["none", "low", "medium", "high"] | None = None


class ProviderCreate(ProviderBase):
    api_key: str = ""


class ProviderUpdate(BaseModel):
    name: str | None = None
    api_base_url: str | None = None
    api_key: str | None = None
    chat_model: str | None = None
    stt_model: str | None = None
    is_active: bool | None = None
    custom_headers: dict[str, Any] | None = None
    reasoning_effort: Literal["none", "low", "medium", "high"] | None = None


class ProviderInDB(ProviderBase):
    api_key: str = ""
    api_key_unreadable: bool = False
    created_at: str | None = None
    updated_at: str | None = None
    model_config = ConfigDict(from_attributes=True)


class ProviderResponse(ProviderBase):
    api_key: str = ""  # Masked
    api_key_unreadable: bool = False
    updated_at: str | None = None
    model_config = ConfigDict(from_attributes=True)


# ==================== Voice Profile Models ====================

class VoiceProfileBase(BaseModel):
    name: str
    description: str = ""
    gpt_weights_path: str
    sovits_weights_path: str
    ref_audio_path: str = ""
    prompt_text: str = ""
    prompt_lang: str = "ja"
    text_lang: str = "ja"
    system_prompt: str = ""
    is_default: bool = False

    @model_validator(mode="before")
    @classmethod
    def remap_legacy_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            d = dict(data)
            if "refer_audio_path" in d and ("ref_audio_path" not in d or not d["ref_audio_path"]):
                d["ref_audio_path"] = d["refer_audio_path"]
            if "refer_text" in d and ("prompt_text" not in d or not d["prompt_text"]):
                d["prompt_text"] = d["refer_text"]
            if "refer_language" in d and ("prompt_lang" not in d or not d["prompt_lang"]):
                d["prompt_lang"] = d["refer_language"]
            if "prompt_language" in d and ("prompt_lang" not in d or not d["prompt_lang"]):
                d["prompt_lang"] = d["prompt_language"]
            if "text_language" in d and ("text_lang" not in d or not d["text_lang"]):
                d["text_lang"] = d["text_language"]
            return d
        return data


class VoiceProfileCreate(VoiceProfileBase):
    pass


class VoiceProfileUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    gpt_weights_path: str | None = None
    sovits_weights_path: str | None = None
    ref_audio_path: str | None = None
    prompt_text: str | None = None
    prompt_lang: str | None = None
    text_lang: str | None = None
    system_prompt: str | None = None
    player_role: str | None = Field(default=None, max_length=1000)
    voice_lang: Literal["ja", "zh"] | None = None
    is_default: bool | None = None

    @model_validator(mode="before")
    @classmethod
    def remap_legacy_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            d = dict(data)
            if "refer_audio_path" in d and "ref_audio_path" not in d:
                d["ref_audio_path"] = d["refer_audio_path"]
            if "refer_text" in d and "prompt_text" not in d:
                d["prompt_text"] = d["refer_text"]
            if "refer_language" in d and "prompt_lang" not in d:
                d["prompt_lang"] = d["refer_language"]
            if "prompt_language" in d and "prompt_lang" not in d:
                d["prompt_lang"] = d["prompt_language"]
            if "text_language" in d and "text_lang" not in d:
                d["text_lang"] = d["text_language"]
            return d
        return data


class VoiceProfileInDB(VoiceProfileBase):
    id: int
    package_id: str | None = None
    player_role: str = ""
    voice_lang: str = "ja"
    created_at: str | None = None
    updated_at: str | None = None
    model_config = ConfigDict(from_attributes=True)


class VoiceProfileResponse(VoiceProfileInDB):
    @property
    def refer_audio_path(self) -> str:
        return self.ref_audio_path

    @property
    def refer_text(self) -> str:
        return self.prompt_text

    @property
    def refer_language(self) -> str:
        return self.prompt_lang
