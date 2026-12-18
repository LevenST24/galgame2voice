"""Unit tests for galgame2voice.services.session_manager."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from pathlib import Path

import aiosqlite

from galgame2voice.adapters.base import ChatMessage
from galgame2voice.services.session_manager import (
    SessionManager,
    SessionTurn,
    _is_duplicate_user_prompt,
    render_system_template,
)


def _init_messages_db(
    db_path: Path,
    *,
    with_lines_json: bool = True,
    with_sessions_table: bool = True,
) -> None:
    """Create minimal SQLite schema for SessionManager tests."""
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        if with_sessions_table:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    channel TEXT NOT NULL,
                    user_id TEXT NOT NULL
                )
                """
            )
        lines_col = ", lines_json TEXT" if with_lines_json else ""
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content_chinese TEXT NOT NULL DEFAULT '',
                content_japanese TEXT NOT NULL DEFAULT '',
                audio_url TEXT NOT NULL DEFAULT '',
                latency_ms INTEGER NOT NULL DEFAULT 0
                {lines_col}
            )
            """
        )
        conn.commit()


class TestHelpers:
    def test_render_system_template_preserves_other_braces(self) -> None:
        tpl = "你是{character_name}。请用{json}格式回复，例如{{a: 1}}，记住你是{character_name}。"
        rendered = render_system_template(tpl, "Sakura")
        assert rendered == "你是Sakura。请用{json}格式回复，例如{{a: 1}}，记住你是Sakura。"

    def test_is_duplicate_user_prompt(self) -> None:
        assert _is_duplicate_user_prompt(None, "hello") is False
        assert _is_duplicate_user_prompt({"role": "assistant", "content": "hello"}, "hello") is False
        assert _is_duplicate_user_prompt({"role": "user", "content": "hello"}, "hello") is True
        json_content = json.dumps({"chinese": "你好", "japanese": ""}, ensure_ascii=False)
        assert _is_duplicate_user_prompt({"role": "user", "content": json_content}, "你好") is True
        assert _is_duplicate_user_prompt({"role": "user", "content": "other"}, "hello") is False


class TestSessionManagerUnit:
    def test_init_and_estimate_tokens(self, tmp_path: Path) -> None:
        db_path = tmp_path / "s.db"
        mgr = SessionManager(db_path=db_path, default_system_template="Hi {character_name}")
        assert mgr.db_path == str(db_path)
        assert mgr.system_template == "Hi {character_name}"
        assert mgr.estimate_tokens("hello world") >= 1
        assert mgr.estimate_tokens("") == 0

    async def test_add_turn_and_get_history_with_lines(self, tmp_path: Path) -> None:
        db_path = tmp_path / "chat.db"
        _init_messages_db(db_path, with_lines_json=True, with_sessions_table=True)
        mgr = SessionManager(db_path=db_path)

        u_turn = await mgr.add_turn("s1", "user", "早上好")
        assert u_turn.lines is None

        a_turn = await mgr.add_turn("s1", "assistant", "早安", "おはよう", emotion="happy")
        assert a_turn.lines is not None
        assert len(a_turn.lines) >= 1

        history = await mgr.get_history("s1", max_messages=10, max_tokens=8000)
        assert [t.role for t in history] == ["user", "assistant"]
        assert history[0].content_chinese == "早上好"
        assert history[1].content_japanese == "おはよう"
        assert history[1].lines is not None

    async def test_add_turn_without_lines_column_or_sessions_table(self, tmp_path: Path) -> None:
        db_path = tmp_path / "legacy.db"
        _init_messages_db(db_path, with_lines_json=False, with_sessions_table=False)
        mgr = SessionManager(db_path=db_path)

        await mgr.add_turn("s1", "user", "hi")
        await mgr.add_turn("s1", "assistant", "hello", lines=[{"chinese": "hello"}])

        history = await mgr.get_history("s1")
        assert len(history) == 2
        assert history[1].lines is None

    async def test_get_history_missing_table_returns_empty(self, tmp_path: Path) -> None:
        db_path = tmp_path / "empty.db"
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            conn.commit()
        mgr = SessionManager(db_path=db_path)
        assert await mgr.get_history("s1") == []

    async def test_get_history_with_external_conn(self, tmp_path: Path) -> None:
        db_path = tmp_path / "ext.db"
        _init_messages_db(db_path)
        mgr = SessionManager(db_path=db_path)
        await mgr.add_turn("s1", "user", "one")

        async with aiosqlite.connect(db_path) as conn:
            history = await mgr.get_history("s1", conn=conn)
        assert len(history) == 1
        assert history[0].content_chinese == "one"

    async def test_get_history_token_trimming_drops_orphan_assistant_reply(self, tmp_path: Path) -> None:
        db_path = tmp_path / "trim.db"
        _init_messages_db(db_path)
        mgr = SessionManager(db_path=db_path)

        await mgr.add_turn("s1", "user", "第一个很长的问题" * 10)
        await mgr.add_turn("s1", "assistant", "第一个回答")
        await mgr.add_turn("s1", "user", "短")
        await mgr.add_turn("s1", "assistant", "答")

        # Budget too small for all 4 turns; oldest user is popped, leaving assistant orphan
        # which should also be dropped so history starts on "短".
        history = await mgr.get_history("s1", max_messages=10, max_tokens=15)
        assert len(history) >= 1
        assert history[0].role == "user"
        assert history[0].content_chinese == "短"

    async def test_get_history_operational_error_retries_once(self, tmp_path: Path) -> None:
        db_path = tmp_path / "retry.db"
        _init_messages_db(db_path)
        mgr = SessionManager(db_path=db_path)
        await mgr.add_turn("s1", "user", "hello")
        # Prime cache
        assert len(await mgr.get_history("s1")) == 1

        # Simulate stale cache where _messages_has_lines=True but column doesn't exist
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            conn.execute("DROP TABLE messages")
            conn.commit()
        _init_messages_db(db_path, with_lines_json=False)
        mgr._messages_has_lines = False
        await mgr.add_turn("s1", "user", "after_reinit")
        mgr._messages_has_lines = True  # force OperationalError on first query

        history = await mgr.get_history("s1")
        assert len(history) == 1
        assert history[0].content_chinese == "after_reinit"

    async def test_clear_session(self, tmp_path: Path) -> None:
        db_path = tmp_path / "clear.db"
        mgr = SessionManager(db_path=db_path)
        # Table does not exist yet
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            conn.commit()
        assert await mgr.clear_session("s1") is False

        _init_messages_db(db_path)
        await mgr.add_turn("s1", "user", "a")
        await mgr.add_turn("s2", "user", "b")

        assert await mgr.clear_session("missing") is False
        assert await mgr.clear_session("s1") is True
        assert await mgr.get_history("s1") == []
        assert len(await mgr.get_history("s2")) == 1

    def test_format_llm_messages_filters_system_and_dedups_prompt(self) -> None:
        mgr = SessionManager(default_system_template="Role: {character_name}")
        history = [
            SessionTurn(role="system", content_chinese="injected"),
            SessionTurn(role="user", content_chinese="你好"),
            SessionTurn(role="assistant", content_chinese="你好呀", content_japanese="こんにちは"),
            SessionTurn(role="user", content_chinese="再见"),
        ]
        msgs = mgr.format_llm_messages(
            character_name="Miku",
            history=history,
            new_user_prompt="再见",
            memory_prompt_block="  Likes music  ",
        )
        assert msgs[0] == {"role": "system", "content": "Role: Miku\n\nLikes music"}
        # "system" turn in history must be skipped; duplicate "再见" must not be appended twice
        assert [m["role"] for m in msgs] == ["system", "user", "assistant", "user"]
        assert msgs[-1]["content"] == "再见"

    async def test_build_chat_messages_slices_unsaved_prompt(self, tmp_path: Path) -> None:
        db_path = tmp_path / "build.db"
        _init_messages_db(db_path)
        mgr = SessionManager(db_path=db_path)
        await mgr.add_turn("s1", "user", "u1")
        await mgr.add_turn("s1", "assistant", "a1")
        await mgr.add_turn("s1", "user", "u2")

        # new prompt not saved -> history has 3 items, max_messages=2 slices to last 2
        res = await mgr.build_chat_messages("s1", "u3", max_messages=2)
        assert all(isinstance(m, ChatMessage) for m in res)
        assert res[0].role == "system"
        assert "Character" in res[0].content
        assert [m.role for m in res[1:]] == ["assistant", "user", "user"]
        assert res[-1].content == "u3"

    async def test_aclose_resets_cached_schema_state(self) -> None:
        mgr = SessionManager()
        mgr._table_name = "messages"
        mgr._messages_has_lines = True
        await mgr.aclose()
        assert mgr._table_name is None
        assert mgr._messages_has_lines is None
