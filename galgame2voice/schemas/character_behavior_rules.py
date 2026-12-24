"""Keyword, easter-egg, and validator models for per-character behavior packs."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from galgame2voice.services.emotion_classifier import EMOTION_NAME_MAP, VALID_EMOTIONS
from galgame2voice.services.emotion_references import EMOTION_SYNONYMS

MAX_STORY_EVENT_CHOICES = 4
MAX_STORY_EVENT_CHOICE_CHARS = 80


def _reject_bool_int(value: Any) -> Any:
    """Rejects booleans where an integer is required (in Python isinstance(True, int) is True)."""
    if isinstance(value, bool):
        raise ValueError("must be an integer, not a boolean")
    return value


def _normalize_keyword_list(data: Any, *, field_name: str, alias_fields: tuple[str, ...]) -> Any:
    """Accepts either `keywords: [...]` or singular `keyword: '...'` while validating types strictly."""
    if not isinstance(data, dict):
        return data
    if field_name in data:
        return data
    for alias in alias_fields:
        if alias in data:
            copied = dict(data)
            raw = copied.pop(alias)
            if isinstance(raw, str):
                copied[field_name] = [raw]
            else:
                copied[field_name] = raw
            return copied
    return data


def _clean_keywords(values: Any) -> list[str]:
    """Validates a non-empty list of non-empty keyword strings, stripping whitespace and deduplicating."""
    if not isinstance(values, list):
        raise ValueError("must be a list of non-empty strings")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in values:
        if not isinstance(item, str):
            raise ValueError("every keyword must be a string")
        text = item.strip()
        if not text:
            raise ValueError("keywords must not contain empty strings")
        if len(text) > 64:
            raise ValueError(f"keyword '{text[:16]}...' exceeds 64 characters")
        lowered = text.lower()
        if lowered not in seen:
            seen.add(lowered)
            cleaned.append(text)
    if not cleaned:
        raise ValueError("must provide at least one non-empty keyword")
    return cleaned


def _clean_optional_keywords(values: Any) -> list[str]:
    """Validates an optional list of non-empty keyword strings (empty list allowed)."""
    if values is None:
        return []
    if not isinstance(values, list):
        raise ValueError("must be a list of non-empty strings")
    if not values:
        return []
    return _clean_keywords(values)


def _clean_optional_choices(values: Any) -> list[str]:
    """Validates an optional list of story branch choices.

    Strips whitespace, drops blank strings, enforces the 80-character limit per entry,
    deduplicates preserving order, and caps at 4 items.
    """
    if values is None:
        return []
    if not isinstance(values, list):
        raise ValueError("choices must be a list of strings")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in values:
        if not isinstance(item, str):
            raise ValueError("every choice must be a string")
        text = item.strip()
        if not text:
            continue
        if len(text) > MAX_STORY_EVENT_CHOICE_CHARS:
            raise ValueError(f"choice '{text[:16]}...' exceeds {MAX_STORY_EVENT_CHOICE_CHARS} characters")
        if text not in seen:
            seen.add(text)
            cleaned.append(text)
    return cleaned[:MAX_STORY_EVENT_CHOICES]


def _normalize_optional_emotion(value: Any) -> str | None:
    """Normalizes and validates an optional emotion identifier against supported emotions."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("emotion must be a string")
    raw = value.strip().lower()
    if not raw:
        return None
    normalized = EMOTION_SYNONYMS.get(raw, EMOTION_NAME_MAP.get(raw, raw))
    if normalized not in VALID_EMOTIONS:
        raise ValueError(f"unsupported emotion '{value}'")
    return normalized


class _BehaviorModel(BaseModel):
    """Base schema model for behavior.json entries (strict types, forward-compatible extras)."""

    model_config = ConfigDict(strict=True, extra="ignore")


