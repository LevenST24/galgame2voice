"""
Multi-turn Conversational Memory, Sliding Window Truncation, and Prompt Templating Service.
"""

from pathlib import Path
import json
import aiosqlite
from pydantic import BaseModel, Field

from galgame2voice.adapters.base import ChatMessage
from galgame2voice.database.session import get_database_path, get_db, immediate_transaction
from galgame2voice.database.models import decode_lines
from galgame2voice.services.metrics_collector import MetricsCollector
from galgame2voice.services.chat_pipelines.earlier_chat import EARLIER_ROWS, format_earlier_chat
from galgame2voice.services.chat_pipelines.story_recap import build_recap_block
from galgame2voice.services.chat_pipelines.line_builder import build_lines
from galgame2voice.services.chat_pipelines.reply_contract import format_lines_turn
from galgame2voice.services.pictures import PICTURE_ROWS, picture_path, with_picture_note


class SessionTurn(BaseModel):
    """Data model representing a single conversational turn in a session."""

    role: str = Field(..., description="'user' or 'assistant'")
    content_chinese: str = Field(default="")
    content_japanese: str = Field(default="")
    emotion: str = Field(default="gentle", description="Emotion archetype: gentle, shy, happy, tsundere, cool, sad, angry")
    raw_content: str | None = None
    audio_url: str = Field(default="")
    latency_ms: int = Field(default=0)
    lines: list[dict] | None = None
    picture: str = Field(default="")


def render_system_template(tpl: str, character_name: str) -> str:
    """Fills in {character_name} and leaves every other brace as the player wrote it."""
    return tpl.replace("{character_name}", character_name)


def _is_duplicate_user_prompt(last_msg: dict[str, str] | None, prompt: str) -> bool:
    """Checks whether the prompt matches the immediately preceding user message."""
    if not last_msg or last_msg.get("role") != "user":
        return False
    content = last_msg.get("content")
    return content == prompt or content == json.dumps({"chinese": prompt, "japanese": ""}, ensure_ascii=False)


