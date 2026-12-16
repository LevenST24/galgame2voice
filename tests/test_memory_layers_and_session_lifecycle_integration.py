"""Integration tests for memory_layers taxonomy/extraction and SessionManager lifecycle."""

from __future__ import annotations

import json
import pytest

from galgame2voice.database.session import init_db
from galgame2voice.services.memory_layers import (
    EMOTIONAL_CAUSE_REGEX,
    EMOTIONAL_MIND_REGEX,
    EMOTIONAL_WHAT_MAKES_REGEX,
    MEMORY_LAYERS,
    MEMORY_LAYER_ORDER,
    SHARED_EVENT_REGEX,
    classify_memory_layer,
    clean_emotional_value,
    clean_shared_event_value,
)
from galgame2voice.services.session_manager import SessionManager, SessionTurn


class TestMemoryLayersTaxonomy:
    def test_canonical_layers_and_order(self) -> None:
        assert MEMORY_LAYER_ORDER == (
            "profile",
            "relationship",
            "shared_event",
            "promise",
            "emotional",
        )
        assert set(MEMORY_LAYERS.keys()) == set(MEMORY_LAYER_ORDER)
        orders = [MEMORY_LAYERS[k].prompt_order for k in MEMORY_LAYER_ORDER]
        assert orders == [1, 2, 3, 4, 5]

    @pytest.mark.parametrize(
        ("category", "fact_key", "expected"),
        [
            ("nickname", None, "profile"),
            ("IDENTITY", None, "profile"),
            ("preference", None, "profile"),
            ("taboo", None, "profile"),
            ("dislike", None, "profile"),
            ("fact", None, "profile"),
            ("relation", None, "relationship"),
            ("milestone", None, "relationship"),
            ("event", None, "shared_event"),
            ("experience", None, "shared_event"),
            ("appointment", None, "promise"),
            ("todo", None, "promise"),
            ("emotion", None, "emotional"),
            ("trigger", None, "emotional"),
            (None, "promise_weekend_movie", "promise"),
            ("unknown", "shared_event_beach", "shared_event"),
            ("unknown", "emotional_rain", "emotional"),
            ("unknown", "bond_best_friend", "relationship"),
            ("unknown", "random_key", "profile"),
            (None, None, "profile"),
        ],
    )
    def test_classify_memory_layer(
        self, category: str | None, fact_key: str | None, expected: str
    ) -> None:
        assert classify_memory_layer(category, fact_key) == expected


class TestMemoryLayersExtraction:
    def test_shared_event_valid_and_rejected(self) -> None:
        m = SHARED_EVENT_REGEX.search("我们昨天一起去了海边啊")
        assert m is not None
        assert clean_shared_event_value("我们昨天一起去了海边啊", m, m.group(1)) == "一起去了海边"

        m_walk = SHARED_EVENT_REGEX.search("我和你一起散过步")
        assert m_walk is not None
        assert clean_shared_event_value("我和你一起散过步", m_walk, m_walk.group(1)) == "一起散过步"

        # Questions, conditionals, negations, bare verbs, and pointing-only objects are rejected
        for bad in (
            "我们一起去了海边吗？",
            "如果以后我们一起去了海边",
            "我们从来没一起去过海边",
            "我们昨天一起去了",
            "我们一起看了这个",
        ):
            match = SHARED_EVENT_REGEX.search(bad)
            if match is not None:
                assert clean_shared_event_value(bad, match, match.group(1)) is None

    def test_emotional_cause_what_makes_and_mind(self) -> None:
        text_cause = "其实提到离别会让你难过。"
        m_cause = EMOTIONAL_CAUSE_REGEX.search(text_cause)
        assert m_cause is not None
        assert (
            clean_emotional_value(text_cause, m_cause, m_cause.group(1), style="cause")
            == "提到离别会让你难过"
        )

        # Reject apology, negation, conditional, and pointing-only subjects
        for bad_cause in (
            "抱歉让你难过了",
            "不会让你伤心",
            "如果那样会让你难过",
            "这样会让你开心",
        ):
            m = EMOTIONAL_CAUSE_REGEX.search(bad_cause)
            if m is not None:
                assert clean_emotional_value(bad_cause, m, m.group(1), style="cause") is None

        text_wm = "让你很开心的是收到手写信。"
        m_wm = EMOTIONAL_WHAT_MAKES_REGEX.search(text_wm)
        assert m_wm is not None
        assert (
            clean_emotional_value(text_wm, m_wm, m_wm.group(1), style="what_makes")
            == "让你很开心的是收到手写信"
        )

        text_mind = "你很介意的是被爽约。"
        m_mind = EMOTIONAL_MIND_REGEX.search(text_mind)
        assert m_mind is not None
        assert (
            clean_emotional_value(text_mind, m_mind, m_mind.group(1), style="mind")
            == "你很介意的是被爽约"
        )


