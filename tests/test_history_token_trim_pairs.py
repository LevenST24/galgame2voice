"""A long chat trimmed to the token budget must not open on a reply whose question was cut off."""

from galgame2voice.services.session_manager import SessionManager


async def test_token_trim_does_not_open_on_an_orphaned_reply(temp_db_path):
    sm = SessionManager(temp_db_path)
    sid = "sess-long-chat"
    # One long message from the player early on (a pasted paragraph), then a normal long chat
    # with full bilingual replies, all inside the 40-message window the settings slider allows.
    await sm.add_turn(sid, "user", "我给你讲讲我今天遇到的事情" * 40, "")
    await sm.add_turn(sid, "assistant", "原来是这样啊" * 30, "そうだったんだ" * 30)
    for i in range(18):
        await sm.add_turn(sid, "user", f"然后呢{i}", "")
        await sm.add_turn(sid, "assistant", "嗯嗯我在听" * 25, "うんうん聞いてるよ" * 25)
    await sm.add_turn(sid, "user", "你还记得吗", "")

    msgs = await sm.build_chat_messages(
        session_id=sid, user_prompt="你还记得吗", character_name="夏目", max_messages=40,
    )
    roles = [m.role for m in msgs]
    # Setup: the budget really trimmed this chat (the 40-message window holds all 39 rows).
    assert roles[0] == "system" and roles[-1] == "user"
    assert len(msgs) - 1 < 39
    assert "我给你讲讲" not in "".join(m.content for m in msgs[1:])

    assert roles[1] == "user", f"history opens with {roles[1]!r}: the model sees a reply without its question"
