"""E2E tests for precision override precedence and SoVITS URL hot-apply / rejection."""

from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.main import create_app
from galgame2voice.services.sovits_endpoint import parse_sovits_endpoint, resolve_sovits_url
from galgame2voice.utils.precision import (
    DEVICE_CPU,
    DEVICE_CUDA,
    read_precision_cache,
    resolve_initial_device_and_half,
)


def _make_client() -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=create_app()),
        base_url="http://127.0.0.1:8080",
    )


async def test_env_precision_override_takes_precedence_in_get_config(monkeypatch):
    async with _make_client() as client:
        save = await client.post("/api/config", json={"inference_precision": "fp16"})
        assert save.status_code == 200

        monkeypatch.setenv("GPT_SOVITS_PRECISION", "fp32")
        fetched = await client.get("/api/config")
        assert fetched.status_code == 200
        assert fetched.json()["settings"]["inference_precision"] == "fp32"

        monkeypatch.setenv("GPT_SOVITS_PRECISION", "cpu")
        fetched_cpu = await client.get("/api/config")
        assert fetched_cpu.status_code == 200
        assert fetched_cpu.json()["settings"]["inference_precision"] == "cpu"


def test_resolve_initial_device_and_half_precedence(tmp_path):
    sovits_dir = tmp_path / "sovits"
    sovits_dir.mkdir()

    dev, is_half, src = resolve_initial_device_and_half(
        tmp_path,
        sovits_dir,
        environ={"GPT_SOVITS_PRECISION": "fp32"},
        gpu_available=True,
    )
    assert (dev, is_half, src) == (DEVICE_CUDA, False, "env")

    dev_cpu, half_cpu, src_cpu = resolve_initial_device_and_half(
        tmp_path,
        sovits_dir,
        environ={"GPT_SOVITS_DEVICE": "cpu"},
        gpu_available=True,
    )
    assert (dev_cpu, half_cpu, src_cpu) == (DEVICE_CPU, False, "env")


async def test_precision_cache_sync_and_auto_cleanup(monkeypatch, tmp_path):
    from galgame2voice.config import get_settings

    app_settings = get_settings()
    monkeypatch.setattr(app_settings, "project_root", tmp_path)

    async with _make_client() as client:
        resp_fp32 = await client.post("/api/config", json={"inference_precision": "fp32"})
        assert resp_fp32.status_code == 200
        cached = read_precision_cache(tmp_path)
        assert cached is not None
        assert cached["is_half"] is False
        assert cached["device"] == "cuda"

        resp_auto = await client.post("/api/config", json={"inference_precision": "auto"})
        assert resp_auto.status_code == 200
        assert read_precision_cache(tmp_path) is None


async def test_sovits_url_hot_apply_and_env_precedence(monkeypatch):
    mock_reload = AsyncMock()
    monkeypatch.setattr(
        "galgame2voice.services.gpt_sovits_client.reload_gpt_sovits_client_base_url",
        mock_reload,
    )
    monkeypatch.delenv("GALGAME2VOICE_GPT_SOVITS_BASE_URL", raising=False)
    monkeypatch.delenv("GPT_SOVITS_BASE_URL", raising=False)

    async with _make_client() as client:
        resp = await client.post(
            "/api/config",
            json={"gpt_sovits_url": "http://127.0.0.1:9885"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["effective_sovits_url"] == "http://127.0.0.1:9885"
        assert data["effective_sovits_source"] == "db"
        mock_reload.assert_awaited_once_with("http://127.0.0.1:9885")

        mock_reload.reset_mock()
        monkeypatch.setenv("GPT_SOVITS_BASE_URL", "http://127.0.0.1:9999")
        resp_env = await client.post(
            "/api/config",
            json={"gpt_sovits_url": "http://127.0.0.1:9886"},
        )
        assert resp_env.status_code == 200
        data_env = resp_env.json()
        assert data_env["settings"]["gpt_sovits_url"] == "http://127.0.0.1:9886"
        assert data_env["effective_sovits_url"] == "http://127.0.0.1:9999"
        assert data_env["effective_sovits_source"] == "env"
        mock_reload.assert_awaited_once_with("http://127.0.0.1:9999")


async def test_sovits_url_hot_apply_failure_is_non_destructive(monkeypatch):
    mock_reload = AsyncMock(side_effect=RuntimeError("engine unreachable"))
    monkeypatch.setattr(
        "galgame2voice.services.gpt_sovits_client.reload_gpt_sovits_client_base_url",
        mock_reload,
    )

    async with _make_client() as client:
        resp = await client.post(
            "/api/config",
            json={"gpt_sovits_url": "http://127.0.0.1:9887"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "success"
        assert data["settings"]["gpt_sovits_url"] == "http://127.0.0.1:9887"
        assert "effective_sovits_url" not in data


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://127.0.0.1:9880",
        "not-a-url",
        "http://user:pass@127.0.0.1:9880",
        "http://127.0.0.1:99999",
    ],
)
async def test_invalid_sovits_url_rejected_without_overwriting_db(bad_url):
    async with _make_client() as client:
        before = (await client.get("/api/config")).json()["settings"]["gpt_sovits_url"]
        resp = await client.post("/api/config", json={"gpt_sovits_url": bad_url})
        assert resp.status_code == 400
        after = (await client.get("/api/config")).json()["settings"]["gpt_sovits_url"]
        assert after == before


def test_parse_and_resolve_sovits_endpoint_validation(monkeypatch):
    monkeypatch.delenv("GALGAME2VOICE_GPT_SOVITS_BASE_URL", raising=False)
    monkeypatch.delenv("GPT_SOVITS_BASE_URL", raising=False)

    with pytest.raises(ValueError):
        parse_sovits_endpoint("", source="test")
    with pytest.raises(ValueError):
        parse_sovits_endpoint("ftp://127.0.0.1:9880", source="test")
    with pytest.raises(ValueError):
        parse_sovits_endpoint("http://user:pass@127.0.0.1:9880", source="test")

    ep = resolve_sovits_url(db_url="http://0.0.0.0:9880", settings_url="http://127.0.0.1:9880")
    assert ep.host == "127.0.0.1"
    assert ep.port == 9880
    assert ep.is_local is True
