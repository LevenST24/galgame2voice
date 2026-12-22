"""PUT /api/characters/{id}/emotions: fix or add an emotion's reference clip without editing files by hand."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.services.builtin_characters import ensure_builtin_characters
from tests.helpers.audio import write_test_wav
from tests.test_character_pack_export import BASE_URL, _bootstrap_env, _rescan_and_get_id

TEXT = "こんにちは、今日もいい天気ですね。"


def _wav(path: Path, seconds: float, amplitude: int = 4000) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_test_wav(path, duration_sec=seconds, sample_rate=16000, amplitude=amplitude)
    return path.read_bytes()


def _pack(chars: Path, **emotions: dict[str, str]) -> Path:
    pack = chars / "ruri"
    _wav(pack / "refs/gentle.wav", 4.0)
    manifest = {
        "id": "ruri", "name": "琉璃", "system_prompt": "温柔。", "default_emotion": "gentle", "custom_note": "保留",
        "emotions": {"gentle": {"audio": "refs/gentle.wav", "text": TEXT, "lang": "ja", "description": "平静"}, **emotions},
    }
    (pack / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return pack


def _manifest(pack: Path) -> dict:
    return json.loads((pack / "manifest.json").read_text(encoding="utf-8"))


@pytest.fixture
async def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "env"
    root.mkdir()
    app = await _bootstrap_env(root, monkeypatch)
    pack = _pack(root / "characters")
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        yield client, pack, await _rescan_and_get_id(client, "琉璃"), tmp_path


async def _put(client: AsyncClient, cid: int, emotion: str, text: str, *, audio: bytes | None = None, name: str = "a.wav"):
    files = {"audio": (name, audio, "audio/wav")} if audio is not None else {"_": ("", b"")}
    return await client.put(
        f"/api/characters/{cid}/emotions", data={"emotion": emotion, "text": text, "lang": "ja"}, files=files
    )


async def test_an_emotion_is_added_and_can_be_used_at_once(env) -> None:
    client, pack, cid, tmp = env
    resp = await _put(client, cid, "happy", "やったー！", audio=_wav(tmp / "h.wav", 5.0))
    assert resp.status_code == 200, resp.text
    entry = _manifest(pack)["emotions"]["happy"]
    assert entry["text"] == "やったー！" and entry["lang"] == "ja"
    assert (pack / entry["audio"]).is_file()
    assert _manifest(pack)["custom_note"] == "保留"
    rows = (await client.get(f"/api/characters/{cid}/voice-audition")).json()["emotions"]
    assert [(r["emotion"], r["duration_s"]) for r in rows] == [("gentle", 4.0), ("happy", 5.0)]


async def test_replacing_the_default_clip_moves_the_profile_reference(env) -> None:
    client, pack, cid, tmp = env
    new = _wav(tmp / "n.wav", 6.0)
    resp = await _put(client, cid, "Gentle", "新しい声です。", audio=new)
    assert resp.status_code == 200, resp.text
    emotions = _manifest(pack)["emotions"]
    assert list(emotions) == ["gentle"], "the existing emotion is updated, not added again in other letters"
    assert emotions["gentle"]["description"] == "平静"
    assert (pack / emotions["gentle"]["audio"]).read_bytes() == new
    assert not (pack / "refs/gentle.wav").exists(), "the replaced clip would only make shared packs bigger"
    async with get_db() as conn:
        prof = await crud.get_voice_profile(conn, cid)
    assert prof.ref_audio_path == f"characters/ruri/{emotions['gentle']['audio']}"
    assert prof.prompt_text == "新しい声です。"


async def test_only_the_transcript_can_be_corrected(env) -> None:
    client, pack, cid, _tmp = env
    resp = await _put(client, cid, "gentle", "直した文字です。")
    assert resp.status_code == 200, resp.text
    entry = _manifest(pack)["emotions"]["gentle"]
    assert (entry["audio"], entry["text"]) == ("refs/gentle.wav", "直した文字です。")
    async with get_db() as conn:
        assert (await crud.get_voice_profile(conn, cid)).prompt_text == "直した文字です。"


async def test_a_pack_with_a_missing_clip_can_be_repaired(env) -> None:
    client, pack, cid, tmp = env
    (pack / "refs/gentle.wav").unlink()
    refused = await _put(client, cid, "gentle", TEXT)
    assert refused.status_code == 422 and "请选择一段" in refused.json()["detail"]
    fixed = await _put(client, cid, "gentle", TEXT, audio=_wav(tmp / "n.wav", 4.5))
    assert fixed.status_code == 200, fixed.text
    check = (await client.get(f"/api/characters/{cid}/check")).json()
    assert check["errors"] == 0, check


@pytest.mark.parametrize(("emotion", "text", "seconds", "name", "expected"), [
    ("happy", "やった", 1.0, "a.wav", "1.0 秒"),
    ("happy", "やった", 12.0, "a.wav", "12.0 秒"),
    ("happy", "", 5.0, "a.wav", "参考文本不能为空"),
    ("../x", "やった", 5.0, "a.wav", "路径分隔符"),
    ("happy", "やった", 5.0, "a.exe", "格式不支持"),
    ("happy", "やった", 4.0, "a.wav", "已经用在情绪「gentle」"),
])
async def test_a_clip_that_would_break_the_pack_changes_nothing(env, emotion, text, seconds, name, expected) -> None:
    client, pack, cid, tmp = env
    before = (pack / "manifest.json").read_bytes(), sorted(p.name for p in (pack / "refs").iterdir())
    resp = await _put(client, cid, emotion, text, audio=_wav(tmp / "x.wav", seconds), name=name)
    assert resp.status_code == 422, resp.text
    assert expected in resp.json()["detail"]
    assert before == ((pack / "manifest.json").read_bytes(), sorted(p.name for p in (pack / "refs").iterdir()))


async def test_a_failed_sync_puts_the_pack_back(env, monkeypatch: pytest.MonkeyPatch) -> None:
    from galgame2voice.services.character_voice_catalog import CharacterVoiceCatalog

    client, pack, cid, tmp = env
    before = _manifest(pack)
    real = CharacterVoiceCatalog.rescan_packages_unlocked
    calls = []

    async def flaky(self, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("database is locked")
        return await real(self, **kwargs)

    monkeypatch.setattr(CharacterVoiceCatalog, "rescan_packages_unlocked", flaky)
    resp = await _put(client, cid, "happy", "やった", audio=_wav(tmp / "h.wav", 5.0))
    assert resp.status_code == 500 and "已恢复原样" in resp.json()["detail"]
    assert _manifest(pack) == before
    assert [p.name for p in (pack / "refs").iterdir()] == ["gentle.wav"]
    assert len(calls) == 2


async def test_builtin_and_unknown_characters_are_refused(env) -> None:
    client, _pack_dir, _cid, tmp = env
    async with get_db() as conn:
        await ensure_builtin_characters(conn)
        builtin = next(p for p in await crud.list_voice_profiles(conn) if p.name == "澄川 栞")
    clip = _wav(tmp / "h.wav", 5.0)
    assert (await _put(client, builtin.id, "happy", "やった", audio=clip)).status_code == 422
    assert (await _put(client, 9999, "happy", "やった", audio=clip)).status_code == 404
