"""Unit tests for galgame2voice.routers.config."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from galgame2voice.database.models import SettingsUpdate
from galgame2voice.routers import config as config_router


class TestDescribeSettingsError:
    def test_validation_error_variants(self) -> None:
        # greater_than_equal
        with pytest.raises(ValidationError) as exc_ge:
            SettingsUpdate(speed_factor=-1.0)
        assert "语速" in config_router._describe_settings_error(exc_ge.value)
        assert "不能小于" in config_router._describe_settings_error(exc_ge.value)

        # less_than_equal
        with pytest.raises(ValidationError) as exc_le:
            SettingsUpdate(top_p=9.9)
        assert "TopP" in config_router._describe_settings_error(exc_le.value)
        assert "不能大于" in config_router._describe_settings_error(exc_le.value)

        # int_parsing
        with pytest.raises(ValidationError) as exc_int:
            SettingsUpdate(top_k="not_an_int")  # type: ignore[arg-type]
        assert "需要填写整数" in config_router._describe_settings_error(exc_int.value)

        # float_parsing
        with pytest.raises(ValidationError) as exc_flt:
            SettingsUpdate(temperature="not_a_float")  # type: ignore[arg-type]
        assert "需要填写数字" in config_router._describe_settings_error(exc_flt.value)


class TestSyncPrecisionCache:
    def test_empty_precision_is_noop(self) -> None:
        with patch("galgame2voice.utils.precision.write_precision_cache") as mock_write:
            config_router._sync_precision_cache(None)
            config_router._sync_precision_cache("")
        mock_write.assert_not_called()

    def test_known_precision_writes_cache_and_syncs_override(self, tmp_path: Path) -> None:
        app_settings = SimpleNamespace(project_root=tmp_path)
        with (
            patch("galgame2voice.config.get_settings", return_value=app_settings),
            patch("galgame2voice.services.sovits_installation.read_sovits_directory", return_value=tmp_path / "sovits"),
            patch("galgame2voice.utils.precision.write_precision_cache") as mock_write,
            patch("galgame2voice.utils.precision.sync_runtime_precision_override") as mock_sync,
        ):
            config_router._sync_precision_cache("fp16")
        mock_write.assert_called_once_with(tmp_path, str(tmp_path / "sovits"), is_half=True, device="cuda")
        mock_sync.assert_called_once_with("fp16")

    def test_auto_precision_removes_existing_cache_file(self, tmp_path: Path) -> None:
        cache_dir = tmp_path / "data"
        cache_dir.mkdir(parents=True)
        cache_file = cache_dir / "precision.json"
        cache_file.write_text("{}", encoding="utf-8")
        app_settings = SimpleNamespace(project_root=tmp_path)

        with (
            patch("galgame2voice.config.get_settings", return_value=app_settings),
            patch("galgame2voice.services.sovits_installation.read_sovits_directory", return_value=None),
            patch("galgame2voice.utils.precision.sync_runtime_precision_override") as mock_sync,
        ):
            config_router._sync_precision_cache("auto", previous_precision="fp16")
        assert not cache_file.exists()
        mock_sync.assert_called_once_with("auto")

    def test_exception_is_non_fatal(self) -> None:
        with patch("galgame2voice.config.get_settings", side_effect=RuntimeError("boom")):
            config_router._sync_precision_cache("cpu")


class TestApplySovitsUrlUpdate:
    async def test_empty_url_returns_none(self) -> None:
        assert await config_router._apply_sovits_url_update(None) is None
        assert await config_router._apply_sovits_url_update("") is None

    async def test_remote_endpoint_stops_owned_local_engine(self, tmp_path: Path) -> None:
        endpoint = SimpleNamespace(base_url="http://192.168.1.10:9880", source="db", is_local=False)
        supervisor = MagicMock()
        app_settings = SimpleNamespace(gpt_sovits_base_url=None, project_root=tmp_path)

        with (
            patch("galgame2voice.config.get_settings", return_value=app_settings),
            patch("galgame2voice.services.sovits_endpoint.resolve_sovits_url", return_value=endpoint),
            patch("galgame2voice.services.gpt_sovits_client.reload_gpt_sovits_client_base_url", new=AsyncMock()) as mock_reload,
            patch("galgame2voice.services.engine_supervisor.get_engine_supervisor", return_value=supervisor),
        ):
            res = await config_router._apply_sovits_url_update("http://192.168.1.10:9880")

        assert res == {"base_url": "http://192.168.1.10:9880", "source": "db"}
        mock_reload.assert_awaited_once_with("http://192.168.1.10:9880")
        supervisor.stop_owned_local_engine_for_remote.assert_called_once_with(
            "http://192.168.1.10:9880", project_root=tmp_path
        )

    async def test_reload_failure_returns_none(self) -> None:
        with (
            patch("galgame2voice.config.get_settings", side_effect=RuntimeError("no settings")),
            patch(
                "galgame2voice.services.gpt_sovits_client.reload_gpt_sovits_client_base_url",
                new=AsyncMock(side_effect=RuntimeError("conn failed")),
            ),
        ):
            res = await config_router._apply_sovits_url_update("http://127.0.0.1:9880")
        assert res is None


class TestConfigEndpoints:
    def _make_client(self) -> TestClient:
        app = FastAPI()
        app.include_router(config_router.router)
        return TestClient(app)

    def test_get_config_returns_settings_and_env_precision(self) -> None:
        fake_settings = MagicMock()
        fake_settings.model_dump.return_value = {"inference_precision": "auto"}
        fake_settings.inference_precision = "auto"
        fake_conn = MagicMock()

        @asynccontextmanager
        async def fake_get_db():
            yield fake_conn

        with (
            patch.object(config_router, "get_db", fake_get_db),
            patch.object(config_router.crud, "get_settings", new=AsyncMock(return_value=fake_settings)),
            patch.object(config_router.crud, "get_active_provider", new=AsyncMock(return_value=None)),
            patch("galgame2voice.utils.precision.resolve_env_precision", return_value="fp16"),
            patch("galgame2voice.config.get_settings", return_value=SimpleNamespace(privacy_mode=True)),
        ):
            resp = self._make_client().get("/api/config")

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["settings"]["inference_precision"] == "fp16"
        assert body["active_provider"] is None
        assert body["privacy_mode"] is True

    def test_update_config_rejects_invalid_sovits_url_ssrf(self) -> None:
        fake_conn = MagicMock()

        @asynccontextmanager
        async def fake_get_db():
            yield fake_conn

        with patch.object(config_router, "get_db", fake_get_db):
            resp = self._make_client().post("/api/config", json={"gpt_sovits_url": "file:///etc/passwd"})

        assert resp.status_code == 400
        assert "语音引擎地址格式无效" in resp.json()["detail"]

    def test_update_config_rejects_validation_error_with_422(self) -> None:
        fake_conn = MagicMock()

        @asynccontextmanager
        async def fake_get_db():
            yield fake_conn

        with (
            patch.object(config_router, "get_db", fake_get_db),
            patch.object(config_router.crud, "get_settings", new=AsyncMock(return_value=SimpleNamespace(inference_precision="auto"))),
            patch.object(config_router.status, "HTTP_422_UNPROCESSABLE_CONTENT", 422, create=True),
        ):
            resp = self._make_client().post("/api/config", json={"settings": {"speed_factor": 99.0}})

        assert resp.status_code == 422
        assert "语速" in resp.json()["detail"]

    def test_update_config_success_with_sovits_url(self) -> None:
        fake_conn = MagicMock()
        updated = MagicMock()
        updated.model_dump.return_value = {"gpt_sovits_url": "http://127.0.0.1:9880"}

        @asynccontextmanager
        async def fake_get_db():
            yield fake_conn

        with (
            patch.object(config_router, "get_db", fake_get_db),
            patch.object(config_router.crud, "get_settings", new=AsyncMock(return_value=SimpleNamespace(inference_precision="auto"))),
            patch.object(config_router.crud, "update_settings", new=AsyncMock(return_value=updated)),
            patch.object(
                config_router,
                "_apply_sovits_url_update",
                new=AsyncMock(return_value={"base_url": "http://127.0.0.1:9880", "source": "db"}),
            ),
            patch.object(config_router, "_sync_precision_cache"),
        ):
            resp = self._make_client().post(
                "/api/config",
                json={"gpt_sovits_url": "http://127.0.0.1:9880", "unknown_field": "ignored"},
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "success"
        assert body["updated_count"] == 1
        assert body["effective_sovits_url"] == "http://127.0.0.1:9880"
        assert body["effective_sovits_source"] == "db"
