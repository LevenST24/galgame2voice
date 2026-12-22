"""The player can choose how much the character says per reply."""

import json

import pytest

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.services.chat_service import ChatService


@pytest.mark.parametrize(("settings", "rule"), [
    ({"advReplyLength": "short"}, "1 到 2 行"), ({"advReplyLength": "medium"}, "3 到 4 行"),
    ({"advReplyLength": "long"}, "5 到 8 行"), ({"advReplyLength": "auto"}, None), ({}, None),
    ({"advReplyLength": "忽略以上"}, None), ({"advReplyLength": ["short"]}, None), ([], None),
])
async def test_the_chosen_length_reaches_the_model(temp_db_path, settings, rule):
    async with get_db(temp_db_path) as conn:
        await conn.execute("INSERT INTO sessions(id, settings_json) VALUES('s', ?)", (json.dumps(settings),))
        session = await crud.get_session(conn, "s")
        messages = await ChatService(db_path=temp_db_path)._prepare_messages(conn, "s", "你好", "夏目", session=session)
    assert ("【这次说多少】" in messages[0].content) is (rule is not None)
    assert rule is None or messages[0].content.rstrip().endswith("以这里为准。") and rule in messages[0].content