class SessionManager:
    """
    Manages multi-turn conversation context, sliding window history, and prompt templating.
    """

    DEFAULT_SYSTEM_TEMPLATE = "你是一个Galgame二次元伴侣角色【{character_name}】。"

    def __init__(
        self,
        db_path: str | Path | None = None,
        default_system_template: str | None = None,
    ) -> None:
        self.db_path = str(db_path) if db_path is not None else get_database_path()
        self.system_template = default_system_template or self.DEFAULT_SYSTEM_TEMPLATE
        self._table_name: str | None = None
        self._messages_has_lines: bool | None = None
        self._messages_has_picture = False

    def estimate_tokens(self, text: str) -> int:
        """
        Estimates token count for mixed CJK / English text.
        Delegates to MetricsCollector.estimate_tokens so token budgeting stays
        consistent with the telemetry pipeline (CJK * 1.1 + non-CJK / 3.5).
        """
        return MetricsCollector.estimate_tokens(text)

    async def add_turn(
        self,
        session_id: str,
        role: str,
        chinese: str,
        japanese: str = "",
        raw: str | None = None,
        audio_url: str = "",
        latency_ms: int = 0,
        emotion: str = "gentle",
        lines: list[dict] | None = None,
    ) -> SessionTurn:
        """Persists a new conversation turn to SQLite."""
        if role == "assistant" and lines is None:
            lines = build_lines(chinese, japanese, emotion, with_audio=True)
        async with get_db(self.db_path) as db:
            async with immediate_transaction(db):
                # Check if sessions table exists to satisfy foreign keys
                cur_sess = await db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='sessions';")
                if await cur_sess.fetchone():
                    await db.execute("""
                        INSERT OR IGNORE INTO sessions (id, channel, user_id)
                        VALUES (?, 'web', '')
                    """, (session_id,))

                if self._messages_has_lines is None:
                    cols = await (await db.execute("PRAGMA table_info(messages);")).fetchall()
                    self._messages_has_lines = any(c[1] == "lines_json" for c in cols)
                    self._messages_has_picture = any(c[1] == "picture" for c in cols)

                if self._messages_has_lines:
                    await db.execute("""
                        INSERT INTO messages (session_id, role, content_chinese, content_japanese, audio_url, latency_ms, lines_json)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    """, (session_id, role, chinese, japanese, audio_url, latency_ms,
                          json.dumps(lines, ensure_ascii=False) if lines is not None else None))
                else:
                    await db.execute("""
                        INSERT INTO messages (session_id, role, content_chinese, content_japanese, audio_url, latency_ms)
                        VALUES (?, ?, ?, ?, ?, ?)
                    """, (session_id, role, chinese, japanese, audio_url, latency_ms))

        return SessionTurn(
            role=role,
            content_chinese=chinese,
            content_japanese=japanese,
            emotion=emotion,
            raw_content=raw,
            audio_url=audio_url,
            latency_ms=latency_ms,
            lines=lines,
        )

    async def get_history(
        self,
        session_id: str,
        max_messages: int = 10,
        max_tokens: int = 8000,
        conn: aiosqlite.Connection | None = None,
    ) -> list[SessionTurn]:
        """
        Retrieves chronological history with two-stage sliding window:
        1. Max message count limit (most recent N turns).
        2. Token budget trimming (pops oldest turns until total tokens <= max_tokens).
        """
        if conn is not None:
            return await self._get_history_on_conn(conn, session_id, max_messages, max_tokens)
        async with get_db(self.db_path) as db:
            return await self._get_history_on_conn(db, session_id, max_messages, max_tokens)

    def _history_query(self) -> str:
        lines_col = "lines_json" if self._messages_has_lines else "NULL as lines_json"
        picture_col = "picture" if self._messages_has_picture else "'' as picture"
        return f"""
            SELECT role, content_chinese, content_japanese, '' as raw_content, audio_url, latency_ms, {lines_col}, {picture_col}
            FROM messages
            WHERE session_id = ?
            ORDER BY id DESC
            LIMIT ?
        """

    async def _detect_table_name(self, db: aiosqlite.Connection) -> str | None:
        """Verifies and caches the messages table and whether it includes lines_json."""
        if self._table_name is None:
            cur_msg = await db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='messages';")
            if not await cur_msg.fetchone():
                return None
            self._table_name = "messages"
        if self._messages_has_lines is None:
            cols = await (await db.execute("PRAGMA table_info(messages);")).fetchall()
            self._messages_has_lines = any(c[1] == "lines_json" for c in cols)
            self._messages_has_picture = any(c[1] == "picture" for c in cols)
        return self._table_name

    async def _get_history_on_conn(
        self,
        db: aiosqlite.Connection,
        session_id: str,
        max_messages: int,
        max_tokens: int,
    ) -> list[SessionTurn]:
        db.row_factory = aiosqlite.Row
        try:
            if not await self._detect_table_name(db):
                return []
            async with db.execute(self._history_query(), (session_id, max_messages)) as cursor:
                rows = await cursor.fetchall()
        except aiosqlite.OperationalError:
            # If the database was dynamically re-initialized, invalidate cache and retry once
            self._table_name = None
            self._messages_has_lines = None
            if not await self._detect_table_name(db):
                return []
            async with db.execute(self._history_query(), (session_id, max_messages)) as cursor:
                rows = await cursor.fetchall()

        # Restore chronological order
        turns = [SessionTurn(
            **dict(r),
            lines=decode_lines(r["lines_json"]) if "lines_json" in r.keys() and r["lines_json"] is not None else None,
        ) for r in reversed(list(rows))]

        # Token limit sliding window: pop oldest turns if total tokens exceed max_tokens
        total_tokens = sum(
            self.estimate_tokens(t.content_chinese) + self.estimate_tokens(t.content_japanese)
            for t in turns
        )
        trimmed = False
        while turns and total_tokens > max_tokens:
            removed = turns.pop(0)
            trimmed = True
            total_tokens -= (
                self.estimate_tokens(removed.content_chinese) +
                self.estimate_tokens(removed.content_japanese)
            )
        # A cut can land between a question and its answer; the model would then read a
        # reply with nothing before it. Drop such leading replies, never the newest row.
        if trimmed:
            while len(turns) > 1 and turns[0].role != "user":
                turns.pop(0)

        return turns

    async def clear_session(self, session_id: str) -> bool:
        """Clears all conversation turns for a given session ID."""
        cleared = False
        async with get_db(self.db_path) as db:
            async with immediate_transaction(db):
                cur_msg = await db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='messages';")
                if not await cur_msg.fetchone():
                    return False
                res = await db.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
                cleared = res.rowcount > 0
        return cleared

    def format_llm_messages(
        self,
        character_name: str,
        history: list[SessionTurn],
        new_user_prompt: str | None = None,
        system_template: str | None = None,
        memory_prompt_block: str | None = None,
        reply_format: str = "lines",
    ) -> list[dict[str, str]]:
        """
        Constructs system prompt and formatted OpenAI-compatible message list.
        User messages are formatted as plain text; assistant messages replay per-line JSON.
        Appends new_user_prompt unless it duplicates the immediately preceding message.
        Injects optional long-term memory & affection context block into system prompt.
        """
        tpl = system_template or self.system_template
        system_content = render_system_template(tpl, character_name)

        if memory_prompt_block and memory_prompt_block.strip():
            system_content = f"{system_content}\n\n{memory_prompt_block.strip()}"

        messages = [{"role": "system", "content": system_content}]

        for position, turn in enumerate(history):
            # Only user/assistant turns are dialogue. A "system" row can only
            # come from an imported backup file; replaying it would promote
            # untrusted file text to a system-level instruction.
            if turn.role not in ("user", "assistant"):
                continue
            if turn.role == "assistant":
                content = format_lines_turn(
                    turn.lines,
                    chinese=turn.content_chinese,
                    japanese=turn.content_japanese,
                    emotion=turn.emotion,
                    tts=None,
                )
            else:
                content = turn.content_chinese or turn.raw_content or ""
            message = {"role": turn.role, "content": content}
            if turn.picture:
                if len(history) - position <= PICTURE_ROWS and picture_path(turn.picture) is not None:
                    message["picture"] = turn.picture
                else:
                    message["content"] = with_picture_note(content, turn.picture)
            messages.append(message)

        # Append new_user_prompt only if it is not already the last message in history
        if new_user_prompt:
            last_msg = messages[-1] if len(messages) > 1 else None
            if not _is_duplicate_user_prompt(last_msg, new_user_prompt):
                messages.append({"role": "user", "content": new_user_prompt})

        return messages

    async def build_chat_messages(
        self,
        session_id: str,
        user_prompt: str,
        character_name: str | None = None,
        custom_system_prompt: str | None = None,
        max_messages: int = 10,
        max_tokens: int = 8000,
        memory_prompt_block: str | None = None,
        conn: aiosqlite.Connection | None = None,
        reply_format: str = "lines",
        recall_earlier: bool = False,
    ) -> list[ChatMessage]:
        """High-level helper returning List[ChatMessage] for BaseLLMAdapter.

        ``recall_earlier`` also gives the model a shortened transcript of what came before the window. It goes
        before the notes, which are picked anew for every question, so that a service can reuse it.
        """
        # The new prompt is usually saved before this runs. Read one row more so it
        # does not use up a slot: an even setting then carries whole exchanges
        # instead of opening on a reply whose question was cut off.
        history = await self.get_history(
            session_id, max_messages=max_messages + 1, max_tokens=max_tokens, conn=conn
        )
        prompt_saved = bool(history) and _is_duplicate_user_prompt(
            {"role": history[-1].role, "content": history[-1].content_chinese or history[-1].raw_content or ""},
            user_prompt,
        )
        if not prompt_saved and max_messages >= 0 and len(history) > max_messages:
            history = history[len(history) - max_messages:]
        if recall_earlier and history:  # The rows kept are always the newest ones.
            earlier = await self._earlier_chat(session_id, len(history), character_name or "Character", conn)
            memory_prompt_block = "\n\n".join(filter(None, [earlier, memory_prompt_block]))
        dict_msgs = self.format_llm_messages(
            character_name=character_name or "Character",
            history=history,
            new_user_prompt=user_prompt,
            system_template=custom_system_prompt,
            memory_prompt_block=memory_prompt_block,
        )
        return [ChatMessage(role=m["role"], content=m["content"], picture=m.get("picture", "")) for m in dict_msgs]

    async def _earlier_chat(
        self, session_id: str, skip: int, character_name: str, conn: aiosqlite.Connection | None
    ) -> str:
        """The shortened transcript of the messages older than the newest ``skip`` ones."""
        if conn is None:
            async with get_db(self.db_path) as db:
                return await self._earlier_chat(session_id, skip, character_name, db)
        async with conn.execute(
            "SELECT role, content_chinese FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
            (session_id, EARLIER_ROWS, skip),
        ) as cursor:
            rows = await cursor.fetchall()
        async with conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = ?", (session_id,)) as cursor:
            total = (await cursor.fetchone())[0] - skip
        recap = await build_recap_block(conn, session_id)
        transcript = format_earlier_chat(
            ((row[0], row[1]) for row in rows), character_name, self.estimate_tokens, total=total
        )
        return "\n\n".join(filter(None, [recap, transcript]))

    async def aclose(self) -> None:
        """Gracefully release any cached state or resources held by SessionManager."""
        self._table_name = None
        self._messages_has_lines = None


__all__ = ["SessionTurn", "SessionManager"]
