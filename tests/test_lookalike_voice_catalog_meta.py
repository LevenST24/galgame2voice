"""A voice the player makes under another package's alias is a separate voice: it must not take that
package's background work or default speech speed, which the home screen and new chats read from the
voice list."""
import json

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.main import create_app
from galgame2voice.services.voice_manager import VoiceManager

from tests.test_variant_profile_identity import _accept_model_switch, _install_anna, _profile_by_name, _wav, project  # noqa: F401


@pytest.mark.asyncio
async def test_custom_voice_named_like_a_package_alias_has_no_package_work_or_speed(project, isolate_test_database, monkeypatch):  # noqa: F811
    package = _install_anna(project)
    manifest = json.loads((package / "manifest.json").read_text(encoding="utf-8"))
    manifest["work"] = "annas_game"
    manifest["default_voice_params"] = {"speed": 0.8}
    (package / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    _wav(project / "voices" / "mine.wav")
    (project / "voices" / "mine.ckpt").write_bytes(b"x" * 5000)
    (project / "voices" / "mine.pth").write_bytes(b"x" * 5000)
    monkeypatch.setattr(VoiceManager, "switch_profile", _accept_model_switch)

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        assert (await client.post("/api/characters/rescan")).status_code == 200
        created = await client.post("/api/voice/profiles", json={
            "name": "Anna",
            "gpt_weights_path": "voices/mine.ckpt",
            "sovits_weights_path": "voices/mine.pth",
            "ref_audio_path": "voices/mine.wav",
            "prompt_text": "わたしの声",
            "prompt_lang": "ja",
            "text_lang": "ja",
        })
        assert created.status_code == 201, created.text

        profiles = (await client.get("/api/voice/profiles")).json()
        anna = _profile_by_name(profiles, "安娜")
        assert anna["work"] == "annas_game"
        assert anna["default_tts_speed"] == 0.8
        mine = _profile_by_name(profiles, "Anna")
        assert mine["work"] is None, "the player's own 'Anna' takes 安娜's backgrounds"
        assert mine["default_tts_speed"] is None, "a new chat with the player's own 'Anna' starts at 安娜's speed"

        listed = {row["name"]: row["work"] for row in (await client.get("/api/characters")).json()["characters"] if not row.get("is_builtin")}
        assert listed == {"安娜": "annas_game", "Anna": None}
