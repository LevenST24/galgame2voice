"""Starting the app from its settings, shutting it down, and serving its page, sounds and music."""

import asyncio
from contextlib import closing
import logging
import os
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI, HTTPException
from fastapi.responses import Response, StreamingResponse
from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice import config, main
from galgame2voice.config import Settings, get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import SettingsUpdate
from galgame2voice.database.session import get_db
from galgame2voice.main import SelectiveGZipMiddleware, create_app
from galgame2voice.routers import chat, common, music
from galgame2voice.services import voice_manager
from galgame2voice.services.gpt_sovits_client import get_gpt_sovits_client
from galgame2voice.services.metrics_collector import MetricsCollector
from galgame2voice.services.voice_manager import InsufficientMemoryError
from galgame2voice.services.voice_state import ActiveVoicePersistenceError, VoiceProfileRemoved

PAGE = "http://127.0.0.1:8080"
FOREVER, PRIVATE = "public, max-age=31536000, immutable", "private, max-age=0"
NEVER = "no-cache, no-store, must-revalidate"


def serve(app=None):
    return AsyncClient(transport=ASGITransport(app=app or create_app()), base_url=PAGE)


@pytest.fixture
def install(tmp_path, monkeypatch):
    for name in ("PORT", "GALGAME_PORT", "HOST", "GALGAME2VOICE_PORT", "GALGAME2VOICE_PROJECT_ROOT"):
        monkeypatch.delenv(name, raising=False)
    root, elsewhere = tmp_path / "程序", tmp_path / "elsewhere"
    for folder in (root, elsewhere):
        folder.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setattr(config, "get_install_root", lambda: root)
    get_settings.cache_clear()
    return root


@pytest.mark.parametrize("name,encoding", [
    (".env", "utf-8"), (".env", "utf-8-sig"), (".env", "utf-16"), (".env", "gbk"), (".env.txt", "utf-16")])
def test_env_file_in_the_program_folder_is_read_however_it_was_saved(install, tmp_path, name, encoding):
    (tmp_path / "elsewhere" / ".env").write_bytes("# 其他项目\r\nPORT=19999\r\n".encode(encoding))
    assert Settings().port == 8080
    (install / name).write_bytes("# 端口\r\nGALGAME2VOICE_PORT=9998\r\nHOST=\r\n".encode(encoding))
    assert (Settings().port, Settings().host, Settings(_env_file=None).port) == (9998, "127.0.0.1", 8080)


@pytest.mark.parametrize("name,value,shown,reason", [
    ("GALGAME2VOICE_PORT", "abc", "GALGAME2VOICE_PORT", "整数"),
    ("DEBUG", "maybe", "GALGAME2VOICE_DEBUG / DEBUG", "true 或 false"),
    ("GALGAME2VOICE_CORS_ORIGINS", "[http://localhost", "CORS_ORIGINS", "无法解析列表"),
])
def test_bad_setting_stops_the_start_and_names_it_in_chinese(install, monkeypatch, name, value, shown, reason):
    monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit) as stopped:
        config.require_settings()
    assert all(part in str(stopped.value) for part in ("无法启动", shown, value, reason, ".env"))


def test_bad_setting_is_shown_without_a_traceback(tmp_path):
    env = {**os.environ, "GALGAME2VOICE_PORT": "abc", "PYTHONIOENCODING": "utf-8"}
    ended = subprocess.run([sys.executable, "-c", "import galgame2voice.main"], cwd=tmp_path, env=env, timeout=120,
                           capture_output=True, text=True, encoding="utf-8")
    assert ended.returncode == 1 and "GALGAME2VOICE_PORT" in ended.stderr and "Traceback" not in ended.stderr


