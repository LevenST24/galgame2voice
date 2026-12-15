"""Settle one streamed turn's affection: right away for a finished reply, or after a stopped reply is kept."""

from __future__ import annotations

import logging
from typing import Any

from galgame2voice.services.affection_service import AffectionService
from galgame2voice.services.emotion_classifier import classify_emotion

logger = logging.getLogger("galgame2voice.services.chat_pipelines.stream_affection")


class TurnAffectionSettler:
    """Applies a turn's affection change, falling back to a neutral payload when the update fails."""

    def __init__(
        self,
        *,
        affection_service: AffectionService,
        user_id: str,
        character_id: int | None,
        user_text: str,
        character_name: str,
        behavior_config: Any | None = None,
    ) -> None:
        self.affection_service = affection_service
        self.user_id = user_id
        self.character_id = character_id
        self.user_text = user_text
        self.character_name = character_name
        self.behavior_config = behavior_config
        # Text of a kept stopped reply whose affection the shielded teardown still has to settle.
        self.held_reply: tuple[str, str] | None = None

    @staticmethod
    def fallback(emotion: str) -> dict[str, Any]:
        """Neutral affection payload for a turn that earns nothing or whose update failed."""
        return AffectionService.get_fallback_payload(emotion)

    async def settle(self, assistant_text: str, emotion: str) -> tuple[dict[str, Any], str]:
        """Update affection for a finished reply; returns the payload and the emotion it settled on."""
        try:
            aff_kwargs: dict[str, Any] = {
                "user_id": self.user_id,
                "character_id": self.character_id,
                "user_text": self.user_text,
                "assistant_text": assistant_text,
                "explicit_emotion": emotion,
                "character_name": self.character_name,
            }
            if self.behavior_config is not None:
                aff_kwargs["behavior"] = self.behavior_config
            result = await self.affection_service.handle_turn_affection(**aff_kwargs)
            emotion = result.get("emotion", emotion)
        except Exception as aff_err:
            logger.warning("Affection update in stream_chat failed: %s", aff_err)
            result = self.fallback(emotion)
        return result, emotion

    def hold_kept_reply(self, chinese: str | None, japanese: str | None) -> None:
        """Remember a just-saved stopped reply so teardown settles its affection once."""
        self.held_reply = (chinese or "", japanese or "")

    async def settle_held_reply(self, emotion_hint: Any) -> None:
        """Settle the held reply, if any, and forget it so a second call does nothing."""
        held = self.held_reply
        if held is None:
            return
        self.held_reply = None
        chinese, japanese = held
        await self.settle(chinese, classify_emotion(chinese, japanese, emotion_hint))


__all__ = ["TurnAffectionSettler"]
