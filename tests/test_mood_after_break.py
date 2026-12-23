"""A mood from hours ago has had time to pass when the player comes back."""

import json

import pytest

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.services.chat_service import ChatService


async def _system(db_path, ago: str, emotion: str = "angry") -> str:
    async with get_db(db_path) as conn:
        cursor = await conn.execute(
            "INSERT INTO voice_profiles(name, system_prompt, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text)"
            " VALUES('夏目', '你是{character_name}', '', '', '', '')")
        profile_id = cursor.lastrowid
        await conn.execute("INSERT INTO sessions(id, voice_profile_id) VALUES('s', ?)", (profile_id,))
        lines = json.dumps([{
            "zh": "哼，不理你了。", "ja": "もう知らない。", "emotion": emotion, "index": 0, "act": {}, "audio": {"status": "ready", "chunks": []}},
        ], ensure_ascii=False)
        for role, text, said in (("user", "忘了你的生日", None), ("assistant", "哼，不理你了。", lines)):
            await conn.execute(
                "INSERT INTO messages(session_id, role, content_chinese, lines_json, created_at) VALUES('s', ?, ?, ?, datetime('now', ?))",
                (role, text, said, ago))
        await crud.get_or_create_character_affection(conn, user_id="default_user", character_id=profile_id)
        await conn.execute(
            "UPDATE character_affection SET current_emotion = ?, updated_at = datetime('now', ?) WHERE character_id = ?",
            (emotion, ago, profile_id))
        session = await crud.get_session(conn, "s")
        profile = await crud.get_voice_profile(conn, profile_id)
        messages = await ChatService(db_path=db_path)._prepare_messages(
            conn, "s", "我回来了", profile.name, active_profile=profile, session=session, utc_offset_minutes=480)
    return messages[0].content


async def test_a_mood_from_a_moment_ago_goes_on(temp_db_path):
    system = await _system(temp_db_path, "-2 minutes")
    assert "上一轮" in system and "避免生硬跳变" in system and "当前情绪状态：angry" in system


async def test_a_mood_from_days_ago_has_passed(temp_db_path):
    system = await _system(temp_db_path, "-3 days")
    assert "上次分开时你处于「生气不满（angry）」" in system and "避免生硬跳变" not in system
    assert "当前情绪状态：normal" in system


@pytest.mark.parametrize("ago", ["-2 minutes", "-3 days"])
async def test_a_calm_goodbye_needs_no_hint(temp_db_path, ago):
    assert "【情绪连续性】" not in await _system(temp_db_path, ago, "gentle")
