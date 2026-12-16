"""
E2E integration tests for AffectionService daily cap, daily reset, and stage transitions.
"""

from __future__ import annotations

import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import CharacterAffectionUpdate
from galgame2voice.database.session import get_db
from galgame2voice.services.affection_service import AffectionService


@pytest.fixture
def affection_service(isolate_test_database):
    return AffectionService(db_path=isolate_test_database)


class TestAffectionDailyCapAndStageE2E:
    async def test_daily_cap_blocks_excess_and_resets_next_day(self, affection_service: AffectionService):
        """Turns on the same day stop earning points once daily_limit is reached, then reset next day."""
        user_id = "e2e_cap_user"
        char_id = 1
        daily_limit = 5

        # Turn 1: compliment (+1 base +2 compliment = 3 pts)
        r1 = await affection_service.handle_turn_affection(
            user_id=user_id,
            character_id=char_id,
            user_text="你今天真可爱",
            assistant_text="谢谢",
            daily_limit=daily_limit,
            today_date_str="2026-05-01",
        )
        assert r1["points_earned"] == 3
        assert r1["daily_points_earned"] == 3
        assert r1["score"] == 3

        # Turn 2: compliment would be 3 pts, but only 2 pts remain in daily_limit=5
        r2 = await affection_service.handle_turn_affection(
            user_id=user_id,
            character_id=char_id,
            user_text="你好漂亮呀",
            assistant_text="……嗯",
            daily_limit=daily_limit,
            today_date_str="2026-05-01",
        )
        assert r2["points_earned"] == 2
        assert r2["daily_points_earned"] == 5
        assert r2["score"] == 5

        # Turn 3: same day, cap reached -> 0 points earned
        r3 = await affection_service.handle_turn_affection(
            user_id=user_id,
            character_id=char_id,
            user_text="你真可爱",
            assistant_text="……",
            daily_limit=daily_limit,
            today_date_str="2026-05-01",
        )
        assert r3["points_earned"] == 0
        assert r3["daily_points_earned"] == 5
        assert r3["score"] == 5

        # Turn 4: next day -> daily cap resets and points are earned again
        r4 = await affection_service.handle_turn_affection(
            user_id=user_id,
            character_id=char_id,
            user_text="你真可爱",
            assistant_text="早安",
            daily_limit=daily_limit,
            today_date_str="2026-05-02",
        )
        assert r4["points_earned"] == 3
        assert r4["daily_points_earned"] == 3
        assert r4["score"] == 8

    async def test_stage_transition_level_up_e2e(self, affection_service: AffectionService):
        """Crossing the level threshold via handle_turn_affection triggers level_up and updates level_name."""
        user_id = "e2e_stage_user"
        char_id = 1

        async with get_db(affection_service.db_path) as conn:
            await crud.update_character_affection(
                conn,
                user_id=user_id,
                character_id=char_id,
                updates=CharacterAffectionUpdate(affection_score=18, affection_level=1),
            )

        # Turn crosses 20 (level 1 -> level 2)
        res = await affection_service.handle_turn_affection(
            user_id=user_id,
            character_id=char_id,
            user_text="你真可爱",
            assistant_text="……笨蛋",
            daily_limit=20,
            today_date_str="2026-05-01",
        )
        assert res["score"] == 21
        assert res["level"] == 2
        assert res["level_up"] is True
        assert res["level_name"] != "初识/生疏"
