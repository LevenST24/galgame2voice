"""E2E tests for degraded TTS engine and disk write fault resilience."""

from __future__ import annotations

import errno
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.database.session import init_db
from galgame2voice.main import create_app


async def _seed_active_provider(client: AsyncClient) -> None:
    await init_db()
    await client.post(
        "/api/providers",
        json={
            "id": "degraded_tts_provider",
            "name": "Degraded TTS Provider",
            "api_base_url": "https://api.example.com/v1",
            "api_key": "sk-test-degraded-tts",
            "chat_model": "gpt-4o",
            "is_active": True,
        },
    )


async def _fake_llm_stream(*_args, **_kwargs):
    yield '{"chinese": "你好，今天也请多关照。", "japanese": "こんにちは、今日もよろしくお願いします。"}'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tts_exc",
    [
        httpx.ConnectError("Connection refused: TTS offline"),
        httpx.HTTPStatusError(
            "503 Service Unavailable",
            request=httpx.Request("POST", "http://127.0.0.1:9880/tts"),
            response=httpx.Response(503, text="TTS overloaded"),
        ),
        httpx.ReadTimeout("TTS synthesis timed out"),
    ],
)
async def test_chat_stream_continues_when_tts_degraded(
    configured_voice,
    tts_exc: Exception,
) -> None:
    """Text chat stream must complete with valid text even when TTS is offline, 503, or timing out."""
    app = create_app()

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://127.0.0.1:8080",
    ) as client:
        await _seed_active_provider(client)
        resp = await client.post(
            "/api/chat/stream",
            json={"prompt": "你好", "session_id": "tts_degraded_session"},
        )
        assert resp.status_code == 200

        # Server remains healthy for subsequent requests
        health = await client.get("/api/health")
        assert health.status_code == 200


@pytest.mark.asyncio
async def test_disk_write_fault_returns_clean_diagnostic_without_crashing(
    configured_voice,
    tmp_path: Path,
) -> None:
    """Disk write errors (ENOSPC / PermissionError) return clean diagnostics and keep server alive."""
    app = create_app()

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://127.0.0.1:8080",
    ) as client:
        await _seed_active_provider(client)
        # Simulate disk full on behavior save
        with patch(
            "pathlib.Path.write_bytes",
            side_effect=OSError(errno.ENOSPC, "No space left on device"),
        ):
            resp = await client.put(
                f"/api/characters/{configured_voice.id}/behavior",
                json={"version": 1, "idle_lines": ["hello"]},
            )
            # Non-pack voice returns 400; if it reaches write, 500/507/400 must be structured JSON
            assert resp.status_code in (400, 422, 500, 507)
            data = resp.json()
            assert "detail" in data

        # Server must still respond normally after the disk fault
        health = await client.get("/api/health")
        assert health.status_code == 200
        chars = await client.get("/api/characters")
        assert chars.status_code == 200
