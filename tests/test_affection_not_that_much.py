"""「我没那么喜欢你」 ("I'm not that into you") is a put-down like 「我不是那么喜欢你」, so the turn
earns only the base point instead of a compliment bonus."""
import pytest

from galgame2voice.services.affection_service import AffectionService


@pytest.fixture
def affection_service(isolate_test_database):
    return AffectionService(db_path=isolate_test_database)


async def test_not_that_much_earns_only_the_base_point(affection_service):
    covered = await affection_service.handle_turn_affection(
        user_id="default_user", character_id=1, user_text="我不是那么喜欢你", character_name="芳乃",
    )
    assert (covered["score"], covered["points_earned"]) == (1, 1)

    result = await affection_service.handle_turn_affection(
        user_id="default_user", character_id=2, user_text="我没那么喜欢你", character_name="芳乃",
    )
    assert (result["score"], result["points_earned"], result["reasons"]) == (
        1, 1, ["base_turn", "base_interaction (+1)"],
    )
