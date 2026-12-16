"""E2E tests for corrupt portrait/background manifests and graceful fallback."""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.main import create_app


@pytest.mark.asyncio
async def test_corrupt_portrait_and_behavior_manifests_degrade_gracefully(
    configured_voice,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Corrupt portrait.json / behavior.json in character packs must not 500 /api/characters."""
    packs_dir = tmp_path / "character_packs"
    corrupt_pack = packs_dir / "corrupt_char"
    corrupt_pack.mkdir(parents=True)

    # Corrupt JSON files
    (corrupt_pack / "portrait.json").write_text("{not valid json", encoding="utf-8")
    (corrupt_pack / "behavior.json").write_text('{"version": "bad_type"}', encoding="utf-8")
    (corrupt_pack / "manifest.json").write_text("[1, 2, 3", encoding="utf-8")

    monkeypatch.setenv("CHARACTER_PACKS_DIR", str(packs_dir))
    app = create_app()

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://127.0.0.1:8080",
    ) as client:
        chars_resp = await client.get("/api/characters")
        assert chars_resp.status_code == 200

        portrait_resp = await client.get(f"/api/characters/{configured_voice.id}/portrait")
        assert portrait_resp.status_code in (200, 404)

        behavior_resp = await client.get(f"/api/characters/{configured_voice.id}/behavior")
        assert behavior_resp.status_code in (200, 404)


@pytest.mark.asyncio
async def test_corrupt_background_manifest_degrades_gracefully(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Corrupt background manifest or truncated image must not 500 /api/backgrounds."""
    bg_dir = tmp_path / "backgrounds"
    bg_dir.mkdir(parents=True)
    (bg_dir / "manifest.json").write_text("{corrupt_json", encoding="utf-8")
    (bg_dir / "broken_bg.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00")

    monkeypatch.setenv("BACKGROUNDS_DIR", str(bg_dir))
    app = create_app()

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://127.0.0.1:8080",
    ) as client:
        resp = await client.get("/api/backgrounds")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, dict)
        assert "backgrounds" in data
