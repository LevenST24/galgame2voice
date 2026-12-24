"""A voice the player makes under another package's alias has no portrait, so the model must not be
handed that package's expression menu either: the prompt would ask it to act with another character's faces."""
import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.main import create_app
from galgame2voice.services.chat_pipelines.context_builder import build_chat_context
from galgame2voice.services.session_manager import SessionManager
from galgame2voice.services.voice_manager import VoiceManager

from tests.test_lookalike_voice_portrait import _add_portrait
from tests.test_variant_profile_identity import _accept_model_switch, _install_anna, _profile_by_name, _wav, project  # noqa: F401


async def _context_for(db_path, profile_id):
    async with get_db(db_path) as conn:
        profile = await crud.get_voice_profile(conn, profile_id)
        return await build_chat_context(
            conn=conn, session_id="s-lookalike", user_prompt="你好",
            session_manager=SessionManager(db_path), memory_service=None,
            active_profile=profile, max_history_override=10,
        )


@pytest.mark.asyncio
async def test_custom_voice_named_like_a_package_alias_gets_no_package_acting_menu(project, isolate_test_database, monkeypatch):  # noqa: F811
    package = _install_anna(project)
    _add_portrait(package)
    _wav(project / "voices" / "mine.wav")
    (project / "voices" / "mine.ckpt").write_bytes(b"x" * 5000)
    (project / "voices" / "mine.pth").write_bytes(b"x" * 5000)
    monkeypatch.setattr(VoiceManager, "switch_profile", _accept_model_switch)

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        assert (await client.post("/api/characters/rescan")).status_code == 200
        anna = _profile_by_name((await client.get("/api/voice/profiles")).json(), "安娜")
        created = await client.post("/api/voice/profiles", json={
            "name": "Anna",
            "gpt_weights_path": "voices/mine.ckpt",
            "sovits_weights_path": "voices/mine.pth",
            "ref_audio_path": "voices/mine.wav",
            "prompt_text": "わたしの声",
            "prompt_lang": "ja",
            "text_lang": "ja",
            "system_prompt": "我自己的角色",
        })
        assert created.status_code == 201, created.text
        mine = created.json()["id"]

    own = await _context_for(isolate_test_database, anna["id"])
    assert own.menu is not None and "笑" in own.menu["faces"]

    ctx = await _context_for(isolate_test_database, mine)
    system = ctx[0].content
    assert "我自己的角色" in system
    # Only the bundled background's place, none of the package's faces or poses.
    assert ctx.menu["scenes"] == ["builtin_shiori/seaside_sunset"]
    assert not ctx.menu["faces"] and not ctx.menu["poses"], f"custom voice 'Anna' is given 安娜's acting menu: {ctx.menu}"
    assert "笑" not in system
