"""FastAPI core routes, health telemetry, static UI, chat history and CORS."""

import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from galgame2voice import __version__
from galgame2voice.main import create_app
from galgame2voice.routers.health import _get_process_memory_mb, _probe_gpt_sovits, _scan_dir_sync
from galgame2voice.utils.logger import MaskingFilter


def _client(base_url="http://127.0.0.1:8080"):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url=base_url)


async def test_main_app_health_endpoints():
    async with _client() as client:
        resp = await client.get("/api/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["app"] == "galgame2voice"
        assert data["version"] == __version__
        assert "uptime_seconds" in data
        diag_resp = await client.get("/api/system/status")
        assert diag_resp.status_code == 200
        d_data = diag_resp.json()
        assert d_data["status"] in ("healthy", "degraded")
        for key in ("app", "database", "gpt_sovits", "storage"):
            assert key in d_data
        assert "telegram" not in d_data


def test_health_helpers_dir_scan_and_memory(tmp_path):
    assert _scan_dir_sync(tmp_path / "missing") == (0, 0.0)
    scan_dir = tmp_path / "audio_scan"
    (scan_dir / "nested").mkdir(parents=True)
    (scan_dir / "sample1.wav").write_bytes(b"\x00" * (512 * 1024))
    (scan_dir / "nested" / "sample2.wav").write_bytes(b"\x00" * (1024 * 1024))
    assert _scan_dir_sync(scan_dir) == (2, 1.5)
    mem_mb = _get_process_memory_mb()
    if mem_mb is not None:
        assert isinstance(mem_mb, float)
        assert mem_mb >= 0.0


def test_masking_filter_empty_and_none():
    assert MaskingFilter.sanitize(None) is None
    assert MaskingFilter.sanitize("") == ""


async def test_chat_history_endpoints(temp_db_path):
    async with _client() as client:
        resp = await client.get("/api/chat/history?session_id=test_hist_sess")
        assert resp.status_code == 200
        data = resp.json()
        assert data["session_id"] == "test_hist_sess"
        assert isinstance(data["messages"], list)
        del_resp = await client.delete("/api/chat/history?session_id=test_hist_sess")
        assert del_resp.status_code == 200
        assert del_resp.json()["status"] == "cleared"


async def test_static_ui_files_served():
    async with _client("http://test") as c:
        r_root = await c.get("/")
        assert r_root.status_code == 200
        assert "Gal2Voice" in r_root.text
        asset_names = re.findall(r'/static/assets/(index-[\w-]+\.(?:js|css))', r_root.text)
        assert asset_names, "index.html must reference built /static/assets files"
        for name in asset_names:
            assert (await c.get(f"/static/assets/{name}")).status_code == 200


async def test_non_standard_http_methods_on_health():
    async with _client() as client:
        for method in ["POST", "PUT", "DELETE", "PATCH", "TRACE"]:
            res = await client.request(method, "/api/health")
            assert res.status_code == 405, f"Expected 405 for {method} /api/health, got {res.status_code}"
            assert "detail" in res.json()
        for method in ["POST", "PUT", "DELETE", "PATCH"]:
            res = await client.request(method, "/api/system/status")
            assert res.status_code == 405, f"Expected 405 for {method} /api/system/status, got {res.status_code}"


@pytest.mark.parametrize(
    ("patch_kwargs", "error_parts"),
    [
        ({"side_effect": httpx.ConnectTimeout("Connect timeout")}, ("Timeout", "ConnectTimeout")),
        ({"side_effect": httpx.ConnectError("Connection refused")}, ("ConnectError",)),
        ({"return_value": SimpleNamespace(status_code=500)}, ("500",)),
        ({"return_value": SimpleNamespace(status_code=404)}, ("404",)),
    ],
)
async def test_gpt_sovits_probe_unreachable(patch_kwargs, error_parts):
    with patch("httpx.AsyncClient.get", **patch_kwargs):
        telemetry = await _probe_gpt_sovits("http://127.0.0.1:9880")
    assert telemetry.status == "unreachable"
    assert any(part in telemetry.error for part in error_parts)
    assert telemetry.latency_ms is not None


async def test_gpt_sovits_probe_reachable():
    with patch("httpx.AsyncClient.get", return_value=SimpleNamespace(status_code=200)):
        telemetry = await _probe_gpt_sovits("http://127.0.0.1:9880")
    assert telemetry.status == "reachable"
    assert telemetry.error is None
    assert telemetry.latency_ms >= 0.0


async def test_refused_custom_address_is_not_retried_on_another_path():
    with patch("httpx.AsyncClient.get", side_effect=httpx.ConnectError("Connection refused")) as get:
        telemetry = await _probe_gpt_sovits("http://other-engine.test:9880")
    assert telemetry.status == "unreachable"
    assert "ConnectError" in telemetry.error
    assert [c.args[0] for c in get.call_args_list] == ["http://other-engine.test:9880/control"]


async def test_large_query_and_headers_fuzzing():
    async with _client() as client:
        query_string = "&".join([f"key_{i}=val_{i*100}" for i in range(100)])
        res = await client.get(f"/api/health?{query_string}")
        assert res.status_code == 200
        assert res.json()["status"] == "ok"
        headers = {"X-Fuzz-Header": "A" * 4096, "X-Custom-Trace-Id": "trace-12345-xyz-98765"}
        assert (await client.get("/api/system/status", headers=headers)).status_code == 200


async def test_high_concurrency_burst(monkeypatch):
    # A 200-request burst would legitimately trigger 429s with the limiter on.
    monkeypatch.setenv("GALGAME2VOICE_RATE_LIMIT_DISABLED", "1")
    async with _client() as client:
        tasks = [client.get("/api/health") for _ in range(200)]
        responses = await asyncio.wait_for(asyncio.gather(*tasks), timeout=30.0)
        assert len(responses) == 200
        assert all(r.status_code == 200 for r in responses)
        for r in responses:
            assert r.json()["status"] == "ok"


@pytest.mark.parametrize("url", ["ftp://localhost:9880", "file:///etc/passwd"])
async def test_probe_invalid_url_scheme(url):
    telemetry = await _probe_gpt_sovits(url)
    assert telemetry.status == "unreachable"
    assert "scheme must be http or https" in telemetry.error


async def test_probe_sanitizes_exception_details():
    with patch("galgame2voice.services.gpt_sovits_client.get_gpt_sovits_client") as mock_get:
        mock_client = MagicMock()
        mock_client.base_url = "http://localhost:9880"
        mock_client.check_health = AsyncMock(side_effect=Exception("Failed with api_key=sk-1234567890abcdef"))
        mock_get.return_value = mock_client
        telemetry = await _probe_gpt_sovits("http://localhost:9880")
        assert telemetry.status == "unreachable"
        assert "sk-1234567890abcdef" not in telemetry.error
        assert "REDACTED" in telemetry.error or "***" in telemetry.error or "api_key" in telemetry.error


async def test_cors_preflight_standard_origin():
    async with _client() as client:
        res = await client.options("/api/health", headers={
            "Origin": "http://localhost:8080",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Content-Type, Authorization, X-Requested-With",
        })
        assert res.status_code == 200
        assert res.headers.get("access-control-allow-origin") == "http://localhost:8080"
        assert "access-control-allow-methods" in res.headers
        assert "access-control-allow-headers" in res.headers


async def test_cors_preflight_arbitrary_origin():
    async with _client() as client:
        res = await client.options("/api/system/status", headers={
            "Origin": "https://external-dashboard.example.com",
            "Access-Control-Request-Method": "GET",
        })
        assert res.headers.get("access-control-allow-origin") != "https://external-dashboard.example.com"
        assert res.headers.get("access-control-allow-origin") != "*"
