"""The reply contract tells the model to drop any output format the persona asks for."""

from types import SimpleNamespace

import pytest

from galgame2voice.database.session import get_db
from galgame2voice.services.chat_pipelines import context_builder
from galgame2voice.services.chat_pipelines.context_builder import build_chat_context
from galgame2voice.services.chat_pipelines.reply_contract import render_lines_contract
from galgame2voice.services.session_manager import SessionManager

# Worded differently from the legacy contracts strip_old_format_block knows, so it stays in the prompt.
PERSONA = (
    "你是爱丽丝，温柔的魔法少女，称呼玩家为「前辈」。\n\n"
    "【回复格式】只输出 JSON，不要多余文字："
    '{"tts": {"speed": 1.0, "temp": 0.9, "emotion": "gentle"}, "chinese": "中文台词", "japanese": "日语台词"}'
)


@pytest.mark.asyncio
async def test_contract_overrides_a_persona_with_its_own_bilingual_format(temp_db_path, monkeypatch):
    monkeypatch.setattr(context_builder, "_build_acting_menu", lambda name, outfit=None: None)
    monkeypatch.setattr(context_builder, "with_bundled_scene", lambda menu: menu)
    profile = SimpleNamespace(id=1, name="爱丽丝", system_prompt=PERSONA)
    async with get_db(temp_db_path) as conn:
        messages = await build_chat_context(
            conn=conn,
            session_id="s",
            user_prompt="你好",
            session_manager=SessionManager(temp_db_path),
            memory_service=None,
            active_profile=profile,
            session=SimpleNamespace(user_id="u"),
        )

    system = messages[0].content
    override = "以下回复格式取代上文人设中任何输出格式要求，只按以下格式输出。"
    persona_end = system.index('"japanese": "日语台词"}')
    assert persona_end < system.index(override)
    assert system.endswith(override + "\n" + render_lines_contract(None))
