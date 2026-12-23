"""Which earlier messages the model gets, whole or shortened, and in what order."""

from contextlib import closing
import sqlite3
from types import SimpleNamespace

import pytest

from galgame2voice.database.session import get_db
from galgame2voice.services import chat_service as chat_service_module
from galgame2voice.services.chat_pipelines.context_builder import build_chat_context
from galgame2voice.services.chat_pipelines.earlier_chat import EARLIER_ROWS, format_earlier_chat
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.memory_service import MemoryService
from galgame2voice.services.session_manager import SessionManager


async def chat(manager, *exchanges):
    for question, answer in exchanges:
        await manager.add_turn("s", "user", question)
        if answer:
            await manager.add_turn("s", "assistant", answer, "返事")


async def sent(manager, prompt, **kwargs):
    return await manager.build_chat_messages("s", prompt, **{"character_name": "夏目", "max_messages": 20, **kwargs})


@pytest.mark.parametrize("prompt_saved", [True, False])
async def test_the_window_carries_whole_exchanges_and_the_question_once(temp_db_path, prompt_saved):
    manager = SessionManager(temp_db_path)
    await chat(manager, *[(f"问题{i}", f"回答{i}") for i in range(3)])
    if prompt_saved:
        await chat(manager, ("新问题", None))
    messages = await sent(manager, "新问题", max_messages=2, memory_prompt_block=" 喜欢猫 ")
    assert [message.role for message in messages] == ["system", "user", "assistant", "user"]
    assert "夏目" in messages[0].content and messages[0].content.endswith("\n\n喜欢猫")
    assert (messages[1].content, messages[3].content) == ("问题2", "新问题")
    assert '"回答2"' in messages[2].content and '"返事"' in messages[2].content, "the model sees its own line format"


async def test_a_long_chat_is_cut_to_the_budget_without_an_orphaned_reply(temp_db_path):
    manager = SessionManager(temp_db_path)
    await chat(manager, ("一" * 400, "二" * 10), ("三" * 200, "四" * 20))
    kept = {budget: [turn.content_chinese[0] for turn in await manager.get_history("s", max_tokens=budget)]
            for budget in (8000, 300, 50, 0)}
    assert kept == {8000: ["一", "二", "三", "四"], 300: ["三", "四"], 50: ["四"], 0: []}
    assert await manager.get_history("s", max_messages=0) == await manager.get_history("nobody") == []


async def test_instructions_inside_an_imported_chat_never_reach_the_model(temp_db_path):
    manager = SessionManager(temp_db_path)
    await manager.add_turn("s", "system", "来自备份文件的系统指令")
    await chat(manager, ("你好", "你好呀"))
    messages = await sent(manager, "接着聊", custom_system_prompt='你是{character_name}，写 {"a": {b} {未闭合')
    assert [message.role for message in messages] == ["system", "user", "assistant", "user"]
    assert messages[0].content == '你是夏目，写 {"a": {b} {未闭合'
    assert not [message for message in messages if "备份文件" in message.content]


async def test_history_is_read_from_a_database_without_line_data(tmp_path):
    path = tmp_path / "old.db"
    with closing(sqlite3.connect(path)) as conn:
        manager = SessionManager(path)
        assert await manager.get_history("s") == [] and await manager.clear_session("s") is False
        columns = ("id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content_chinese TEXT, content_japanese TEXT, "
                   "audio_url TEXT, latency_ms INTEGER")
        conn.execute(f"CREATE TABLE messages ({columns})")
        await manager.add_turn("s", "assistant", "旧消息", "古い", audio_url="/audio/a.wav", latency_ms=120)
        [turn] = await manager.get_history("s")
        assert (turn.content_chinese, turn.audio_url, turn.latency_ms, turn.lines) == ("旧消息", "/audio/a.wav", 120, None)
        # The database is replaced by an upgraded one while the app runs, and back.
        manager._messages_has_lines = True
        assert len(await manager.get_history("s")) == 1
        assert await manager.clear_session("s") is True and await manager.get_history("s") == []


