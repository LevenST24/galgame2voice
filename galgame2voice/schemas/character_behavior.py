"""Declarative Pydantic v2 schema for per-character behavior packs (behavior.json).

Any character pack directory (`characters/<name>/behavior.json`) may optionally
declare custom affection keyword triggers, easter eggs, relationship stages,
and unlockable milestones without hardcoding character lore in backend services.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from pydantic import Field, field_validator, model_validator

from galgame2voice.schemas.character_behavior_rules import (
    MAX_STORY_EVENT_CHOICE_CHARS,
    MAX_STORY_EVENT_CHOICES,
    EasterEggSpec,
    LoreEntry,
    OpeningEntry,
    NegativeKeywordRule,
    PositiveKeywordRule,
    _BehaviorModel,
    _clean_keywords,  # noqa: F401
    _clean_optional_choices,
    _clean_optional_keywords,
    _normalize_keyword_list,
    _normalize_optional_emotion,
    _reject_bool_int,
)

MAX_BEHAVIOR_BYTES = 512 * 1024  # 512 KiB safety bound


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
    lore: list[LoreEntry] = Field(default_factory=list, max_length=200)
    openings: list[OpeningEntry] = Field(default_factory=list, max_length=20)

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
