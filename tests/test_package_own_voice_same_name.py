"""A character package named like a voice the user made asks before taking that voice over."""

import io
import json
import zipfile
import wave
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.database.session import get_db, init_db
from galgame2voice.services import character_package_import
from test_character_package_import import _make_package_bytes, _setup_app


def _own_voice_files(root: Path, name: str = "爱丽丝") -> dict[str, str]:
    own = root / "my"
    own.mkdir(exist_ok=True)
    (own / "g.ckpt").write_bytes(b"g" * 1024)
    (own / "s.pth").write_bytes(b"s" * 1024)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\x02\x00" * 8000 * 5)
    (own / "ref.wav").write_bytes(buf.getvalue())
    return {
        "name": name,
        "gpt_weights_path": str(own / "g.ckpt"),
        "sovits_weights_path": str(own / "s.pth"),
        "ref_audio_path": str(own / "ref.wav"),
        "prompt_text": "自作の声です。",
        "system_prompt": "我自己写的人设",
    }


async def _create_own_voice(client, root, name: str = "爱丽丝") -> int:
    created = await client.post("/api/voice/profiles", json=_own_voice_files(root, name))
    assert created.status_code in (200, 201), created.text
    return created.json()["id"]


def _client(tmp_path, monkeypatch):
    _root, app = _setup_app(tmp_path, monkeypatch)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080")


async def _profiles(client) -> dict[int, dict]:
    return {p["id"]: p for p in (await client.get("/api/voice/profiles")).json()["profiles"]}


def _import(client, **params):
    return client.post(
        "/api/characters/import",
        params={"filename": "a.zip", **params},
        content=_make_package_bytes("zip", "alice", "爱丽丝", system_prompt="角色包的人设"),
    )


@pytest.mark.asyncio
async def test_import_asks_before_taking_over_an_own_voice_of_the_same_name(tmp_path, monkeypatch):
    async with _client(tmp_path, monkeypatch) as client:
        await init_db()
        own_id = await _create_own_voice(client, tmp_path)
        res = await _import(client)
        assert res.status_code == 409
        assert res.json()["code"] == "own_voice_same_name" and res.json()["names"] == ["爱丽丝"]
        assert not (tmp_path / "characters" / "alice").exists()
        own = (await _profiles(client))[own_id]
        assert own["name"] == "爱丽丝" and own["system_prompt"] == "我自己写的人设"


@pytest.mark.asyncio
async def test_keep_both_renames_the_own_voice_and_leaves_its_persona(tmp_path, monkeypatch):
    async with _client(tmp_path, monkeypatch) as client:
        await init_db()
        own_id = await _create_own_voice(client, tmp_path)
        res = await _import(client, same_name="keep_both")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["kept_own_voices"] == [{"name": "爱丽丝", "renamed_to": "爱丽丝（自建）"}]
        profiles = await _profiles(client)
        own = profiles[own_id]
        assert own["name"] == "爱丽丝（自建）"
        assert own["system_prompt"] == "我自己写的人设" and own["prompt_text"] == "自作の声です。"
        package_id = body["imported"][0]["profile_id"]
        assert package_id != own_id
        assert profiles[package_id]["name"] == "爱丽丝" and profiles[package_id]["system_prompt"] == "角色包的人设"


@pytest.mark.asyncio
async def test_replace_lets_the_package_take_over_the_own_voice(tmp_path, monkeypatch):
    async with _client(tmp_path, monkeypatch) as client:
        await init_db()
        own_id = await _create_own_voice(client, tmp_path)
        res = await _import(client, same_name="replace")
        assert res.status_code == 200, res.text
        assert res.json()["imported"][0]["profile_id"] == own_id
        own = (await _profiles(client))[own_id]
        assert own["system_prompt"] == "角色包的人设" and own["prompt_text"] == "爱丽丝の優しい声。"
        assert own["gpt_weights_path"] == "characters/a/gpt.ckpt" and own["sovits_weights_path"] == "characters/a/sovits.pth"
        assert own["ref_audio_path"] == "characters/a/refs/gentle.wav"



@pytest.mark.asyncio
async def test_failed_replace_gives_the_own_voice_back(tmp_path, monkeypatch):
    async with _client(tmp_path, monkeypatch) as client:
        await init_db()
        own_id = await _create_own_voice(client, tmp_path)

        def fail_after_takeover(_pkg):
            raise character_package_import._ImportValidationError("导入中途失败")

        monkeypatch.setattr(character_package_import, "_package_missing_voice_weights", fail_after_takeover)
        res = await _import(client, same_name="replace")
        assert res.status_code == 422, res.text
        own = (await _profiles(client))[own_id]
        assert own["name"] == "爱丽丝" and own["system_prompt"] == "我自己写的人设"
        async with get_db() as conn:
            row = await (await conn.execute("SELECT package_id FROM voice_profiles WHERE id = ?;", (own_id,))).fetchone()
        assert row["package_id"] is None