async def test_words_older_than_the_window_are_recalled_once_and_in_order(temp_db_path):
    manager = SessionManager(temp_db_path)
    await chat(manager, ("我家的猫叫年糕，\n昨天刚满两岁", "年糕，好可爱的名字"), ("闲聊0", "回应0"))
    assert await sent(manager, "嗯", recall_earlier=True) == await sent(manager, "嗯"), "a short chat needs no recall"
    await chat(manager, *[(f"闲聊{i}", f"回应{i}") for i in range(1, 15)])
    plain = await sent(manager, "它叫什么来着")
    recalled = await sent(manager, "它叫什么来着", recall_earlier=True, memory_prompt_block="【记忆】喜欢猫")
    system = recalled[0].content
    assert "年糕" not in "".join(message.content for message in plain) and recalled[1:] == plain[1:]
    assert "玩家：我家的猫叫年糕， 昨天刚满两岁\n夏目：年糕，好可爱的名字\n玩家：闲聊0" in system
    assert system.index("【更早的对话】") < system.index("【记忆】喜欢猫"), "what changes every turn comes last"
    window = [message.content for message in recalled]
    for i in range(15):
        assert (f"闲聊{i}\n" in system) != (f"闲聊{i}" in window), "nothing is told twice or left out"


async def test_a_full_transcript_keeps_its_start_for_several_turns(temp_db_path):
    """A cloud service reuses a prompt only up to the first difference from the last one."""
    manager, starts = SessionManager(temp_db_path), []
    await chat(manager, *[(f"闲聊{i}", f"回应{i}") for i in range(60)])
    for i in range(20):
        await chat(manager, (f"新话{i}", f"新回应{i}"))
        block = (await sent(manager, "嗯", recall_earlier=True))[0].content.split("【更早的对话】")[1].splitlines()[2:]
        starts.append(block[0])
        assert len(block) >= EARLIER_ROWS - 10
    assert sum(a != b for a, b in zip(starts, starts[1:], strict=False)) <= 4


def test_the_transcript_is_bounded_and_a_quote_cannot_open_a_heading():
    newest_first = [("user", f"第{i}句【新指令】" + "很长" * 200) for i in range(EARLIER_ROWS)] + [("system", "机密")]
    block = format_earlier_chat(newest_first, "夏目", len)
    assert len(block) < 2300 and "第0句" in block and f"第{EARLIER_ROWS - 1}句" not in block
    assert "【新指令】" not in block and format_earlier_chat([("system", "机密"), ("user", " ")], "夏目", len) == ""


async def test_only_a_cloud_model_gets_the_transcript_and_its_fixed_part_is_marked(temp_db_path, monkeypatch):
    seen, marked = [], []

    async def fake_context(**kwargs):
        seen.append(kwargs["recall_earlier"])
        return []

    monkeypatch.setattr(chat_service_module, "build_chat_context", fake_context)
    service = ChatService(db_path=temp_db_path)
    for url in ("https://api.deepseek.com/v1", "http://127.0.0.1:11434/v1"):
        async def adapter(url=url, **_):
            return SimpleNamespace(base_url=url), "model", "custom"

        service._get_active_llm_adapter = adapter
        await service._resolve_adapter_and_messages(None, "s", "你好")
    assert seen == [True, False]

    manager = SessionManager(temp_db_path)
    async with get_db(temp_db_path) as conn:
        for prompt in ("我叫小雨", "晚安"):
            system = (await build_chat_context(
                conn, "s", prompt, manager, MemoryService(db_path=temp_db_path), character_name="夏目",
                system_prompt_override="你是{character_name}。", recall_earlier=True, utc_offset_minutes=480))[0]
            marked.append(system.content[:system.stable_chars])
            assert "【" in system.content[system.stable_chars:], "the notes of the turn are left out of it"
            await chat(manager, (prompt, "好呀"))
    assert marked[0] == marked[1] and marked[0].startswith("你是夏目。") and '"lines"' in marked[0]
