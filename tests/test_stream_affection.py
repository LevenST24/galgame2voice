"""TurnAffectionSettler: a turn's affection settles once, and a failed update falls back to neutral."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from galgame2voice.services.chat_pipelines.stream_affection import TurnAffectionSettler
from galgame2voice.services.emotion_classifier import classify_emotion


def _settler(handle):
    service = SimpleNamespace(handle_turn_affection=handle)
    return TurnAffectionSettler(
        affection_service=service, user_id="u1", character_id=7, user_text="你好", character_name="Mio",
    )


async def test_settle_passes_the_turn_and_adopts_the_services_emotion():
    handle = AsyncMock(return_value={"score": 3, "emotion": "happy"})
    settler = _settler(handle)

    payload, emotion = await settler.settle("回答", "gentle")

    assert (payload, emotion) == ({"score": 3, "emotion": "happy"}, "happy")
    handle.assert_awaited_once_with(
        user_id="u1", character_id=7, user_text="你好", assistant_text="回答",
        explicit_emotion="gentle", character_name="Mio",
    )


async def test_settle_keeps_its_emotion_when_the_service_names_none():
    settler = _settler(AsyncMock(return_value={"score": 1}))

    assert await settler.settle("回答", "shy") == ({"score": 1}, "shy")


async def test_failed_update_returns_the_neutral_payload():
    settler = _settler(AsyncMock(side_effect=RuntimeError("synthetic affection failure")))

    payload, emotion = await settler.settle("回答", "sad")

    assert emotion == "sad"
    assert payload == TurnAffectionSettler.fallback("sad")
    assert payload["points_earned"] == 0


async def test_held_reply_settles_once_with_its_classified_emotion():
    handle = AsyncMock(return_value={"score": 2})
    settler = _settler(handle)

    await settler.settle_held_reply("gentle")
    handle.assert_not_awaited()

    settler.hold_kept_reply("第一句。", None)
    await settler.settle_held_reply("gentle")
    await settler.settle_held_reply("gentle")

    handle.assert_awaited_once()
    kwargs = handle.await_args.kwargs
    assert kwargs["assistant_text"] == "第一句。"
    assert kwargs["explicit_emotion"] == classify_emotion("第一句。", "", "gentle")
    assert settler.held_reply is None