@pytest.mark.asyncio
class TestSessionManagerLifecycle:
    async def test_add_get_truncate_and_clear_session(self, tmp_path) -> None:
        db_file = tmp_path / "session_test.db"
        await init_db(db_file)
        mgr = SessionManager(db_path=db_file)

        await mgr.add_turn("s1", "user", "你好呀，今天天气不错")
        await mgr.add_turn("s1", "assistant", "嗯呢，确实很舒服！", "うん、気持ちいいね！")
        await mgr.add_turn("s1", "user", "我们待会儿去散步吧")
        await mgr.add_turn("s1", "assistant", "好呀，我随时都可以出发。", "いいよ、いつでも行けるよ。")

        full = await mgr.get_history("s1", max_messages=10, max_tokens=8000)
        assert [t.role for t in full] == ["user", "assistant", "user", "assistant"]
        assert full[1].lines is not None

        # max_messages limits to most recent N turns
        recent = await mgr.get_history("s1", max_messages=2, max_tokens=8000)
        assert len(recent) == 2
        assert recent[0].content_chinese == "我们待会儿去散步吧"

        # Token budget truncation pops oldest turns and drops orphaned leading assistant reply
        budgeted = await mgr.get_history("s1", max_messages=10, max_tokens=25)
        assert len(budgeted) >= 1
        if len(budgeted) > 1:
            assert budgeted[0].role == "user"

        assert await mgr.clear_session("s1") is True
        assert await mgr.clear_session("s1") is False
        assert await mgr.get_history("s1") == []
        await mgr.aclose()

    async def test_format_and_build_chat_messages_dedup_and_safety(self, tmp_path) -> None:
        db_file = tmp_path / "session_fmt.db"
        await init_db(db_file)
        mgr = SessionManager(db_path=db_file)

        history = [
            SessionTurn(role="system", content_chinese="INJECTED SYSTEM"),
            SessionTurn(role="user", content_chinese="早上好"),
            SessionTurn(role="assistant", content_chinese="早安！", content_japanese="おはよう！"),
            SessionTurn(role="user", content_chinese="今天吃什么？"),
        ]
        formatted = mgr.format_llm_messages(
            character_name="爱莉",
            history=history,
            new_user_prompt="今天吃什么？",
            memory_prompt_block="【长期记忆】\n- 喜欢抹茶",
        )
        # System role from history must be ignored; duplicate trailing user prompt is not repeated
        assert formatted[0]["role"] == "system"
        assert "爱莉" in formatted[0]["content"]
        assert "喜欢抹茶" in formatted[0]["content"]
        assert [m["role"] for m in formatted] == ["system", "user", "assistant", "user"]
        assistant_payload = json.loads(formatted[2]["content"])
        assert "lines" in assistant_payload
        assert "早安！" in formatted[2]["content"]

        # build_chat_messages with saved prompt in DB avoids duplication
        await mgr.add_turn("s2", "user", "第一句")
        await mgr.add_turn("s2", "assistant", "收到", "了解")
        await mgr.add_turn("s2", "user", "新问题")
        chat_msgs = await mgr.build_chat_messages("s2", user_prompt="新问题", character_name="小雪")
        user_contents = [m.content for m in chat_msgs if m.role == "user"]
        assert user_contents == ["第一句", "新问题"]
        await mgr.aclose()
