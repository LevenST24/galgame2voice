"""Unit tests for galgame2voice.schemas.character_behavior."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from galgame2voice.schemas.character_behavior import (
    MAX_STORY_EVENT_CHOICE_CHARS,
    MAX_STORY_EVENT_CHOICES,
    CharacterBehaviorConfig,
    EasterEggSpec,
    MilestoneSpec,
    NegativeKeywordRule,
    PositiveKeywordRule,
    RelationshipStageSpec,
    StoryEventRule,
)


def test_keyword_rules_alias_dedup_and_bounds() -> None:
    pos = PositiveKeywordRule.model_validate({"keyword": "  Coffee  "})
    assert pos.keywords == ["Coffee"]
    assert pos.effective_id(2) == "pos_2"

    pos_dedup = PositiveKeywordRule.model_validate({
        "id": "custom_pos",
        "keywords": ["Tea", "tea", " Matcha "],
        "delta": 20,
        "reason": "  likes_tea ",
    })
    assert pos_dedup.keywords == ["Tea", "Matcha"]
    assert pos_dedup.reason == "likes_tea"
    assert pos_dedup.effective_id(0) == "custom_pos"

    neg = NegativeKeywordRule.model_validate({"keyword": "bugs", "delta": -20})
    assert neg.keywords == ["bugs"]
    assert neg.effective_id(1) == "neg_1"

    with pytest.raises(ValidationError):
        PositiveKeywordRule.model_validate({"keywords": ["x"], "delta": True})
    with pytest.raises(ValidationError):
        PositiveKeywordRule.model_validate({"keywords": ["x"], "delta": 0})
    with pytest.raises(ValidationError):
        PositiveKeywordRule.model_validate({"keywords": [" " * 3]})
    with pytest.raises(ValidationError):
        PositiveKeywordRule.model_validate({"keywords": ["a" * 65]})
    with pytest.raises(ValidationError):
        PositiveKeywordRule.model_validate({"keywords": ["ok"], "reason": "   "})
    with pytest.raises(ValidationError):
        NegativeKeywordRule.model_validate({"keywords": ["ok"], "delta": 0})


def test_easter_egg_spec_eligibility_matching_and_payload() -> None:
    egg = EasterEggSpec.model_validate({
        "id": " stargaze ",
        "title": "Stargazing",
        "keyword": "stars",
        "bonus_delta": 5,
        "emotion": "  HAPPY ",
        "min_level": 2,
        "min_score": 30,
        "reaction_hint": "Looks up",
    })
    assert egg.id == "stargaze"
    assert egg.emotion == "happy"
    assert egg.is_eligible(1, 50) is False
    assert egg.is_eligible(2, 29) is False
    assert egg.is_eligible(2, 30) is True
    assert egg.is_eligible(2, None) is True
    assert egg.matches_text("look at the stars tonight") is True
    assert egg.matches_text("cloudy night") is False

    payload = egg.to_payload()
    assert payload["bonus_delta"] == 5
    assert payload["reaction_hint"] == "Looks up"
    assert "unlock_note" not in payload

    with pytest.raises(ValidationError):
        EasterEggSpec.model_validate({"id": " ", "triggers": ["a"]})
    with pytest.raises(ValidationError):
        EasterEggSpec.model_validate({"id": "e1", "triggers": ["a"], "emotion": "not_an_emotion"})


def test_relationship_stage_and_milestone_specs() -> None:
    stage = RelationshipStageSpec.model_validate({
        "min_score": 0,
        "title": " Stranger ",
        "level_name": "   ",
        "prompt_guidance": " Polite ",
    })
    assert stage.title == "Stranger"
    assert stage.level_name is None
    assert stage.display_name == "Stranger"

    stage_named = RelationshipStageSpec.model_validate({
        "min_score": 50,
        "title": "Friend",
        "level_name": "Close Friend",
        "prompt_guidance": "Warm",
    })
    assert stage_named.display_name == "Close Friend"

    ms = MilestoneSpec.model_validate({"id": "m1", "level": 2, "min_score": 40})
    assert ms.is_reached(1, 90) is False
    assert ms.is_reached(2, 39) is False
    assert ms.is_reached(2, 40) is True

    with pytest.raises(ValidationError):
        RelationshipStageSpec.model_validate({"min_score": False, "title": "A", "prompt_guidance": "B"})


def test_story_event_rule_choices_and_level_bounds() -> None:
    rule = StoryEventRule.model_validate({
        "id": "ev1",
        "title": "Roof",
        "keyword": "roof",
        "min_level": 2,
        "max_level": 4,
        "scene": "   ",
        "prompt_hint": "Meet on roof",
        "choices": [" A ", "", "A", "B", "C", "D", "E"],
    })
    assert rule.scene is None
    assert rule.keywords == ["roof"]
    assert rule.choices == ["A", "B", "C", "D"]
    assert len(rule.choices) == MAX_STORY_EVENT_CHOICES

    with pytest.raises(ValidationError):
        StoryEventRule.model_validate({
            "id": "ev2",
            "title": "Bad",
            "min_level": 4,
            "max_level": 2,
            "prompt_hint": "Hint",
        })
    with pytest.raises(ValidationError):
        StoryEventRule.model_validate({
            "id": "ev3",
            "title": "TooLong",
            "prompt_hint": "Hint",
            "choices": ["x" * (MAX_STORY_EVENT_CHOICE_CHARS + 1)],
        })


def test_character_behavior_config_invariants_and_helpers() -> None:
    cfg = CharacterBehaviorConfig.model_validate({
        "version": 1,
        "relationship_stages": [
            {"min_score": 60, "title": "Close", "prompt_guidance": "Warm"},
            {"min_score": 0, "title": "New", "prompt_guidance": "Polite"},
        ],
        "milestones": [
            {"id": "m1", "level": 1, "min_score": 10},
            {"id": "m2", "level": 3, "min_score": 60},
        ],
    })
    assert [s.min_score for s in cfg.relationship_stages] == [0, 60]
    assert cfg.resolve_stage(-5).title == "New"
    assert cfg.resolve_stage(59).title == "New"
    assert cfg.resolve_stage(60).title == "Close"
    assert cfg.resolve_stage(200).title == "Close"

    unlocked = cfg.unlocked_milestones(level=1, score=0, unlocked_ids=["m2"])
    assert [m.id for m in unlocked] == ["m2"]

    with pytest.raises(ValidationError):
        CharacterBehaviorConfig.model_validate({"version": True})
    with pytest.raises(ValidationError):
        CharacterBehaviorConfig.model_validate({"version": "   "})
    with pytest.raises(ValidationError):
        CharacterBehaviorConfig.model_validate({
            "relationship_stages": [{"min_score": 10, "title": "Mid", "prompt_guidance": "Hi"}]
        })
    with pytest.raises(ValidationError):
        CharacterBehaviorConfig.model_validate({
            "easter_eggs": [
                {"id": "dup", "triggers": ["a"]},
                {"id": "dup", "triggers": ["b"]},
            ]
        })
    with pytest.raises(ValidationError):
        CharacterBehaviorConfig.model_validate({
            "milestones": [{"id": "dup"}, {"id": "dup"}]
        })
    with pytest.raises(ValidationError):
        CharacterBehaviorConfig.model_validate({
            "story_events": [
                {"id": "dup", "title": "A", "prompt_hint": "H"},
                {"id": "dup", "title": "B", "prompt_hint": "H"},
            ]
        })
