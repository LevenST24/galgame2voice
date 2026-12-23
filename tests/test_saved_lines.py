"""Starred lines keep their text and voice after the voice cache and the chat are gone."""

import json
import wave

import httpx
import pytest
from fastapi import FastAPI

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db
from galgame2voice.routers import saved_lines as router
from galgame2voice.services import saved_lines
from galgame2voice.services.audio_cleaner import _scan_and_clean


def _wav(path, frames: int):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, 16000, 0, "NONE", ""))
        out.writeframes(b"\1\0" * frames)


def _line(index: int, zh: str, *files: str, status: str = "ready"):
    return {"index": index, "zh": zh, "ja": f"{zh}ja", "emotion": "happy", "act": {}, "audio": {
        "status": status, "voice_name": "栞", "chunks": [{"index": i, "audio_url": f"/audio/{f}"} for i, f in enumerate(files)]}}


@pytest.fixture
async def stars(temp_db_path, tmp_path, monkeypatch):
    class _Settings:
        audio_dir = tmp_path / "audio"

    monkeypatch.setattr(router, "get_settings", lambda: _Settings)
    monkeypatch.setattr(router, "get_database_path", lambda: temp_db_path)
    app = FastAPI()
    app.include_router(router.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as http:
        http.audio, http.db = _Settings.audio_dir, temp_db_path

        async def reply(*lines, **fields):
            async with get_db(temp_db_path) as conn:
                await crud.get_or_create_session(conn, "s")
                saved = await crud.add_message(
                    conn, MessageCreate(session_id="s", role="assistant", content_chinese="整段", **fields))
                if lines:
                    await conn.execute("UPDATE messages SET lines_json = ? WHERE id = ?",
                                       (json.dumps(lines, ensure_ascii=False), saved.id))
                await conn.commit()
            return saved.id

        async def listed():
            return (await http.get("/api/saved-lines")).json()["lines"]

        def voice(line):
            return http.audio / line["audio_url"].removeprefix("/audio/")

        http.reply, http.listed, http.voice = reply, listed, voice
        yield http


async def test_the_voice_outlives_the_cache_and_the_chat(stars):
    _wav(stars.audio / "cache/a.wav", 100)
    _wav(stars.audio / "cache/b.wav", 50)
    message = await stars.reply(_line(0, "早安"), _line(1, "一起走吧", "cache/a.wav", "cache/b.wav"))
    assert (await stars.put(f"/api/saved-lines/{message}/1")).status_code == 200
    _scan_and_clean(stars.audio, set(), 1e12, 1e12)
    assert not (stars.audio / "cache/a.wav").exists()
    async with get_db(stars.db) as conn:
        await crud.delete_session(conn, "s")
    [line] = await stars.listed()
    assert (line["zh"], line["ja"], line["character_name"], line["session_id"]) == ("一起走吧", "一起走吧ja", "栞", None)
    with wave.open(str(stars.voice(line))) as kept:
        assert kept.getnframes() >= 150
    kept_file = stars.voice(line)
    assert (await stars.delete(f"/api/saved-lines/{message}/1")).status_code == 200
    assert await stars.listed() == [] and not kept_file.exists()


async def test_a_line_starred_before_its_voice_gets_it_later(stars):
    message = await stars.reply(_line(0, "早安", status="pending"))
    await stars.put(f"/api/saved-lines/{message}/0")
    assert (await stars.listed())[0]["audio_url"] is None
    _wav(stars.audio / "cache/a.wav", 10)
    async with get_db(stars.db) as conn:
        await conn.execute("UPDATE messages SET lines_json = ?", (json.dumps([_line(0, "早安", "cache/a.wav")]),))
        await conn.commit()
    assert stars.voice((await stars.listed())[0]).is_file()


async def test_a_new_reading_replaces_the_kept_voice(stars):
    _wav(stars.audio / "cache/a.wav", 10)
    message = await stars.reply(_line(0, "早安", "cache/a.wav"))
    await stars.put(f"/api/saved-lines/{message}/0")
    before = stars.voice((await stars.listed())[0])
    _wav(stars.audio / "repair_1.wav", 99)
    async with get_db(stars.db) as conn:
        await conn.execute("UPDATE messages SET lines_json = ?", (json.dumps([_line(0, "早安", "repair_1.wav")]),))
        await conn.commit()
        await saved_lines.refresh_saved_voice(conn, stars.audio, message, 0)
        await saved_lines.refresh_saved_voice(conn, stars.audio, message, 5)
    [line] = await stars.listed()
    assert not before.exists() and stars.voice(line).read_bytes() == (stars.audio / "repair_1.wav").read_bytes()

    # Starring again once the voice has expired keeps the copy.
    (stars.audio / "repair_1.wav").unlink()
    await stars.put(f"/api/saved-lines/{message}/0")
    assert await stars.listed() == [line] and stars.voice(line).is_file()


async def test_an_old_reply_is_starred_as_a_whole(stars):
    _wav(stars.audio / "full_1.wav", 10)
    message = await stars.reply(content_japanese="ぜんぶ", audio_url="/audio/full_1.wav")
    assert (await stars.put(f"/api/saved-lines/{message}/0")).status_code == 404
    assert (await stars.put(f"/api/saved-lines/{message}/-1")).status_code == 200
    [line] = await stars.listed()
    assert (line["line_index"], line["zh"], line["session_id"]) == (-1, "整段", "s")
    assert stars.voice(line).is_file()


async def test_only_lines_in_the_chat_and_files_in_the_audio_folder(stars, tmp_path):
    _wav(tmp_path / "secret.wav", 10)
    message = await stars.reply(_line(0, "早安", "../secret.wav"))
    await stars.put(f"/api/saved-lines/{message}/0")
    assert [line["audio_url"] for line in await stars.listed()] == [None]
    gone = await stars.put(f"/api/saved-lines/{message}/7")
    assert (gone.status_code, gone.json()["detail"]) == (404, "这句台词已经不在聊天记录里，没有收藏。")
    assert (await stars.put("/api/saved-lines/999/0")).status_code == 404
