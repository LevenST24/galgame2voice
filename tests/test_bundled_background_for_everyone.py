"""With no artwork installed, the stage shows the bundled background and the character knows the place."""

from types import SimpleNamespace

from galgame2voice.database.session import get_db, init_db
from galgame2voice.services.chat_pipelines import context_builder
from galgame2voice.services.chat_pipelines.context_builder import build_chat_context
from galgame2voice.services.session_manager import SessionManager

BUNDLED = "builtin_shiori/seaside_sunset"


async def _context(tmp_path, background="", lines=None):
    db_path = tmp_path / "bundled.db"
    await init_db(db_path)
    manager = SessionManager(db_path)
    if lines:
        await manager.add_turn("s", "user", "走吧")
        await manager.add_turn("s", "assistant", "到了。", lines=lines)
    async with get_db(db_path) as conn:
        return await build_chat_context(
            conn=conn, session_id="s", user_prompt="你好", session_manager=manager, memory_service=None,
            active_profile=SimpleNamespace(id=1, name="小夜", system_prompt="你是小夜。"),
            session=SimpleNamespace(user_id="u", voice_profile_id=1,
                                    settings_json='{"advBackground": "%s"}' % background),
        )


async def test_a_character_without_artwork_is_at_the_bundled_place(tmp_path, monkeypatch):
    monkeypatch.setattr(context_builder, "_load_available_scenes", lambda name: [])
    context = await _context(tmp_path)
    assert context.menu["scenes"] == [BUNDLED]
    assert "你和玩家现在在「海边黄昏」" in context[0].content


async def test_the_story_can_leave_the_bundled_place(tmp_path, monkeypatch):
    monkeypatch.setattr(context_builder, "_load_available_scenes", lambda name: [])
    context = await _context(tmp_path, lines=[{
        "index": 0, "zh": "到了。", "ja": "着いた。", "emotion": "gentle",
        "act": {"place": "教室"}, "audio": {"status": "ready", "chunks": []},
    }])
    assert "你和玩家现在在「教室」" in context[0].content


async def test_the_plain_sky_has_no_place(tmp_path, monkeypatch):
    monkeypatch.setattr(context_builder, "_load_available_scenes", lambda name: [])
    context = await _context(tmp_path, background="none")
    assert "【当前地点】" not in context[0].content
    assert not context.menu.get("scenes")


async def test_the_players_own_artwork_wins(tmp_path, monkeypatch):
    own = SimpleNamespace(key="mine/room", name="教室", work="mine")
    monkeypatch.setattr(context_builder, "_load_available_scenes", lambda name: [own])
    context = await _context(tmp_path)
    assert context.menu["scenes"] == ["mine/room"]
    assert "海边黄昏" not in context[0].content
