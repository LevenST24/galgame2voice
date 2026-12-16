"""E2E tests for backgrounds, system, and common router helpers."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from galgame2voice import __version__
from galgame2voice.routers import backgrounds, common, system
from galgame2voice.services.voice_manager import InsufficientMemoryError
from galgame2voice.services.voice_state import (
    ActiveVoicePersistenceError,
    VoiceProfileRemoved,
)


def _create_app() -> FastAPI:
    app = FastAPI()
    app.include_router(backgrounds.router)
    app.include_router(backgrounds.media_router)
    app.include_router(system.router)
    return app


def _make_background_pack(
    backgrounds_dir: Path,
    work: str = "demo_work",
    bg_id: str = "classroom",
    ext: str = ".png",
) -> Path:
    pack_dir = backgrounds_dir / work
    pack_dir.mkdir(parents=True, exist_ok=True)
    img_path = pack_dir / f"{bg_id}{ext}"
    img_path.write_bytes(b"\x89PNG\r\n\x1a\nfake-png-data")
    manifest = {
        "version": 1,
        "work": work,
        "name": "Demo Work",
        "default": f"{work}/{bg_id}",
        "backgrounds": [
            {
                "id": bg_id,
                "name": "Classroom",
                "variants": {"day": f"{bg_id}{ext}"},
            }
        ],
    }
    (pack_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return img_path


class TestBackgroundsRouterE2E:
    def test_list_and_fetch_signed_background(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        bg_dir = tmp_path / "backgrounds"
        char_dir = tmp_path / "characters"
        bg_dir.mkdir()
        char_dir.mkdir()
        _make_background_pack(bg_dir, work="demo_work", bg_id="classroom", ext=".png")

        fake_settings = SimpleNamespace(backgrounds_dir=bg_dir, characters_dir=char_dir)
        monkeypatch.setattr(backgrounds, "get_settings", lambda: fake_settings)

        client = TestClient(_create_app())
        list_resp = client.get("/api/backgrounds")
        assert list_resp.status_code == 200
        payload = list_resp.json()
        assert len(payload["works"]) == 1
        assert payload["works"][0]["id"] == "demo_work"
        assert len(payload["backgrounds"]) == 1
        bg_item = payload["backgrounds"][0]
        assert bg_item["id"] == "classroom"
        signed_url = bg_item["variants"]["day"]
        assert signed_url.startswith("/api/media/background/demo_work/classroom/day?")

        media_resp = client.get(signed_url)
        assert media_resp.status_code == 200
        assert media_resp.headers["content-type"].startswith("image/png")
        assert "private, max-age=" in media_resp.headers["cache-control"]
        assert media_resp.content == b"\x89PNG\r\n\x1a\nfake-png-data"

    def test_media_background_rejects_invalid_signature_and_traversal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bg_dir = tmp_path / "backgrounds"
        char_dir = tmp_path / "characters"
        bg_dir.mkdir()
        char_dir.mkdir()
        _make_background_pack(bg_dir)

        fake_settings = SimpleNamespace(backgrounds_dir=bg_dir, characters_dir=char_dir)
        monkeypatch.setattr(backgrounds, "get_settings", lambda: fake_settings)

        client = TestClient(_create_app())

        # Missing / invalid signature -> 403
        resp_no_sig = client.get("/api/media/background/demo_work/classroom/day")
        assert resp_no_sig.status_code == 403

        resp_bad_sig = client.get(
            "/api/media/background/demo_work/classroom/day?exp=9999999999&sig=bad"
        )
        assert resp_bad_sig.status_code == 403

        # Invalid work / bg_id / variant -> 404
        resp_bad_work = client.get(
            "/api/media/background/..secret/classroom/day?exp=9999999999&sig=abc"
        )
        assert resp_bad_work.status_code == 404

        resp_bad_variant = client.get(
            "/api/media/background/demo_work/classroom/invalid_variant?exp=9999999999&sig=abc"
        )
        assert resp_bad_variant.status_code == 404


class TestSystemRouterE2E:
    def test_version_local_only_schema_and_no_secrets(self) -> None:
        client = TestClient(_create_app())
        resp = client.get("/api/system/version")
        assert resp.status_code == 200
        data = resp.json()
        assert data["current_version"] == __version__
        assert data["current_branch"] in ("source", "portable")
        assert data["remote_url"] == system.GITHUB_RELEASES_URL
        assert data["release_url"] == system.GITHUB_RELEASES_URL
        assert data["latest_version"] is None
        assert data["has_update"] is False
        assert data["error"] is None
        serialized = json.dumps(data).lower()
        assert "token" not in serialized
        assert "secret" not in serialized
        assert "api_key" not in serialized

    def test_version_remote_success_and_untrusted_url_sanitized(self) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "tag_name": "v99.1.2",
            "html_url": "https://evil.example.com/phish",
            "published_at": "2026-01-01T00:00:00Z",
        }
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_cm = AsyncMock()
        mock_cm.__aenter__ = AsyncMock(return_value=mock_client)
        mock_cm.__aexit__ = AsyncMock(return_value=False)

        with patch.object(system, "create_async_client", return_value=mock_cm):
            client = TestClient(_create_app())
            resp = client.get("/api/system/version?check_remote=true")

        assert resp.status_code == 200
        data = resp.json()
        assert data["latest_version"] == "99.1.2"
        assert data["has_update"] is True
        assert data["release_url"] == system.GITHUB_RELEASES_URL
        assert data["error"] is None

    def test_version_remote_network_error_and_rate_limit(self) -> None:
        mock_client_err = AsyncMock()
        mock_client_err.get = AsyncMock(side_effect=httpx.ConnectError("secret-internal-host"))
        mock_cm_err = AsyncMock()
        mock_cm_err.__aenter__ = AsyncMock(return_value=mock_client_err)
        mock_cm_err.__aexit__ = AsyncMock(return_value=False)

        with patch.object(system, "create_async_client", return_value=mock_cm_err):
            client = TestClient(_create_app())
            resp = client.get("/api/system/version?check_remote=true")

        assert resp.status_code == 200
        data = resp.json()
        assert data["error"] is not None
        assert "secret-internal-host" not in data["error"]

        mock_resp_429 = MagicMock()
        mock_resp_429.status_code = 429
        mock_client_429 = AsyncMock()
        mock_client_429.get = AsyncMock(return_value=mock_resp_429)
        mock_cm_429 = AsyncMock()
        mock_cm_429.__aenter__ = AsyncMock(return_value=mock_client_429)
        mock_cm_429.__aexit__ = AsyncMock(return_value=False)

        with patch.object(system, "create_async_client", return_value=mock_cm_429):
            resp_429 = client.get("/api/system/version?check_remote=true")
        assert resp_429.status_code == 200
        assert resp_429.json()["error"] is not None


class TestCommonHelpers:
    def test_validate_positive_profile_id_and_user_id(self) -> None:
        assert common.validate_positive_profile_id(1) == 1
        assert common.validate_user_id("  alice  ") == "alice"
        with pytest.raises((HTTPException, AttributeError)):
            common.validate_positive_profile_id(0)
        with pytest.raises((HTTPException, AttributeError)):
            common.validate_user_id("   ")

    async def test_persist_and_switch_voice_profile_error_mapping(self) -> None:
        err = ActiveVoicePersistenceError(7)
        with patch.object(common, "persist_active_voice_profile", AsyncMock(side_effect=err)):
            with pytest.raises(HTTPException) as exc:
                await common.persist_active_voice_profile_or_raise(7)
            assert exc.value.status_code == 500
            assert exc.value.detail["voice_profile_id"] == 7

        manager = MagicMock()
        profile = MagicMock()

        manager.switch_profile = AsyncMock(side_effect=VoiceProfileRemoved("gone"))
        with pytest.raises(HTTPException) as exc_404:
            await common.switch_voice_profile_or_raise(manager, profile)
        assert exc_404.value.status_code == 404

        manager.switch_profile = AsyncMock(side_effect=InsufficientMemoryError("oom"))
        with pytest.raises(HTTPException) as exc_503:
            await common.switch_voice_profile_or_raise(manager, profile)
        assert exc_503.value.status_code == 503
