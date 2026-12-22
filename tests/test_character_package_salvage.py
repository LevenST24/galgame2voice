"""Importing a package someone else made: unusable emotion clips are left out instead of refusing the whole package."""

from __future__ import annotations

import io
import json
import zipfile

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.config import get_settings
from galgame2voice.database.session import init_db
from galgame2voice.main import create_app
from galgame2voice.services.character_manager import CharacterManager
from tests.helpers.audio import make_test_wav_bytes


def _wav(seconds: float, amplitude: int = 1) -> bytes:
    return make_test_wav_bytes(duration_sec=seconds, sample_rate=8000, amplitude=amplitude)


def _pack(clips: dict[str, bytes | None], *, default: str = "gentle", audio: dict[str, str] | None = None) -> bytes:
    emotions = {
        name: {"audio": (audio or {}).get(name, f"refs/{name}.wav"), "text": "こんにちは。", "lang": "ja"} for name in clips
    }
    manifest = {"id": "alice", "name": "爱丽丝", "system_prompt": "你是爱丽丝", "default_emotion": default, "emotions": emotions}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("alice/manifest.json", json.dumps(manifest, ensure_ascii=False))
        for name, content in clips.items():
            if content is not None:
                zf.writestr(f"alice/refs/{name}.wav", content)
    return buf.getvalue()


@pytest.fixture
async def send(tmp_path, monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    CharacterManager.reset_instance()
    app = create_app()
    await init_db()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:

        async def post(content: bytes, **params):
            return await client.post("/api/characters/import", params={"filename": "a.zip", **params}, content=content)

        yield post


def _installed(tmp_path) -> dict:
    return json.loads((tmp_path / "characters" / "alice" / "manifest.json").read_text("utf-8"))


async def test_unusable_clips_are_left_out_and_reported(send, tmp_path):
    good = _wav(4.0)
    res = await send(_pack({
        "gentle": good,
        "missing": None,
        "long": _wav(14.0),
        "garbage": b"not audio" * 50,
        "copy": good,
        "happy": _wav(5.0, 2),
    }))
    assert res.status_code == 200, res.text
    assert res.json()["imported"][0]["skipped_emotions"] == ["missing", "long", "garbage", "copy"]
    assert list(_installed(tmp_path)["emotions"]) == ["gentle", "happy"]


async def test_the_default_emotion_moves_to_one_that_works(send, tmp_path):
    res = await send(_pack({"happy": _wav(5.0), "sad": None}, default="sad"))
    assert res.status_code == 200, res.text
    assert _installed(tmp_path)["default_emotion"] == "happy"


async def test_an_update_reports_what_it_left_out(send):
    """The update lands in the installed folder, whatever the archive called it."""
    assert (await send(_pack({"gentle": _wav(4.0)}))).json()["imported"][0]["skipped_emotions"] == []
    renamed = _pack({"gentle": _wav(4.0), "sad": None})
    with zipfile.ZipFile(io.BytesIO(renamed)) as src, zipfile.ZipFile(out := io.BytesIO(), "w") as dst:
        for name in src.namelist():
            dst.writestr(name.replace("alice/", "alice (1)/"), src.read(name))
    res = await send(out.getvalue(), overwrite="1")
    assert res.status_code == 200, res.text
    assert res.json()["imported"][0]["folder"] == "alice"
    assert res.json()["imported"][0]["skipped_emotions"] == ["sad"]


async def test_a_package_with_no_usable_clip_is_refused_with_who_can_fix_it(send, tmp_path):
    res = await send(_pack({"gentle": None, "sad": _wav(1.0)}))
    assert res.status_code == 422
    detail = res.json()["detail"]
    assert "gentle" in detail and "sad" in detail and "发给对方修改" in detail
    assert not (tmp_path / "characters" / "alice").exists()


async def test_a_clip_path_leaving_the_package_still_refuses_it(send, tmp_path):
    res = await send(_pack({"gentle": _wav(4.0), "sad": None}, audio={"sad": "../../secret.wav"}))
    assert res.status_code == 422
    assert "安全错误" in res.json()["detail"]
    assert not (tmp_path / "characters" / "alice").exists()
