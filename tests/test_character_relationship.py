"""Relationship card, memories and promises, and a character's behaviour settings, as the page reads and edits them."""

from datetime import datetime
from unittest.mock import Mock

import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import CharacterAffectionUpdate, UserMemoryCreate
from galgame2voice.database.session import get_db
from galgame2voice.routers import characters
from tests.test_character_identity import client, install, profile, project, rescan

STAGES = {
    "version": "1.0",
    "relationship_stages": [
        {"min_score": 0, "title": "海风初遇", "prompt_guidance": "礼貌文静"},
        {"min_score": 25, "title": "堤岸同行", "level_name": "海畔挚友", "prompt_guidance": "自然亲近"},
    ],
    "milestones": [
        {"id": "walk", "level": 2, "min_score": 25, "title": "黄昏散步", "prompt_unlock": "邀请散步"},
        {"id": "letter", "level": 4, "min_score": 70, "title": "手写信", "prompt_unlock": "分享手写信"},
    ],
}


@pytest.fixture
async def ann(project, client):
    install(project, "ann", "Ann", ["Annie"])
    row = (await rescan(client))["Ann"]
    chat = {"id": "s1", "title": "t", "voice_profile_id": row["id"]}
    assert (await client.post("/api/chat/sessions", json=chat)).status_code == 200
    return row["id"]


async def remember(owner, category, key, value):
    async with get_db() as conn:
        return (await crud.upsert_memory(conn, UserMemoryCreate(
            user_id="default_user", character_id=owner, category=category, fact_key=key, fact_value=value))).id


async def _card(client, **params):
    response = await client.get("/api/characters/relationship", params=params)
    assert response.status_code == 200, response.text
    return response.json()


async def test_the_card_shows_level_progress_and_the_packs_own_stages(client, ann):
    card = await _card(client, session_id="s1")
    assert (card["character_id"], card["character_name"], card["has_behavior_pack"]) == (ann, "Ann", False)
    assert card["affection"] == {"score": 0, "level": 1, "stage_name": "初识/生疏", "next_level_score": 20,
                                 "progress_percent": 0, "interaction_count": 0}
    assert (await client.put(f"/api/characters/{ann}/behavior", json=STAGES)).status_code == 200
    async with get_db() as conn:
        await crud.update_character_affection(
            conn, "default_user", ann, CharacterAffectionUpdate(affection_score=30, interaction_count=7))
    card = await _card(client, character_id=ann)
    assert card["has_behavior_pack"] is True
    assert card["affection"] == {"score": 30, "level": 2, "stage_name": "海畔挚友", "next_level_score": 40,
                                 "progress_percent": 50, "interaction_count": 7}
    assert card["levels"] == ["海风初遇", "海风初遇", "海畔挚友", "海畔挚友", "海畔挚友"]
    assert card["milestones"] == [
        {"level": 2, "title": "黄昏散步", "unlocked": True, "description": "邀请散步"},
        {"level": 4, "title": "手写信", "unlocked": False, "description": "分享手写信"},
    ]
    async with get_db() as conn:
        await crud.update_character_affection(
            conn, "default_user", ann, CharacterAffectionUpdate(affection_score=100))
    top = (await _card(client, character_id=ann))["affection"]
    assert (top["level"], top["next_level_score"], top["progress_percent"]) == (5, None, 100)


async def test_the_player_can_start_closer_and_take_it_back(client, ann):
    url = f"/api/characters/{ann}/relationship"
    for level, score in ((4, 60), (1, 0)):
        affection = (await client.put(url, params={"session_id": "s1"}, json={"level": level})).json()["affection"]
        assert (affection["level"], affection["score"]) == (level, score)
    for bad in ({"level": 0}, {"level": 6}, {"level": "3"}, {}):
        assert (await client.put(url, json=bad)).status_code == 422
    assert (await client.put("/api/characters/999/relationship", json={"level": 2})).status_code == 404


