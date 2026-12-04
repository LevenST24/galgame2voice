"""An own voice named like an installed package up to case or width is refused."""

import json

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.database.session import init_db
from galgame2voice.services.voice_resolver import get_voice_resolver
from test_character_package_import import _make_package_bytes, _setup_app
from test_package_own_voice_same_name import _own_voice_files


@pytest.mark.asyncio
@pytest.mark.parametrize("own_name", ["alice", "ALICE", "Ａｌｉｃｅ"])
async def test_own_voice_named_like_a_package_up_to_case_or_width_is_refused(tmp_path, monkeypatch, own_name):
    _root, app = _setup_app(tmp_path, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        await init_db()
        res = await client.post(
            "/api/characters/import",
            params={"filename": "pkg.zip"},
            content=_make_package_bytes("zip", "pkg01", "Alice", system_prompt="角色包的人设"),
        )
        assert res.status_code == 200, res.text
        pkg_profile = res.json()["imported"][0]["profile_id"]

        created = await client.post("/api/voice/profiles", json=_own_voice_files(tmp_path, own_name))

        assert created.status_code == 409, created.text
        assert created.json()["detail"] == "已有名为「Alice」的音色，请换一个名称。"
        names = [p["name"] for p in (await client.get("/api/voice/profiles")).json()["profiles"]]
        assert names == ["Alice"]

        resolver = get_voice_resolver()
        resolver.invalidate()
        ctx = await resolver.resolve_context(profile_id=pkg_profile)
        assert ctx.get_emotion_ref("gentle") is not None

        saved = await client.put(f"/api/characters/{pkg_profile}/system-prompt", json={"system_prompt": "新的人设"})
        assert saved.status_code == 200, saved.text
        manifest = json.loads((tmp_path / "characters" / "pkg" / "manifest.json").read_text("utf-8"))
        assert manifest["system_prompt"] == "新的人设"
