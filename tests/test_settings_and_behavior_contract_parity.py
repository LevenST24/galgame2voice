"""Contract parity tests for Settings models and CharacterBehavior schemas."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from galgame2voice.database.models import (
    SettingsBase,
    SettingsInDB,
    SettingsResponse,
    SettingsUpdate,
)
from galgame2voice.schemas.character_behavior import (
    MAX_BEHAVIOR_BYTES,
    MAX_STORY_EVENT_CHOICE_CHARS,
    MAX_STORY_EVENT_CHOICES,
    CharacterBehaviorConfig,
)


def test_settings_base_and_update_field_parity() -> None:
    base_fields = set(SettingsBase.model_fields.keys())
    update_fields = set(SettingsUpdate.model_fields.keys())
    assert base_fields.issubset(update_fields)
    assert "console_token" in update_fields

    response_fields = set(SettingsResponse.model_fields.keys())
    assert base_fields.issubset(response_fields)
    assert {"console_token", "updated_at"}.issubset(response_fields)

    db_fields = set(SettingsInDB.model_fields.keys())
    assert base_fields.issubset(db_fields)
    assert {"id", "console_token", "created_at", "updated_at"}.issubset(db_fields)


def test_settings_defaults_and_round_trip_serialization() -> None:
    base = SettingsBase()
    assert base.active_provider_id == "deepseek"
    assert base.speed_factor == 1.0
    assert base.temperature == 1.0
    assert base.top_k == 15
    assert base.top_p == 1.0
    assert base.batch_size == 1
    assert base.max_history_messages == 10
    assert base.inference_precision == "auto"
    assert base.allow_private_llm_endpoints is False

    raw_json = base.model_dump_json()
    restored = SettingsResponse.model_validate_json(raw_json)
    assert restored.model_dump(include=set(SettingsBase.model_fields.keys())) == base.model_dump()


@pytest.mark.parametrize(
    ("field_name", "invalid_value"),
    [
        ("audio_retention_minutes", 0),
        ("audio_cleanup_interval_sec", 9),
        ("speed_factor", 0.05),
        ("speed_factor", 3.5),
        ("temperature", -0.1),
        ("temperature", 2.1),
        ("top_k", 0),
        ("top_k", 101),
        ("top_p", -0.1),
        ("top_p", 1.1),
        ("batch_size", 0),
        ("batch_size", 17),
        ("fragment_interval", -0.1),
        ("fragment_interval", 5.1),
        ("max_history_messages", 0),
        ("max_history_messages", 101),
    ],
)
def test_settings_bounds_enforced_consistently(field_name: str, invalid_value: float | int) -> None:
    with pytest.raises(ValidationError):
        SettingsBase(**{field_name: invalid_value})
    with pytest.raises(ValidationError):
        SettingsUpdate(**{field_name: invalid_value})


def test_character_behavior_schema_bounds_and_round_trip() -> None:
    assert MAX_BEHAVIOR_BYTES == 512 * 1024
    assert MAX_STORY_EVENT_CHOICES == 4
    assert MAX_STORY_EVENT_CHOICE_CHARS == 80

    payload = {
        "version": "1.0",
        "positive_keywords": [
            {
                "keyword": "早安",
                "points": 2,
            }
        ],
        "easter_eggs": [
            {
                "id": "egg_secret",
                "keywords": ["秘密", " secret "],
                "emotion": "HAPPY",
            }
        ],
        "story_events": [
            {
                "id": "event_choice",
                "title": "分支选择",
                "prompt_hint": "引导玩家做出选择",
                "keywords": ["选择"],
                "choices": ["继续追问", "转移话题", "继续追问"],
            }
        ],
    }
    parsed = CharacterBehaviorConfig.model_validate(payload)
    assert parsed.positive_keywords[0].keywords == ["早安"]
    assert parsed.easter_eggs[0].triggers == ["秘密", "secret"]
    assert parsed.easter_eggs[0].emotion == "happy"
    assert parsed.story_events[0].choices == ["继续追问", "转移话题"]

    round_tripped = CharacterBehaviorConfig.model_validate_json(parsed.model_dump_json())
    assert round_tripped.model_dump() == parsed.model_dump()


def test_character_behavior_rejects_bool_as_int_and_oversized_choice() -> None:
    with pytest.raises(ValidationError):
        CharacterBehaviorConfig.model_validate(
            {
                "base_turn_points": True,
            }
        )

    with pytest.raises(ValidationError):
        CharacterBehaviorConfig.model_validate(
            {
                "easter_eggs": [
                    {
                        "keywords": ["彩蛋"],
                        "reply_hint": "触发",
                        "choices": ["x" * (MAX_STORY_EVENT_CHOICE_CHARS + 1)],
                    }
                ]
            }
        )