async def test_memories_can_be_corrected_ticked_off_and_deleted(client, ann):
    tea = await remember(ann, "preference", "tea", "红茶")
    sea = await remember(ann, "promise", "promise_sea", "周末去海边")
    nick = await remember(ann, "nickname", "nickname", "小路")

    async def patch(memory_id, body, owner=ann, session_id="s1"):
        return await client.patch(
            f"/api/characters/{owner}/memories/{memory_id}", params={"session_id": session_id}, json=body)

    edited = await patch(tea, {"fact_value": "  " + "茶" * 200 + "  "})
    assert edited.json() == {
        "id": tea, "category": "preference", "fact_value": "茶" * 200, "layer": "profile", "fulfilled": False}
    done = (await patch(sea, {"fact_value": "去海边看晚霞", "fulfilled": True})).json()
    assert (done["fact_value"], done["fulfilled"], done["layer"]) == ("去海边看晚霞", True, "promise")
    async with get_db() as conn:
        assert datetime.fromisoformat((await crud.get_memory(conn, sea)).fulfilled_at).tzinfo is not None
    assert (await _card(client, session_id="s1"))["promises"] == {"active": 0, "fulfilled": 1}
    assert (await patch(sea, {"fulfilled": False})).json()["fulfilled"] is False
    assert (await _card(client, session_id="s1"))["promises"] == {"active": 1, "fulfilled": 0}
    assert (await patch(nick, {"fact_value": "阿明"})).status_code == 200
    async with get_db() as conn:
        assert (await crud.get_character_affection(conn, "default_user", ann)).custom_nickname == "阿明"
    for body in ({}, {"fact_value": "   "}, {"fact_value": "茶" * 201}, {"fulfilled": "yes"}, {"fulfilled": 1}):
        assert (await patch(sea, body)).status_code == 422, body
    refused = await patch(tea, {"fact_value": "绿茶", "fulfilled": True})
    assert (refused.status_code, refused.json()["detail"]) == (422, "只有约定类记忆才能标记完成")
    async with get_db() as conn:
        await crud.upsert_session(conn, session_id="other", user_id="other_user", voice_profile_id=ann)
    for target in ((999999,), (tea, {"fact_value": "抹茶"}, ann + 1), (tea, {"fact_value": "抹茶"}, ann, "other")):
        missing = await patch(*target) if len(target) > 1 else await patch(*target, {"fact_value": "抹茶"})
        assert (missing.status_code, missing.json()["detail"]) == (404, "这条记忆不存在或已被删除")
    for expected in (200, 404):
        deleted = await client.delete(f"/api/characters/{ann}/memories/{nick}", params={"session_id": "s1"})
        assert deleted.status_code == expected
    async with get_db() as conn:
        assert (await crud.get_character_affection(conn, "default_user", ann)).custom_nickname is None
    listed = (await client.get("/api/characters/memories", params={"session_id": "s1"})).json()
    assert (listed["character_id"], listed["character_name"]) == (ann, "Ann")
    assert {(m["id"], m["fact_value"]) for m in listed["memories"]} == {(tea, "茶" * 200), (sea, "去海边看晚霞")}


async def test_a_chat_without_a_character_still_keeps_its_promises(client):
    promise = await remember(0, "promise", "promise_movie", "一起看电影")
    await client.post("/api/chat/sessions", json={"id": "plain", "title": "t"})
    assert await _card(client, session_id="plain") == {
        "character_id": None, "character_name": None, "has_behavior_pack": False, "affection": None,
        "milestones": [], "promises": {"active": 1, "fulfilled": 0},
    }
    ticked = await client.patch(f"/api/characters/0/memories/{promise}", json={"fulfilled": True})
    assert ticked.json()["fulfilled"] is True


async def test_behaviour_is_saved_in_the_pack_and_reset(project, client, ann, monkeypatch):
    url, file = f"/api/characters/{ann}/behavior", project / "characters" / "ann" / "behavior.json"
    fresh = (await client.get(url)).json()
    assert (fresh["source"], fresh["writable"], fresh["is_builtin"]) == ("default", True, False)
    saved = await client.put(url, json=STAGES)
    assert (saved.json()["source"], saved.json()["writable"], file.is_file()) == ("pack", True, True)
    assert (await client.get(url)).json()["config"] == saved.json()["config"]

    for error, status, reason in ((OSError("read-only"), 500, "写入权限"), (ValueError("不是普通文件"), 422, "不是普通文件")):
        with monkeypatch.context() as patch:
            for name in ("save_character_behavior", "reset_character_behavior"):
                patch.setattr(characters, name, Mock(side_effect=error))
            for response in (await client.put(url, json=STAGES), await client.delete(url)):
                assert response.status_code == status and reason in response.json()["detail"]
    reset = (await client.delete(url)).json()
    assert (reset["removed"], reset["source"], file.exists()) == (True, "default", False)
    async with get_db() as conn:
        mine = (await profile(conn, "Annie")).id
    listed = (await client.get("/api/characters")).json()["characters"]
    builtin = next(c["id"] for c in listed if c["is_builtin"])
    for character_id, status, reason in ((mine, 400, "本地角色包"), (builtin, 400, "内置角色"), (999, 404, ""), (0, 404, "")):
        for response in (await client.put(f"/api/characters/{character_id}/behavior", json=STAGES),
                         await client.delete(f"/api/characters/{character_id}/behavior")):
            assert response.status_code == status and reason in response.json()["detail"]
    assert (await client.get(f"/api/characters/{mine}/behavior")).json()["source"] == "default"
    assert (await client.get("/api/characters/not-a-number/behavior")).status_code == 422
