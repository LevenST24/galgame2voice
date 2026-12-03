"""Voices saved by 3.2.11 or earlier with a Chinese or English reference clip voice Japanese lines after upgrading."""

from contextlib import closing
import io
import json
from pathlib import Path
import sqlite3
import wave

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.database import session
from test_character_package_import import _make_package_bytes, _setup_app


def _languages(path: Path) -> list[tuple]:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT name, prompt_lang, text_lang FROM voice_profiles ORDER BY name").fetchall()


@pytest.mark.asyncio
async def test_upgrade_sets_old_reference_language_lines_back_to_japanese(tmp_path):
    path = tmp_path / "old.db"
    await session.init_db(path)
    with closing(sqlite3.connect(path)) as conn:
        # Up to 3.2.11 the reference clip's language was stored as the lines' language too.
        conn.executemany(
            """INSERT INTO voice_profiles
               (name,gpt_weights_path,sovits_weights_path,ref_audio_path,prompt_text,prompt_lang,text_lang)
               VALUES (?,'g.ckpt','s.pth','ref.wav','text',?,?)""",
            [("Chinese", "zh", "zh"), ("English", "en", "en"), ("Japanese", "ja", "ja")],
        )
        conn.commit()
    await session.init_db(path)
    upgraded = _languages(path)
    assert upgraded == [("Chinese", "zh", "ja"), ("English", "en", "ja"), ("Japanese", "ja", "ja")]
    await session.init_db(path)
    assert _languages(path) == upgraded


def _own_voice(root: Path) -> dict[str, str]:
    own = root / "my"
    own.mkdir()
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
        "name": "爱丽丝", "gpt_weights_path": str(own / "g.ckpt"), "sovits_weights_path": str(own / "s.pth"),
        "ref_audio_path": str(own / "ref.wav"), "prompt_text": "自作の声です。",
    }


@pytest.mark.asyncio
async def test_replacing_an_own_voice_with_a_chinese_reference_pack_voices_japanese(tmp_path, monkeypatch):
    manifest = {
        "id": "alice", "name": "爱丽丝", "gpt_weights": "gpt.ckpt", "sovits_weights": "sovits.pth",
        "emotions": {"gentle": {"audio": "refs/gentle.wav", "text": "你好呀。", "lang": "zh"}},
    }
    pkg = _make_package_bytes(
        "zip", "alice", "爱丽丝",
        extra_entries={"manifest.json": json.dumps(manifest, ensure_ascii=False).encode()},
    )
    _root, app = _setup_app(tmp_path, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        await session.init_db()
        created = await client.post("/api/voice/profiles", json=_own_voice(tmp_path))
        assert created.status_code == 201, created.text
        own_id = created.json()["id"]
        res = await client.post(
            "/api/characters/import", params={"filename": "a.zip", "same_name": "replace"}, content=pkg,
        )
        assert res.status_code == 200, res.text
        assert res.json()["imported"][0]["profile_id"] == own_id
        own = next(p for p in (await client.get("/api/voice/profiles")).json()["profiles"] if p["id"] == own_id)
        assert own["prompt_lang"] == "zh" and own["text_lang"] == "ja"
