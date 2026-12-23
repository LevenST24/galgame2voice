"""The player's own background music files."""

import httpx
import pytest

from galgame2voice.config import get_settings
from galgame2voice.main import create_app
from galgame2voice.routers import music


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr(type(get_settings()), "audio_dir", property(lambda _self: tmp_path / "audio"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as http:
        http.folder = tmp_path / "audio" / "music"
        yield http


async def test_a_track_is_added_listed_played_in_parts_and_removed(client):
    assert (await client.get("/api/music")).json() == {"tracks": []}
    assert (await client.put("/api/music/夜の 海.MP3", content=b"0123456789")).json() == {"name": "夜の 海.mp3"}
    (client.folder / "说明.txt").write_text("不是音乐", encoding="utf-8")
    [track] = (await client.get("/api/music")).json()["tracks"]
    assert track["title"] == "夜の 海"
    part = await client.get(track["url"], headers={"Range": "bytes=2-4"})
    assert (part.status_code, part.content) == (206, b"234")

    assert (await client.delete("/api/music/说明.txt")).status_code == 200
    assert (client.folder / "说明.txt").exists()
    await client.delete(f"/api/music/{track['name']}")
    assert (await client.get("/api/music")).json() == {"tracks": []}


@pytest.mark.parametrize("name,status", [("a.exe", 415), ("a", 415), ("a.mp3", 400)])
async def test_a_refused_file_leaves_nothing_behind(client, name, status):
    assert (await client.put(f"/api/music/{name}", content=b"")).status_code == status
    assert not client.folder.exists() or not list(client.folder.iterdir())


async def test_a_too_large_file_is_refused_and_keeps_the_old_one(client, monkeypatch):
    await client.put("/api/music/a.mp3", content=b"old")
    monkeypatch.setattr(music, "MAX_TRACK_BYTES", 5)
    assert (await client.put("/api/music/a.mp3", content=b"123456")).status_code == 413
    assert [file.read_bytes() for file in client.folder.iterdir()] == [b"old"]


@pytest.mark.parametrize("name,safe", [
    ("../../x.mp3", "_.._x.mp3"), ('a<b>:"c".ogg', "a_b___c_.ogg"), ("CON.mp3", "_CON.mp3"), ("….wav", "….wav"),
    (" . .mp3", "音乐.mp3"), ("长" * 300 + ".flac", "长" * 66 + ".flac"),
])
def test_names_are_made_safe_for_every_system(name, safe):
    assert music._safe_name(name) == safe
