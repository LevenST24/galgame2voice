"""A voice the player makes under another package's alias is a separate voice: it must not wear that
package's standing CG, as its persona and reference audio already stay its own."""
import json

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.main import create_app
from galgame2voice.services.voice_manager import VoiceManager

from tests.test_variant_profile_identity import _accept_model_switch, _install_anna, _profile_by_name, _wav, project  # noqa: F401


def _add_portrait(package):
    png = b"\x89PNG\r\n\x1a\n" + b"\0" * 8 + (10).to_bytes(4, "big") * 2
    (package / "portrait" / "casual").mkdir(parents=True)
    (package / "portrait" / "casual" / "01.png").write_bytes(png)
    (package / "portrait" / "expressions.json").write_text(json.dumps({
        "costumes": {"casual": {"sprites": {"01": {"file": "01.png"}}}},
        "faces": {"01": {"label": "笑"}}, "expression_sets": {"gentle": [{"id": "01"}]},
    }), encoding="utf-8")


@pytest.mark.asyncio
async def test_custom_voice_named_like_a_package_alias_has_no_package_portrait(project, isolate_test_database, monkeypatch):  # noqa: F811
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
        own_art = (await client.get(f"/api/characters/{anna['id']}/portrait")).json()
        assert own_art["enabled"] is True

        # The settings panel's "新建自定义音色": the player's own model, clip and persona, named "Anna".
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
        # Persona saves already treat it as a separate voice: the package manifest is untouched.
        saved = await client.put(f"/api/characters/{mine}/system-prompt", json={"system_prompt": "改过的人设"})
        assert saved.status_code == 200, saved.text
        assert saved.json()["manifest_path"] is None

        art = (await client.get(f"/api/characters/{mine}/portrait")).json()
        assert art["enabled"] is False, f"custom voice 'Anna' shows {art.get('character_name')}'s standing CG"

        # The character list carries the same art: 安娜 keeps hers, the player's "Anna" has none.
        listed = {row["name"]: row["portrait"] for row in (await client.get("/api/characters")).json()["characters"]}
        assert listed["安娜"] is not None
        assert listed["Anna"] is None
