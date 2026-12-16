"""E2E tests for metrics router and voice_profiles CRUD lifecycle."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiosqlite
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from galgame2voice.database.crud_modules import voice_profiles as vp_crud
from galgame2voice.database.models import VoiceProfileCreate, VoiceProfileUpdate
from galgame2voice.routers import metrics


def _create_metrics_app() -> FastAPI:
    app = FastAPI()
    app.include_router(metrics.router)
    return app


async def _init_test_db(db_path: Path) -> aiosqlite.Connection:
    conn = await aiosqlite.connect(db_path)
    await conn.executescript(
        """
        CREATE TABLE voice_profiles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            description TEXT DEFAULT '',
            gpt_weights_path TEXT DEFAULT '',
            sovits_weights_path TEXT DEFAULT '',
            ref_audio_path TEXT DEFAULT '',
            prompt_text TEXT DEFAULT '',
            prompt_lang TEXT DEFAULT 'zh',
            text_lang TEXT DEFAULT 'zh',
            system_prompt TEXT DEFAULT '',
            is_default INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE settings (
            id INTEGER PRIMARY KEY,
            active_voice_profile_id INTEGER,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO settings (id, active_voice_profile_id) VALUES (1, NULL);
        CREATE TABLE sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            voice_profile_id INTEGER,
            settings_json TEXT
        );
        """
    )
    await conn.commit()
    return conn


class TestMetricsRouterE2E:
    def test_cache_stats_and_clear_endpoints(self) -> None:
        mock_mgr = MagicMock()
        mock_mgr.get_stats = AsyncMock(
            return_value={
                "total_files": 5,
                "total_size_bytes": 2048,
                "total_size_mb": 0.0,
                "total_hits": 8,
                "total_misses": 2,
                "hit_rate_percent": 80.0,
            }
        )
        mock_mgr.clear = AsyncMock(return_value=(5, 0.01))

        with patch.object(metrics, "get_tts_cache_manager", return_value=mock_mgr):
            client = TestClient(_create_metrics_app())
            stats_resp = client.get("/api/cache/stats")
            assert stats_resp.status_code == 200
            stats = stats_resp.json()
            assert stats["total_files"] == 5
            assert stats["total_entries"] == 5
            assert stats["total_hits"] == 8
            assert stats["total_misses"] == 2
            assert stats["hit_rate_percent"] == 80.0

            clear_resp = client.post("/api/cache/clear")
            assert clear_resp.status_code == 200
            assert clear_resp.json() == {
                "status": "cleared",
                "deleted_files": 5,
                "freed_mb": 0.01,
            }


class TestVoiceProfilesCrudE2E:
    async def test_crud_lifecycle_and_validation(self, tmp_path: Path) -> None:
        db_path = tmp_path / "test_vp.db"
        conn = await _init_test_db(db_path)
        try:
            p1 = await vp_crud.create_voice_profile(
                conn,
                VoiceProfileCreate(
                    name="Sakura",
                    description="First",
                    gpt_weights_path="models/sakura.ckpt",
                    sovits_weights_path="models/sakura.pth",
                    is_default=True,
                ),
            )
            p2 = await vp_crud.create_voice_profile(
                conn,
                VoiceProfileCreate(
                    name="Rin",
                    description="Second",
                    gpt_weights_path="models/rin.ckpt",
                    sovits_weights_path="models/rin.pth",
                    is_default=True,
                ),
            )
            assert p1.id != p2.id

            # Creating p2 with is_default=True should clear p1.is_default
            p1_refetched = await vp_crud.get_voice_profile(conn, p1.id)
            assert p1_refetched is not None
            assert p1_refetched.is_default is False
            assert (await vp_crud.get_voice_profile_by_name(conn, "Rin")).id == p2.id
            assert len(await vp_crud.list_voice_profiles(conn)) == 2

            # Update & validation
            updated = await vp_crud.update_voice_profile(
                conn, p1.id, VoiceProfileUpdate(description="Updated", is_default=True)
            )
            assert updated is not None
            assert updated.description == "Updated"
            assert updated.is_default is True
            assert (await vp_crud.update_voice_profile(conn, 99999, VoiceProfileUpdate(name="X"))) is None

            bad_update = MagicMock()
            bad_update.model_dump.return_value = {"nonexistent_col": "val"}
            with pytest.raises(ValueError, match="Unsupported"):
                await vp_crud.update_voice_profile(conn, p1.id, bad_update)

            # Active profile selection & fallback
            assert await vp_crud.set_active_voice_profile(conn, p2.id) is True
            active = await vp_crud.get_active_voice_profile(conn)
            assert active is not None and active.id == p2.id

            # Bind a session to p2 and delete p2
            await conn.execute(
                "INSERT INTO sessions (voice_profile_id, settings_json) VALUES (?, ?);",
                (p2.id, json.dumps({"voiceProfileId": p2.id, "advOutfit": "uniform"})),
            )
            await conn.commit()

            assert await vp_crud.delete_voice_profile(conn, p2.id) is True
            assert await vp_crud.delete_voice_profile(conn, p2.id) is False

            row = await (
                await conn.execute("SELECT voice_profile_id, settings_json FROM sessions LIMIT 1;")
            ).fetchone()
            assert row[0] is None
            sess_data = json.loads(row[1])
            assert sess_data["voiceProfileId"] is None
            assert sess_data["advOutfit"] == ""

            # Active profile falls back to p1 (is_default=True)
            fallback = await vp_crud.get_active_voice_profile(conn)
            assert fallback is not None and fallback.id == p1.id
        finally:
            await conn.close()
