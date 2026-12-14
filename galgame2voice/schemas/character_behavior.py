"""Declarative Pydantic v2 schema for per-character behavior packs (behavior.json).

Any character pack directory (`characters/<name>/behavior.json`) may optionally
declare custom affection keyword triggers, easter eggs, relationship stages,
and unlockable milestones without hardcoding character lore in backend services.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from galgame2voice.services.emotion_classifier import EMOTION_NAME_MAP, VALID_EMOTIONS
from galgame2voice.services.emotion_references import EMOTION_SYNONYMS

MAX_BEHAVIOR_BYTES = 512 * 1024  # 512 KiB safety bound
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


class RelationshipStageSpec(_BehaviorModel):
    """Custom affection stage threshold, display title, and LLM prompt tone guidance."""

    min_score: int = Field(..., ge=0, le=100)
    title: str = Field(..., min_length=1, max_length=40)
    level_name: str | None = Field(default=None, min_length=1, max_length=40)
    prompt_guidance: str = Field(..., min_length=1, max_length=400)

    @field_validator("min_score", mode="before")
    @classmethod
    def _no_bool_ints(cls, value: Any) -> Any:
        return _reject_bool_int(value)

    @field_validator("title", "prompt_guidance")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("must not be blank")
        return cleaned

    @field_validator("level_name")
    @classmethod
    def _strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @property
    def display_name(self) -> str:
        return self.level_name or self.title


class MilestoneSpec(_BehaviorModel):
    """Affection milestone unlocking dialogue entries and optional prompt instructions."""

    id: str = Field(..., min_length=1, max_length=64)
    level: int = Field(default=1, ge=1, le=5)
    min_score: int | None = Field(default=None, ge=0, le=100)
    title: str = Field(default="", max_length=100)
    prompt_unlock: str = Field(default="", max_length=400)
    chinese: str = Field(default="", max_length=500)
    japanese: str = Field(default="", max_length=500)
    emotion: str | None = Field(default=None, max_length=32)

    @field_validator("level", "min_score", mode="before")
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
            raise ValueError("milestone id must not be blank")
        return cleaned

    def is_reached(self, level: int, score: int) -> bool:
        if level < self.level:
            return False
        if self.min_score is not None and score < self.min_score:
            return False
        return True


class StoryEventRule(_BehaviorModel):
    """Declarative story beat triggered by affection level, optional keywords, and optional scene."""

    id: str = Field(..., min_length=1, max_length=64)
    title: str = Field(..., min_length=1, max_length=100)
    min_level: int = Field(default=1, ge=1, le=5)
    max_level: int | None = Field(default=None, ge=1, le=5)
    keywords: list[str] = Field(default_factory=list, max_length=32)
    scene: str | None = Field(default=None, max_length=128)
    prompt_hint: str = Field(..., min_length=1, max_length=300)
    once: bool = Field(default=True)
    choices: list[str] = Field(default_factory=list, max_length=MAX_STORY_EVENT_CHOICES)

    @model_validator(mode="before")
    @classmethod
    def _coerce_singular_keyword(cls, data: Any) -> Any:
        return _normalize_keyword_list(data, field_name="keywords", alias_fields=("keyword",))

    @field_validator("keywords", mode="before")
    @classmethod
    def _validate_keywords(cls, value: Any) -> list[str]:
        return _clean_optional_keywords(value)

    @field_validator("choices", mode="before")
    @classmethod
    def _validate_choices(cls, value: Any) -> list[str]:
        return _clean_optional_choices(value)

    @field_validator("min_level", "max_level", mode="before")
    @classmethod
    def _no_bool_ints(cls, value: Any) -> Any:
        return _reject_bool_int(value)

    @field_validator("id", "title", "prompt_hint")
    @classmethod
    def _strip_required_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("must not be blank")
        return cleaned

    @field_validator("scene")
    @classmethod
    def _strip_optional_scene(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @model_validator(mode="after")
    def _validate_level_bounds(self) -> StoryEventRule:
        if self.max_level is not None and self.min_level > self.max_level:
            raise ValueError("min_level must not exceed max_level")
        return self


class CharacterBehaviorConfig(_BehaviorModel):
    """Validated root schema for `characters/<name>/behavior.json`."""

    version: str | int = Field(default="1.0")
    inherit_default_compliments: bool = Field(default=True)
    base_turn_points: int = Field(default=1, ge=0, le=10)
    max_turn_points: int = Field(default=10, ge=1, le=30)
    min_turn_points: int = Field(default=-10, ge=-30, le=0)
    positive_keywords: list[PositiveKeywordRule] = Field(default_factory=list, max_length=100)
    negative_keywords: list[NegativeKeywordRule] = Field(default_factory=list, max_length=100)
    easter_eggs: list[EasterEggSpec] = Field(default_factory=list, max_length=64)
    relationship_stages: list[RelationshipStageSpec] = Field(default_factory=list, max_length=10)
    milestones: list[MilestoneSpec] = Field(default_factory=list, max_length=32)
    story_events: list[StoryEventRule] = Field(default_factory=list, max_length=32)

    @field_validator("version", mode="before")
    @classmethod
    def _validate_version(cls, value: Any) -> str | int:
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise ValueError("version must be a string or integer")
        if isinstance(value, str) and not value.strip():
            raise ValueError("version must not be blank")
        return value

    @field_validator("base_turn_points", "max_turn_points", "min_turn_points", mode="before")
    @classmethod
    def _no_bool_ints(cls, value: Any) -> Any:
        return _reject_bool_int(value)

    @model_validator(mode="after")
    def _validate_invariants(self) -> CharacterBehaviorConfig:
        if self.min_turn_points > self.max_turn_points:
            raise ValueError("min_turn_points must not exceed max_turn_points")

        egg_ids: set[str] = set()
        for egg in self.easter_eggs:
            if egg.id in egg_ids:
                raise ValueError(f"duplicate easter egg id '{egg.id}'")
            egg_ids.add(egg.id)

        milestone_ids: set[str] = set()
        for ms in self.milestones:
            if ms.id in milestone_ids:
                raise ValueError(f"duplicate milestone id '{ms.id}'")
            milestone_ids.add(ms.id)

        story_event_ids: set[str] = set()
        for event in self.story_events:
            if event.id in story_event_ids:
                raise ValueError(f"duplicate story event id '{event.id}'")
            story_event_ids.add(event.id)

        if self.relationship_stages:
            seen_scores: set[int] = set()
            for stage in self.relationship_stages:
                if stage.min_score in seen_scores:
                    raise ValueError(f"duplicate relationship stage min_score {stage.min_score}")
                seen_scores.add(stage.min_score)
            self.relationship_stages.sort(key=lambda s: s.min_score)
            if self.relationship_stages[0].min_score != 0:
                raise ValueError("relationship_stages must include a base stage with min_score=0")

        return self

    def resolve_stage(self, score: int) -> RelationshipStageSpec | None:
        """Returns the matching custom relationship stage for ``score``, or None if none declared."""
        if not self.relationship_stages:
            return None
        clamped = max(0, min(100, int(score)))
        matched = self.relationship_stages[0]
        for stage in self.relationship_stages:
            if clamped >= stage.min_score:
                matched = stage
            else:
                break
        return matched

    def unlocked_milestones(
        self,
        level: int,
        score: int,
        unlocked_ids: Iterable[str] | None = None,
    ) -> list[MilestoneSpec]:
        """Returns milestones unlocked by persisted IDs or reached by the current level/score."""
        unlocked_set = set(unlocked_ids or ())
        result: list[MilestoneSpec] = []
        for ms in self.milestones:
            if ms.id in unlocked_set or ms.is_reached(level, score):
                result.append(ms)
        return result


__all__ = [
    "MAX_BEHAVIOR_BYTES",
    "MAX_STORY_EVENT_CHOICES",
    "MAX_STORY_EVENT_CHOICE_CHARS",
    "CharacterBehaviorConfig",
    "EasterEggSpec",
    "MilestoneSpec",
    "NegativeKeywordRule",
    "PositiveKeywordRule",
    "RelationshipStageSpec",
    "StoryEventRule",
]
