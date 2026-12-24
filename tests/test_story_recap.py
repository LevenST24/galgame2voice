"""A long chat keeps a recap of what no longer fits the prompt."""

import pytest

from galgame2voice.adapters.base import BaseLLMAdapter, TestResult
from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.services.chat_pipelines.last_chat import build_last_chat_block
from galgame2voice.services.chat_pipelines.story_recap import build_recap_block, change_recap, clean_recap
from galgame2voice.services.chat_service import ChatService

REPLY = '{"lines": [{"zh": "好呀。", "ja": "いいよ。", "emotion": "gentle"}]}'


class _Model(BaseLLMAdapter):
    def __init__(self, base_url: str = "https://api.example.com/v1") -> None:
        super().__init__(api_key="k", base_url=base_url)
        self.recap: str | Exception = "玩家和夏目在祭典上说好了一起看海。"
        self.asked: list[list] = []

    async def stream_chat(self, messages, model, temperature=1.0, **kwargs):
        if "【接下来的对话】" not in messages[-1].content:
            yield REPLY
            return
        self.asked.append(list(messages))
        if isinstance(self.recap, Exception):
            raise self.recap
        yield self.recap

    async def test_connection(self, model=None):
        return TestResult(success=True, message="ok")

    async def list_models(self):
        return ["m"]


async def _talk(path, count: int, first: int = 0) -> None:
    async with get_db(path) as conn:
        await conn.execute("INSERT OR IGNORE INTO sessions(id) VALUES('s')")
        for i in range(first, first + count):
            await conn.execute(
                "INSERT INTO messages(session_id, role, content_chinese) VALUES('s', ?, ?)",
                ("assistant" if i % 2 else "user", f"第{i}句"))
        await conn.commit()


async def _block(path) -> str:
    async with get_db(path) as conn:
        return await build_recap_block(conn, "s")


async def test_only_what_left_the_transcript_is_recapped_and_the_next_recap_builds_on_it(temp_db_path):
    keeper, model = ChatService(db_path=temp_db_path).story_recaps, _Model()
    await _talk(temp_db_path, 43)
    assert not await keeper.refresh("s", "夏目", model, "m", 10) and not model.asked
    await _talk(temp_db_path, 1, first=43)
    assert await keeper.refresh("s", "夏目", model, "m", 10)
    asked = model.asked[0][-1].content
    assert "玩家：第0句" in asked and "夏目：第23句" in asked and "第24句" not in asked and "已有的提要" not in asked
    assert "一起看海" in await _block(temp_db_path)

    model.recap = "后来他们真的去了海边。"
    await _talk(temp_db_path, 24, first=44)
    assert await keeper.refresh("s", "夏目", model, "m", 10)
    asked = model.asked[1][-1].content
    assert "【已有的提要】\n玩家和夏目在祭典上说好了一起看海。" in asked and "第24句" in asked and "第23句" not in asked
    assert (await _block(temp_db_path)).endswith("后来他们真的去了海边。")


async def test_a_failing_service_is_left_alone_for_a_while(temp_db_path):
    keeper, model = ChatService(db_path=temp_db_path).story_recaps, _Model()
    model.recap = RuntimeError("429")
    await _talk(temp_db_path, 44)
    with pytest.raises(RuntimeError):
        await keeper.refresh("s", "夏目", model, "m", 10)
    await _talk(temp_db_path, 2, first=44)
    assert not await keeper.refresh("s", "夏目", model, "m", 10) and len(model.asked) == 1
    model.recap = "说好了一起看海。"
    await _talk(temp_db_path, 6, first=46)
    assert await keeper.refresh("s", "夏目", model, "m", 10)


async def test_a_very_old_chat_says_that_its_beginning_is_missing(temp_db_path):
    keeper, model = ChatService(db_path=temp_db_path).story_recaps, _Model()
    await _talk(temp_db_path, 400)
    assert await keeper.refresh("s", "夏目", model, "m", 10)
    asked = model.asked[0][-1].content
    assert asked.startswith("【接下来的对话】\n（更早还聊了很多，这里省略）\n玩家：第220句") and asked.endswith("第379句")