async def test_app_starts_saves_and_leaves_an_unlocked_database(tmp_path, monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("GALGAME2VOICE_LOG_TO_FILE", "0")
    get_settings.cache_clear()
    (tmp_path / "characters").write_text("", encoding="utf-8")  # a read-only install cannot have this folder
    warm_up = MagicMock()
    monkeypatch.setattr(voice_manager.VoiceManager, "schedule_profile_warmup", warm_up)
    database, finished = get_settings().db_path, []

    async def reply():
        await asyncio.sleep(0)
        finished.append(True)

    app = create_app()
    for engine in ("http://127.0.0.1:9880", "http://127.0.0.1:9881"):
        with pytest.raises(RuntimeError, match="serving failed"):
            async with app.router.lifespan_context(app):
                assert get_gpt_sovits_client().base_url == engine
                async with get_db(database) as conn:
                    await crud.get_or_create_session(conn, "s_1")
                    await crud.update_settings(conn, SettingsUpdate(gpt_sovits_url="http://127.0.0.1:9881"))
                    assert [voice.name for voice in await crud.list_voice_profiles(conn)] == ["澄川 栞"]
                    token = (await crud.get_settings_raw(conn)).console_token
                assert (get_settings().data_dir / ".console_token").read_text(encoding="utf-8").strip() == token != ""
                chat.get_chat_service()._bg_tasks.add(asyncio.create_task(reply()))
                raise RuntimeError("serving failed")
        with closing(sqlite3.connect(database, timeout=1)) as conn:
            conn.execute("BEGIN EXCLUSIVE")
            assert conn.execute("SELECT id FROM sessions").fetchall() == [("s_1",)]
            conn.commit()
            assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
    assert finished == [True, True] and warm_up.call_count == 2


async def test_token_file_is_written_again_and_an_own_token_is_pointed_to(monkeypatch, caplog):
    token_file = get_settings().data_dir / ".console_token"
    token_file.write_text(" \n", encoding="utf-8")
    async with get_db() as conn:
        saved = (await crud.get_settings_raw(conn)).console_token
    with caplog.at_level(logging.INFO, logger="galgame2voice"):
        await main._announce_console_token(get_settings())
        assert "访问令牌" not in caplog.text  # it is turned off
        monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
        await main._announce_console_token(get_settings())
        assert token_file.read_text(encoding="utf-8") == saved
        assert f"用记事本打开 {token_file}" in caplog.text and saved not in caplog.text
        caplog.clear()
        monkeypatch.setenv("GALGAME2VOICE_CONSOLE_TOKEN", "my-own-token")
        await main._announce_console_token(get_settings())
    assert "GALGAME2VOICE_CONSOLE_TOKEN" in caplog.text and "my-own" not in caplog.text


def test_opening_to_the_network_without_a_token_is_refused_with_the_fix(monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_HOST", "0.0.0.0")
    get_settings.cache_clear()
    with pytest.raises(RuntimeError, match="无法监听 0.0.0.0") as refused:
        main._init_logging_and_safety(get_settings())
    assert "GALGAME2VOICE_AUTH_DISABLED=0" in str(refused.value) and "data/.console_token" in str(refused.value)


async def test_page_is_checked_each_time_and_its_parts_are_cached():
    async with serve() as client:
        page = await client.get("/", headers={"Accept-Encoding": "gzip"})
        assert "img-src 'self' data: blob:" in page.text and "fonts.googleapis.com" not in page.text
        asset = page.text.partition('/static/assets/')[2].partition('"')[0]
        raw = (get_settings().static_dir / "assets" / asset).read_bytes()
        script = await client.get(f"/static/assets/{asset}", headers={"Accept-Encoding": "gzip"})
        assert (script.headers["content-encoding"], script.content) == ("gzip", raw)
        paths = ("", "static/assets/%2e%2e/index.html", f"static/assets/{asset}", "static/assets/gone.js",
                 "static/demo/script.json")
        assert [(await client.get(f"/{path}")).headers["cache-control"] for path in paths] == [
            "no-cache", "no-cache", FOREVER, NEVER, "public, max-age=3600"]
        moved = await client.get("/settings.html?tab=voice")
        assert (moved.status_code, moved.headers["location"]) == (307, "/?settings=1&tab=voice")


async def test_page_can_be_installed_as_an_app_with_its_icons():
    async with serve() as client:
        page = (await client.get("/")).text
        manifest = (await client.get(page.partition('rel="manifest" href="')[2].partition('"')[0])).json()
        assert (manifest["start_url"], manifest["scope"], manifest["display"]) == ("/", "/", "standalone")
        icons = {icon["src"]: icon["sizes"] for icon in manifest["icons"]}
        icons[page.partition('rel="apple-touch-icon" href="')[2].partition('"')[0]] = "180x180"
        for src, sizes in icons.items():
            picture = (await client.get(src)).content
            assert picture.startswith(b"\x89PNG")
            assert "x".join(str(int.from_bytes(picture[at:at + 4], "big")) for at in (16, 20)) == sizes


@pytest.mark.parametrize("privacy", [False, True])
async def test_sounds_are_sent_unchanged_and_kept_only_outside_privacy_mode(monkeypatch, privacy):
    monkeypatch.setattr(get_settings(), "privacy_mode", privacy)
    sound = b"RIFF" + b"\x00\x7f\x12\x34" * 2048
    async with serve() as client:
        for path in ("cache/a.WAV", "mic.wav", "cache_other/b.wav"):
            file = get_settings().audio_dir / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(sound)
        for path, method, extra, status, body, cache in (
            ("cache/a.WAV", "GET", {}, 200, sound, FOREVER), ("cache/a.WAV", "HEAD", {}, 200, b"", FOREVER),
            ("cache/a.WAV", "GET", {"Range": "bytes=2-2049"}, 206, sound[2:2050], FOREVER),
            ("cache/a.WAV", "GET", {"Range": "bytes=99999-"}, 416, None, NEVER),
            ("cache/%2e%2e/mic.wav", "GET", {}, 200, sound, PRIVATE), ("mic.wav", "GET", {}, 200, sound, PRIVATE),
            ("cache_other/b.wav", "GET", {}, 200, sound, PRIVATE), ("cache/gone.wav", "GET", {}, 404, None, NEVER),
        ):
            answer = await client.request(method, f"/audio/{path}", headers={"Accept-Encoding": "gzip", **extra})
            assert (answer.status_code, answer.headers.get("content-encoding")) == (status, None), (path, extra)
            assert body is None or (answer.content, answer.headers["accept-ranges"]) == (body, "bytes"), (path, extra)
            assert answer.headers["cache-control"] == (NEVER if privacy else cache), (path, extra)
        assert "cache-control" not in (await client.post("/audio/cache/a.WAV")).headers
        assert (await client.get("/audio/%2e%2e/.runtime-data/galgame2voice.db")).status_code == 404


async def test_only_large_text_is_compressed():
    app = FastAPI()
    app.add_middleware(SelectiveGZipMiddleware, minimum_size=1024, compresslevel=5)

    @app.get("/{kind:path}")
    async def answer(kind: str, size: int = 2000):
        parts = [b"x" * size, b"end"]
        if kind == "text/plain":
            return StreamingResponse(iter(parts), media_type=kind)
        return Response(b"".join(parts), media_type=kind)

    async with serve(app) as client:
        for path, accept, compressed in (
            ("/application/json", "gzip, br", True), ("/image/svg+xml", "br, x-gzip;q=0.5", True),
            ("/text/plain", "gzip", True), ("/text/plain", "", False), ("/text/html?size=200000", "gzip", True),
            ("/text/html?size=1000", "gzip", False), ("/text/html", "gzip;q=0", False), ("/image/png", "gzip", False),
            ("/audio/x-wav", "gzip", False), ("/text/event-stream", "gzip", False),
            ("/api/media/portrait/1.txt", "gzip", False), ("/api/characters/1/portrait/file/a.txt", "gzip", False),
        ):
            got = await client.get(path, headers={"Accept-Encoding": accept})
            assert (got.headers.get("content-encoding") == "gzip") is compressed, (path, accept)
            assert got.content == b"x" * int(path.partition("=")[2] or 2000) + b"end", path


async def test_music_is_added_listed_played_in_parts_and_removed(monkeypatch):
    async with serve() as client:
        folder = get_settings().audio_dir / "music"
        assert (await client.get("/api/music")).json() == {"tracks": []}
        for name, body, status in (("a.exe", b"x", 415), ("a.mp3", b"", 400)):
            assert (await client.put(f"/api/music/{name}", content=body)).status_code == status
        assert (await client.put("/api/music/夜の 海.MP3", content=b"0123456789")).json() == {"name": "夜の 海.mp3"}
        monkeypatch.setattr(music, "MAX_TRACK_BYTES", 5)
        assert (await client.put("/api/music/夜の 海.mp3", content=b"123456")).status_code == 413
        (folder / "说明.txt").write_text("不是音乐", encoding="utf-8")
        [track] = (await client.get("/api/music")).json()["tracks"]
        part = await client.get(track["url"], headers={"Range": "bytes=2-4"})
        assert (track["title"], part.status_code, part.content) == ("夜の 海", 206, b"234")
        for name in ("说明.txt", track["name"]):
            assert (await client.delete(f"/api/music/{name}")).status_code == 200
        assert [file.name for file in folder.iterdir()] == ["说明.txt"]
    names = {"../../x.mp3": "_.._x.mp3", 'a<b>:"c".ogg': "a_b___c_.ogg", "CON.mp3": "_CON.mp3", " . .mp3": "音乐.mp3",
             "长" * 300 + ".flac": "长" * 66 + ".flac"}
    assert {name: music._safe_name(name) for name in names} == names


async def test_usage_is_estimated_priced_and_never_breaks_a_chat():
    usage = MetricsCollector(db_path=get_settings().data_dir)  # a folder: nothing can be saved there
    prices = {("DeepSeek ", "deepseek-chat"): (0.42, 3.024), ("new", "x"): (0.75, 5.4), ("custom", "local"): (0, 0)}
    assert {key: usage.calculate_cost(*key, 1_000_000, 1_000_000) for key in prices} == prices
    unique = "".join(chr(0x4E00 + i) for i in range(256)) * 9
    texts = {"": 0, " \n": 1, "hello wo": 3, "こんにちは世界": 8, "あ" * 2500: 2751, unique: 2535, "㐀カ": 3}
    assert {text: usage.estimate_tokens(text) for text in texts} == texts
    assert (await usage.record_metric(ttft_ms=123.456))["ttft_ms"] == 123.5


async def test_the_dashboard_shows_how_much_was_chatted_and_how_fast_replies_began(temp_db_path, monkeypatch):
    async def summary(minutes=0):
        async with get_db(temp_db_path) as conn:
            return await crud.summarize_token_metrics(conn, minutes)

    assert await summary() == {
        "replies_today": 0, "replies_30_days": 0, "tokens_30_days": 0, "tokens_reported": False,
        "cached_tokens_30_days": None, "first_text_ms": None, "first_voice_ms": None}
    usage = MetricsCollector(db_path=temp_db_path)
    # The second waited for the voice model to load, the fourth had no voice, the fifth took it from the cache.
    for text, voice, made in ((900, 2000, 1), (1000, 45000, 2), (1100, 2200, 1), (1000, 0, 0), (1000, 30, 0)):
        await usage.record_metric(prompt_tokens=900, completion_tokens=100, ttft_ms=text, tts_first_chunk_ms=voice, tts_generated_chunks=made)
    async with get_db(temp_db_path) as conn:
        await conn.execute("UPDATE token_usage_metrics SET timestamp = datetime('now', '-2 days') WHERE id = 1")
        await conn.execute("UPDATE token_usage_metrics SET timestamp = datetime('now', '-31 days') WHERE id = 5")
        await conn.commit()
    assert await summary(480) == {
        "replies_today": 3, "replies_30_days": 4, "tokens_30_days": 4000, "tokens_reported": False,
        "cached_tokens_30_days": None, "first_text_ms": 1000, "first_voice_ms": 2200}
    async with get_db(temp_db_path) as conn:
        await conn.execute("DELETE FROM token_usage_metrics")
        await conn.commit()
    for cached in (700, None):
        await usage.record_metric(prompt_tokens=900, completion_tokens=100, usage_reported=True, cached_tokens=cached)
    told = await summary()
    assert (told["tokens_30_days"], told["tokens_reported"], told["cached_tokens_30_days"]) == (2000, True, 700)


@pytest.mark.parametrize("outcome,status,hint", [
    (VoiceProfileRemoved(3), 404, "重新选择音色"), (InsufficientMemoryError("内存不足"), 503, "内存不足"),
    (ActiveVoicePersistenceError(3), 500, "voice_profile_id"), (False, 502, "语音模型尚未加载"),
])
async def test_failed_voice_switch_tells_the_player_what_to_do(outcome, status, hint):
    manager = SimpleNamespace(switch_profile=AsyncMock(side_effect=[outcome]))
    with pytest.raises(HTTPException) as raised:
        await common.switch_voice_profile_or_raise(manager, {})
    assert raised.value.status_code == status and hint in str(raised.value.detail)