class LoreEntry(_BehaviorModel):
    """One piece of the character's world, told to the model only while its keywords are being talked about."""

    keywords: list[str] = Field(..., min_length=1, max_length=32)
    content: str = Field(..., min_length=1, max_length=4000)

    @field_validator("keywords", mode="before")
    @classmethod
    def _validate_keywords(cls, value: Any) -> list[str]:
        return _clean_keywords(value)

    @field_validator("content")
    @classmethod
    def _strip_content(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("must not be blank")
        return cleaned


class OpeningEntry(_BehaviorModel):
    """A situation the author wrote for a new chat to begin with, seen through the character's eyes."""

    title: str = Field(default="", max_length=40)
    text: str = Field(..., min_length=1, max_length=1500)

    @field_validator("title", "text")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()

    @field_validator("text")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value:
            raise ValueError("must not be blank")
        return value


class PositiveKeywordRule(_BehaviorModel):
    """Custom positive affection trigger rule with delta, cooldown, and daily cap bounds."""

    id: str | None = Field(default=None, min_length=1, max_length=64)
    keywords: list[str] = Field(..., min_length=1, max_length=64)
    delta: int = Field(default=3, ge=1, le=20)
    reason: str = Field(default="character_preference", min_length=1, max_length=64)
    check_teasing: bool = Field(default=False)
    cooldown_turns: int = Field(default=0, ge=0, le=100)
    daily_cap: int | None = Field(default=None, ge=1, le=100)

    @model_validator(mode="before")
    @classmethod
    def _coerce_singular_keyword(cls, data: Any) -> Any:
        return _normalize_keyword_list(data, field_name="keywords", alias_fields=("keyword",))

    @field_validator("keywords", mode="before")
    @classmethod
    def _validate_keywords(cls, value: Any) -> list[str]:
        return _clean_keywords(value)

    @field_validator("delta", "cooldown_turns", "daily_cap", mode="before")
    @classmethod
    def _no_bool_ints(cls, value: Any) -> Any:
        return _reject_bool_int(value)

    @field_validator("reason")
    @classmethod
    def _strip_reason(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("reason must not be blank")
        return cleaned

    def effective_id(self, index: int) -> str:
        return self.id or f"pos_{index}"


class NegativeKeywordRule(_BehaviorModel):
    """Custom negative affection trigger rule with bounded penalty, cooldown, and daily cap."""

    id: str | None = Field(default=None, min_length=1, max_length=64)
    keywords: list[str] = Field(..., min_length=1, max_length=64)
    delta: int = Field(default=-2, ge=-20, le=-1)
    reason: str = Field(default="negative_keyword", min_length=1, max_length=64)
    respect_negation: bool = Field(default=True)
    cooldown_turns: int = Field(default=0, ge=0, le=100)
    daily_cap: int | None = Field(default=None, ge=1, le=100)

    @model_validator(mode="before")
    @classmethod
    def _coerce_singular_keyword(cls, data: Any) -> Any:
        return _normalize_keyword_list(data, field_name="keywords", alias_fields=("keyword",))

    @field_validator("keywords", mode="before")
    @classmethod
    def _validate_keywords(cls, value: Any) -> list[str]:
        return _clean_keywords(value)

    @field_validator("delta", "cooldown_turns", "daily_cap", mode="before")
    @classmethod
    def _no_bool_ints(cls, value: Any) -> Any:
        return _reject_bool_int(value)

    @field_validator("reason")
    @classmethod
    def _strip_reason(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("reason must not be blank")
        return cleaned

    def effective_id(self, index: int) -> str:
        return self.id or f"neg_{index}"


class EasterEggSpec(_BehaviorModel):
    """Keyword-triggered easter egg with optional bonus delta, emotion, and reaction hint."""

    id: str = Field(..., min_length=1, max_length=64)
    title: str = Field(default="", max_length=100)
    triggers: list[str] = Field(..., min_length=1, max_length=32)
    bonus_delta: int = Field(default=0, ge=0, le=20)
    one_time_bonus: bool = Field(default=False)
    emotion: str | None = Field(default=None, max_length=32)
    min_level: int = Field(default=1, ge=1, le=5)
    min_score: int | None = Field(default=None, ge=0, le=100)
    reaction_hint: str = Field(default="", max_length=300)
    unlock_note: str = Field(default="", max_length=300)
    chinese: str = Field(default="", max_length=500)
    japanese: str = Field(default="", max_length=500)

    @model_validator(mode="before")
    @classmethod
    def _coerce_trigger_aliases(cls, data: Any) -> Any:
        return _normalize_keyword_list(data, field_name="triggers", alias_fields=("keywords", "keyword"))

    @field_validator("triggers", mode="before")
    @classmethod
    def _validate_triggers(cls, value: Any) -> list[str]:
        return _clean_keywords(value)

    @field_validator("bonus_delta", "min_level", "min_score", mode="before")
    @classmethod
    def _no_bool_ints(cls, value: Any) -> Any:
        return _reject_bool_int(value)

    @field_validator("emotion", mode="before")
    @classmethod
    def _validate_emotion(cls, value: Any) -> str | None:
        return _normalize_optional_emotion(value)

    @field_validator("id")
    @classmethod
    def _strip_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("easter egg id must not be blank")
        return cleaned

    def is_eligible(self, current_level: int, current_score: int | None = None) -> bool:
        if current_level < self.min_level:
            return False
        if self.min_score is not None and current_score is not None and current_score < self.min_score:
            return False
        return True

    def matches_text(self, text_lower: str) -> bool:
        return any(trigger.lower() in text_lower for trigger in self.triggers)

    def to_payload(self) -> dict[str, Any]:
        """Serializes to the runtime payload shape returned by AffectionService."""
        payload: dict[str, Any] = {
            "id": self.id,
            "title": self.title,
            "triggers": list(self.triggers),
            "chinese": self.chinese,
            "japanese": self.japanese,
            "emotion": self.emotion or "",
            "min_level": self.min_level,
        }
        if self.bonus_delta:
            payload["bonus_delta"] = self.bonus_delta
        if self.reaction_hint:
            payload["reaction_hint"] = self.reaction_hint
        if self.unlock_note:
            payload["unlock_note"] = self.unlock_note
        return payload


__all__ = [
    "MAX_STORY_EVENT_CHOICES",
    "MAX_STORY_EVENT_CHOICE_CHARS",
    "EasterEggSpec",
    "NegativeKeywordRule",
    "PositiveKeywordRule",
]