@pytest.mark.asyncio
async def test_keep_both_renames_name_and_alias_own_voices(tmp_path, monkeypatch):
    async with _client(tmp_path, monkeypatch) as client:
        await init_db()
        id_name = await _create_own_voice(client, tmp_path, "爱丽丝")
        id_alias = await _create_own_voice(client, tmp_path, "alice")
        res = await _import(client)
        assert res.status_code == 409 and res.json()["names"] == ["爱丽丝", "alice"]
        res = await _import(client, same_name="keep_both")
        assert res.status_code == 200, res.text
        profiles = await _profiles(client)
        assert profiles[id_name]["name"] == "爱丽丝（自建）" and profiles[id_alias]["name"] == "alice（自建）"
        assert profiles[id_alias]["system_prompt"] == "我自己写的人设"
        assert res.json()["imported"][0]["profile_id"] not in (id_name, id_alias)


@pytest.mark.asyncio
async def test_non_list_aliases_returns_422_instead_of_500_or_char_clash(tmp_path, monkeypatch):
    async with _client(tmp_path, monkeypatch) as client:
        await init_db()
        await _create_own_voice(client, tmp_path, "小")
        for bad_aliases in (123, "小爱"):
            bad = {"manifest.json": json.dumps({"id": "alice", "name": "爱丽丝", "aliases": bad_aliases}).encode()}
            pkg = _make_package_bytes("zip", "alice", "爱丽丝", extra_entries=bad)
            res = await client.post("/api/characters/import", params={"filename": "a.zip"}, content=pkg)
            assert res.status_code == 422, res.text


@pytest.mark.asyncio
async def test_reimporting_an_installed_package_does_not_ask(tmp_path, monkeypatch):
    root, app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        assert (await _import(client)).status_code == 200
        res = await _import(client, overwrite="1")
        assert res.status_code == 200, res.text


@pytest.mark.asyncio
async def test_rescan_of_a_hand_copied_package_keeps_the_own_voice(tmp_path, monkeypatch):
    async with _client(tmp_path, monkeypatch) as client:
        await init_db()
        own_id = await _create_own_voice(client, tmp_path)
        # The README also lets players unzip a package into characters/ and click 扫描.
        pkg = _make_package_bytes("zip", "alice", "爱丽丝", system_prompt="角色包的人设")
        with zipfile.ZipFile(io.BytesIO(pkg)) as zf:
            zf.extractall(tmp_path / "characters" / "爱丽丝")
        res = await client.post("/api/characters/rescan")
        assert res.status_code == 200, res.text
        profiles = await _profiles(client)
        own = profiles[own_id]
        assert own["name"] == "爱丽丝（自建）" and own["system_prompt"] == "我自己写的人设"
        package_rows = [p for p in profiles.values() if p["name"] == "爱丽丝"]
        assert len(package_rows) == 1 and package_rows[0]["id"] != own_id
        assert package_rows[0]["system_prompt"] == "角色包的人设"
        saved = await client.put(f"/api/characters/{own_id}/system-prompt", json={"system_prompt": "再改一次"})
        assert saved.status_code == 200, saved.text
        assert saved.json()["manifest_path"] is None


@pytest.mark.asyncio
async def test_replace_only_marks_the_replaced_voice_not_other_alias_own_voices(tmp_path, monkeypatch):
    async with _client(tmp_path, monkeypatch) as client:
        await init_db()
        id_name = await _create_own_voice(client, tmp_path, "爱丽丝")
        id_alias = await _create_own_voice(client, tmp_path, "alice")
        res = await _import(client, same_name="replace")
        assert res.status_code == 200, res.text
        assert res.json()["imported"][0]["profile_id"] == id_name
        async with get_db() as conn:
            alias_row = await (await conn.execute("SELECT package_id FROM voice_profiles WHERE id = ?;", (id_alias,))).fetchone()
        assert alias_row["package_id"] is None

        # When the package later renames itself, the untouched alias own voice must not be overwritten as the package's row.
        manifest_path = tmp_path / "characters" / "a" / "manifest.json"
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        data["name"] = "爱丽丝·新"
        manifest_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        rescan = await client.post("/api/characters/rescan")
        assert rescan.status_code == 200, rescan.text
        profiles = await _profiles(client)
        assert profiles[id_name]["name"] == "爱丽丝·新"
        assert profiles[id_alias]["name"] == "alice（自建）"
        assert profiles[id_alias]["system_prompt"] == "我自己写的人设"
