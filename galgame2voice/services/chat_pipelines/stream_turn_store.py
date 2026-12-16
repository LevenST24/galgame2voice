"""Write one streamed turn's outcome to the database: its reply, or the withdrawal of its prompt."""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import Any

from galgame2voice.database import crud
from galgame2voice.database.commit_hooks import after_commit
from galgame2voice.database.session import get_db, immediate_transaction

from .stream_persist_policy import build_assistant_message_create
from .turn_persistence import TurnUnavailableError, require_user_turn

logger = logging.getLogger("galgame2voice.services.chat_pipelines.stream_turn_store")


class TurnReplyStore:
    """Saves a turn's assistant reply and remembers, once its commit lands, that it was saved."""

    def __init__(
        self,
        *,
        db_path: Any,
        session_id: str,
        user_message_id: int | None,
        on_turn_kept: Callable[[], None] | None = None,
    ) -> None:
        self.db_path = db_path
        self.session_id = session_id
        self.user_message_id = user_message_id
        # Runs once the reply is saved, so a withdrawn prompt teaches nothing.
        self.on_turn_kept = on_turn_kept
        self.saved: bool = False
        self.message_id: int | None = None

    async def _add_reply(
        self,
        *,
        content_chinese: str | None,
        content_japanese: str | None,
        lines: list[dict[str, Any]] | None,
        audio_url: str,
        latency_ms: int,
        on_committed: Callable[[], None] | None = None,
    ) -> None:
        async with get_db(self.db_path) as conn:
            async with immediate_transaction(conn):
                await require_user_turn(conn, self.session_id, self.user_message_id)
                stored_message = await crud.add_message(conn, build_assistant_message_create(
                    session_id=self.session_id, content_chinese=content_chinese,
                    content_japanese=content_japanese, lines=lines, audio_url=audio_url,
                    latency_ms=latency_ms, reply_to_message_id=self.user_message_id,
                ))
                after_commit(conn, lambda: self._mark_saved(stored_message.id))
                if on_committed is not None:
                    after_commit(conn, on_committed)

    async def save_full(
        self,
        *,
        content_chinese: str,
        content_japanese: str,
        lines: list[dict[str, Any]] | None,
        audio_url: str,
        latency_ms: int,
    ) -> None:
        """Save a completed reply. A database error or a removed turn propagates to the stream."""
        await self._add_reply(
            content_chinese=content_chinese, content_japanese=content_japanese,
            lines=lines, audio_url=audio_url, latency_ms=latency_ms,
        )

    async def save_partial(
        self,
        *,
        content_chinese: str | None,
        content_japanese: str | None,
        lines: list[dict[str, Any]] | None,
        latency_ms: int,
        on_committed: Callable[[], None] | None = None,
    ) -> None:
        """Save an interrupted reply without audio; failures are logged, never raised."""
        try:
            await self._add_reply(
                content_chinese=content_chinese, content_japanese=content_japanese,
                lines=lines, audio_url="", latency_ms=latency_ms, on_committed=on_committed,
            )
        except TurnUnavailableError:
            logger.info("Discarded partial reply for deleted or cleared session %s", self.session_id)
        except Exception as persist_err:
            logger.warning("Failed to persist partial assistant message: %s", persist_err)

    async def withdraw_user_message(self) -> None:
        """Delete the turn's user message when no reply worth keeping came back."""
        if not self.user_message_id:
            return
        try:
            async with get_db(self.db_path) as conn:
                async with immediate_transaction(conn):
                    await crud.delete_message(conn, self.user_message_id)
        except Exception as prune_err:
            logger.warning("Failed to prune orphaned user message %s: %s", self.user_message_id, prune_err)

    def _mark_saved(self, message_id: int) -> None:
        first = not self.saved
        self.saved = True
        self.message_id = message_id
        if first and self.on_turn_kept is not None:
            try:
                self.on_turn_kept()
            except Exception as exc:
                logger.warning("Post-turn hook failed: %s", exc)


__all__ = ["TurnReplyStore"]
