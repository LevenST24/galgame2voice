"""E2E tests for provider connectivity probe error mapping and hardware capability fallbacks."""

from __future__ import annotations

import httpx
import pytest
import pytest_asyncio

from galgame2voice.main import create_app
from galgame2voice.utils import hardware


@pytest_asyncio.fixture
async def app_client(isolate_test_database, monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "1")
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        yield client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_factory", "expected_status"),
    [
        (lambda req: httpx.ConnectError("[Errno -2] Name or service not known", request=req), 200),
        (lambda req: httpx.ConnectError("SSL: CERTIFICATE_VERIFY_FAILED", request=req), 200),
        (lambda req: httpx.ReadTimeout("timed out", request=req), 200),
    ],
)
async def test_provider_probe_transport_errors_map_cleanly_e2e(
    app_client, monkeypatch, exc_factory, expected_status
):
    class _FailingClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, **kwargs):
            raise exc_factory(httpx.Request("GET", url))

        async def post(self, url, **kwargs):
            raise exc_factory(httpx.Request("POST", url))

    monkeypatch.setattr("galgame2voice.adapters.llm.openai_adapter.create_async_client", _FailingClient)

    resp = await app_client.post(
        "/api/providers/test",
        json={"provider_id": "openai", "api_key": "sk-test-1234567890", "base_url": "https://api.openai.com/v1"},
    )
    assert resp.status_code == expected_status
    data = resp.json()
    assert data.get("success") is False
    assert data.get("diagnostics") or data.get("error") or data.get("message")


@pytest.mark.asyncio
async def test_provider_probe_401_unauthorized_maps_auth_error_e2e(app_client, monkeypatch):
    class _UnauthorizedClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, **kwargs):
            return httpx.Response(
                401,
                json={"error": {"message": "Incorrect API key provided", "code": "invalid_api_key"}},
                request=httpx.Request("GET", url),
            )

        async def post(self, url, **kwargs):
            return httpx.Response(
                401,
                json={"error": {"message": "Incorrect API key provided", "code": "invalid_api_key"}},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr("galgame2voice.adapters.llm.openai_adapter.create_async_client", _UnauthorizedClient)

    resp = await app_client.post(
        "/api/providers/test",
        json={"provider_id": "openai", "api_key": "sk-invalid-1234567890", "base_url": "https://api.openai.com/v1"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data.get("success") is False


@pytest.mark.parametrize("platform_name", ["win32", "linux"])
def test_gpu_capability_falls_back_cleanly_across_platforms(monkeypatch, platform_name):
    monkeypatch.setattr(hardware.sys, "platform", platform_name)
    monkeypatch.setattr(hardware, "_detect_nvidia_smi_gpus", lambda: [])
    monkeypatch.setattr(hardware, "_detect_windows_gpus", lambda: ["Microsoft Basic Display Adapter"] if platform_name == "win32" else [])
    monkeypatch.setattr(hardware, "_detect_linux_lspci_gpus", lambda: [] if platform_name == "linux" else [])

    avail, name, count = hardware.detect_gpu_capability(allow_torch_import=False)
    assert isinstance(avail, bool)
    assert isinstance(name, str)
    assert count is None or isinstance(count, int)


def test_gpu_vram_status_returns_none_tuple_when_nvidia_smi_unavailable(monkeypatch):
    monkeypatch.setattr(hardware, "_exec_command_output", lambda *args, **kwargs: None)
    used, total = hardware.get_gpu_vram_status()
    assert used is None
    assert total is None