async def test_clearing_the_chat_clears_the_recap(temp_db_path):
    keeper = ChatService(db_path=temp_db_path).story_recaps
    await _talk(temp_db_path, 44)
    await keeper.refresh("s", "夏目", _Model(), "m", 10)
    async with get_db(temp_db_path) as conn:
        await crud.clear_session_messages(conn, session_id="s")
    assert await _block(temp_db_path) == ""


async def test_a_new_chat_knows_the_story_of_the_last_one(temp_db_path):
    keeper = ChatService(db_path=temp_db_path).story_recaps
    await _talk(temp_db_path, 44)
    await keeper.refresh("s", "夏目", _Model(), "m", 10)
    async with get_db(temp_db_path) as conn:
        await conn.execute(
            "INSERT INTO voice_profiles(id, name, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text) "
            "VALUES(7, '夏目', '', '', '', '')")
        await conn.execute("UPDATE sessions SET voice_profile_id = 7")
        await conn.execute("INSERT INTO sessions(id, voice_profile_id) VALUES('new', 7)")
        block = await build_last_chat_block(conn, "new", 7, "夏目", len)
    assert "一起看海" in block and block.index("一起看海") < block.index("第43句")


@pytest.mark.parametrize(("base_url", "recapped"), [("https://api.example.com/v1", True), ("http://127.0.0.1:11434/v1", False)])
async def test_a_reply_brings_it_up_to_date_for_cloud_models_only(temp_db_path, base_url, recapped):
    service, model = ChatService(db_path=temp_db_path), _Model(base_url)

    async def adapter(*args, **kwargs):
        return model, "m", "custom"

    service._get_active_llm_adapter = adapter
    service.tts_disabled = True
    await _talk(temp_db_path, 60)
    events = [event async for event in service.stream_chat("去看海吧", session_id="s")]
    assert events[-1]["event"] == "done", events[-1]
    await service.aclose()
    assert bool(model.asked) is recapped
    async with get_db(temp_db_path) as conn:
        messages = await service._prepare_messages(conn, "s", "走吧", "夏目", recall_earlier=recapped)
    prompt = messages[0].content
    assert ("【前情提要】" in prompt) is recapped
    if recapped:
        assert prompt.index("【前情提要】") < prompt.index("【更早的对话】")


@pytest.mark.parametrize(("answer", "kept"), [
    ("【前情提要】\n他们去了海边。\n约好再来。", "他们去了海边。 约好再来。"), ("```\n去了海边。\n```", "去了海边。"),
    ('{"lines": []}', ""), (" \n", ""),
])
def test_only_the_recap_is_kept(answer, kept):
    assert clean_recap(answer) == kept


async def test_the_players_wording_is_kept_and_built_on(temp_db_path):
    keeper, model = ChatService(db_path=temp_db_path).story_recaps, _Model()
    await _talk(temp_db_path, 44)
    async with get_db(temp_db_path) as conn:
        assert await change_recap(conn, "s", "还没有提要") is None
    await keeper.refresh("s", "夏目", model, "m", 10)
    async with get_db(temp_db_path) as conn:
        assert await change_recap(conn, "s", " 其实是夏目提的。 ") == "其实是夏目提的。"
    assert (await _block(temp_db_path)).endswith("其实是夏目提的。")
    await _talk(temp_db_path, 24, first=44)
    await keeper.refresh("s", "夏目", model, "m", 10)
    assert "【已有的提要】\n其实是夏目提的。" in model.asked[1][-1].content
    async with get_db(temp_db_path) as conn:
        assert await change_recap(conn, "s", "") == ""
    assert await _block(temp_db_path) == ""


async def test_a_recap_being_written_does_not_replace_the_players_change(temp_db_path):
    keeper = ChatService(db_path=temp_db_path).story_recaps

    class _Slow(_Model):
        async def stream_chat(self, messages, model, temperature=1.0, **kwargs):
            async with get_db(temp_db_path) as conn:
                await change_recap(conn, "s", "玩家改的。")
            yield "模型写的。"

    await _talk(temp_db_path, 44)
    await keeper.refresh("s", "夏目", _Model(), "m", 10)
    await _talk(temp_db_path, 24, first=44)
    assert not await keeper.refresh("s", "夏目", _Slow(), "m", 10)
    assert (await _block(temp_db_path)).endswith("玩家改的。")
