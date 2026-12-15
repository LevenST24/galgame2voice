"""Tests for /api/characters list and switch endpoints."""

from contextlib import closing
import sqlite3
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.main import create_app


@pytest.fixture
async def client(isolate_test_database):
    with closing(sqlite3.connect(isolate_test_database)) as conn, conn:
        conn.executemany(
            "INSERT OR IGNORE INTO voice_profiles (id, name, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text, is_default) "
            "VALUES (?, ?, ?, ?, ?, 'テスト', ?);",
            [(1, "default_char", "default.ckpt", "default.pth", "default.wav", 1),
             (2, "alt_char", "alt.ckpt", "alt.pth", "alt.wav", 0)],
        )
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as c:
        yield c


async def test_list_characters_with_affection(client):
    res = await client.get("/api/characters?user_id=char_test_user")
    assert res.status_code == 200
    data = res.json()
    assert "characters" in data
    assert len(data["characters"]) >= 2
    assert data["active_character_id"] is not None
    char1 = next(c for c in data["characters"] if c["id"] == 1)
    assert char1["name"] == "default_char"
    assert char1["affection"] is not None
    assert char1["affection"]["affection_score"] == 0


async def test_character_switch_404_precedence_and_switch(client):
    assert (await client.post("/api/characters/switch", json={"character_id": 9999})).status_code == 404
    assert (await client.post("/api/characters/switch", json={})).status_code == 400
    with patch("galgame2voice.services.voice_manager.VoiceManager.switch_profile", new_callable=AsyncMock) as mock_switch:
        mock_switch.return_value = True
        res_switch = await client.post("/api/characters/switch", json={"character_id": 2, "force": True})
        assert res_switch.status_code == 200
        assert res_switch.json()["status"] == "switched"
        assert res_switch.json()["character_id"] == 2


async def test_export_ticket_and_media_download(client, tmp_path):
    res_404 = await client.post("/api/characters/9999/export-ticket")
    assert res_404.status_code == 404

    res_ticket = await client.post("/api/characters/1/export-ticket?include_assets=false")
    assert res_ticket.status_code == 200
    body = res_ticket.json()
    assert "ticket" in body
    assert body["url"] == f"/api/media/characters/1/export?ticket={body['ticket']}"

    # Invalid ticket or character mismatch -> 403
    assert (await client.get("/api/media/characters/1/export?ticket=bad.sig")).status_code == 403
    assert (await client.get(f"/api/media/characters/2/export?ticket={body['ticket']}")).status_code == 403

    # Valid ticket -> streams zip with Content-Disposition
    zip_path = tmp_path / "export.zip"
    zip_path.write_bytes(b"PK\x03\x04dummyzip")
    fake_exported = type(
        "Exported",
        (),
        {
            "fileobj": open(zip_path, "rb"),
            "download_filename": "default_char.zip",
            "ascii_filename": "default_char.zip",
            "size_bytes": zip_path.stat().st_size,
        },
    )()
    with patch(
        "galgame2voice.routers.character_export_tickets.export_character_package",
        new_callable=AsyncMock,
        return_value=fake_exported,
    ) as mock_export:
        res_dl = await client.get(body["url"])
        assert res_dl.status_code == 200
        assert res_dl.headers["content-type"] == "application/zip"
        assert "attachment;" in res_dl.headers["content-disposition"]
        assert res_dl.content == b"PK\x03\x04dummyzip"
        mock_export.assert_awaited_once_with(1, include_assets=False)
