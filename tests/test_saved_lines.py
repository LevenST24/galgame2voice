"""Starred lines keep their text and voice after the voice cache and the chat are gone."""

import json
from types import SimpleNamespace

import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db
from galgame2voice.routers import saved_lines as router
from galgame2voice.services import saved_lines
from galgame2voice.services.audio_cleaner import _scan_and_clean
from tests.companion_support import browser
from tests.helpers.audio import write_test_wav


def _line(index: int, zh: str, *files: str) -> dict:
    chunks = [{"index": i, "audio_url": f"/audio/{file}"} for i, file in enumerate(files)]
    return {"index": index, "zh": zh, "ja": f"{zh}ja", "emotion": "happy", "act": {},
            "audio": {"status": "ready" if files else "pending", "voice_name": "栞", "chunks": chunks}}


@pytest.fixture
async def stars(temp_db_path, tmp_path, monkeypatch):
    monkeypatch.setattr(router, "get_settings", lambda: SimpleNamespace(audio_dir=tmp_path / "audio"))
    monkeypatch.setattr(router, "get_database_path", lambda: temp_db_path)
    async with browser(router.router) as http:
        async def spoken(message, *lines):
            async with get_db(temp_db_path) as conn:
                await conn.execute("UPDATE messages SET lines_json = ? WHERE id = ?", (json.dumps(lines), message))
                await conn.commit()

        async def said(*lines, **fields):
            async with get_db(temp_db_path) as conn:
                await crud.get_or_create_session(conn, "s")
                saved = await crud.add_message(
                    conn, MessageCreate(session_id="s", role="assistant", content_chinese="整段", **fields))
                await conn.commit()
            if lines:
                await spoken(saved.id, *lines)
            return saved.id

        async def listed():
            return (await http.get("/api/saved-lines")).json()["lines"]

        http.audio, http.db = tmp_path / "audio", temp_db_path
        http.spoken, http.said, http.listed = spoken, said, listed
        http.star = lambda message, line: http.put(f"/api/saved-lines/{message}/{line}")
        http.voice = lambda line: http.audio / line["audio_url"].removeprefix("/audio/")
        http.wav = lambda name, seconds: write_test_wav(http.audio / name, duration_sec=seconds)
        yield http


async def test_the_voice_outlives_the_cache_and_the_chat(stars):
    stars.wav("cache/a.wav", 0.2)
    stars.wav("cache/b.wav", 0.1)
    message = await stars.said(_line(0, "早安"), _line(1, "一起走吧", "cache/a.wav", "cache/b.wav"))
    assert (await stars.star(message, 1)).status_code == 200
    _scan_and_clean(stars.audio, set(), 1e12, 1e12)
    assert not (stars.audio / "cache/a.wav").exists()
    async with get_db(stars.db) as conn:
        await crud.delete_session(conn, "s")
    [line] = await stars.listed()
    assert (line["zh"], line["ja"], line["character_name"], line["session_id"]) == ("一起走吧", "一起走吧ja", "栞", None)
    kept = stars.voice(line)
    assert kept.stat().st_size >= 0.3 * 32000, "both parts of the voice are kept"
    assert (await stars.delete(f"/api/saved-lines/{message}/1")).status_code == 200
    assert await stars.listed() == [] and not kept.exists()


async def test_the_kept_voice_follows_a_later_or_new_reading(stars):
    message = await stars.said(_line(0, "早安"))
    await stars.star(message, 0)
    assert (await stars.listed())[0]["audio_url"] is None, "starred before its voice was ready"
    stars.wav("cache/a.wav", 0.1)
    await stars.spoken(message, _line(0, "早安", "cache/a.wav"))
    before = stars.voice((await stars.listed())[0])
    assert before.is_file()
    repaired = stars.wav("repair_1.wav", 0.2)
    await stars.spoken(message, _line(0, "早安", "repair_1.wav"))
    async with get_db(stars.db) as conn:
        await saved_lines.refresh_saved_voice(conn, stars.audio, message, 0)
        await saved_lines.refresh_saved_voice(conn, stars.audio, message, 5)
    [line] = await stars.listed()
    assert not before.exists() and stars.voice(line).read_bytes() == repaired.read_bytes()
    # Starring again once the voice has expired keeps the copy.
    repaired.unlink()
    await stars.star(message, 0)
    assert await stars.listed() == [line] and stars.voice(line).is_file()


async def test_an_old_reply_is_starred_as_a_whole(stars):
    stars.wav("full_1.wav", 0.1)
    message = await stars.said(content_japanese="ぜんぶ", audio_url="/audio/full_1.wav")
    assert (await stars.star(message, 0)).status_code == 404
    assert (await stars.star(message, -1)).status_code == 200
    [line] = await stars.listed()
    assert (line["line_index"], line["zh"], line["session_id"]) == (-1, "整段", "s") and stars.voice(line).is_file()


async def test_only_lines_in_the_chat_and_files_in_the_audio_folder(stars):
    stars.wav("../secret.wav", 0.1)
    message = await stars.said(_line(0, "早安", "../secret.wav"))
    await stars.star(message, 0)
    assert [line["audio_url"] for line in await stars.listed()] == [None]
    gone = await stars.star(message, 7)
    assert (gone.status_code, gone.json()["detail"]) == (404, "这句台词已经不在聊天记录里，没有收藏。")
    assert (await stars.star(999, 0)).status_code == 404
