"""The status request must finish even when its disconnect watcher swallows the cancellation.

``Request.is_disconnected`` runs inside a cancel scope that is already cancelled. A task
cancellation that arrives during that one loop step is taken for the scope's own and is lost.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from galgame2voice.routers import health


@pytest.mark.parametrize("steps", range(8))
async def test_status_finishes_whichever_loop_step_its_probes_end_on(monkeypatch, steps: int) -> None:
    async def collect(_request, _owner):
        for _ in range(steps):
            await asyncio.sleep(0)
        return "status"

    async def receive():
        await asyncio.Event().wait()

    monkeypatch.setattr(health, "_collect_system_status", collect)
    app = SimpleNamespace(state=SimpleNamespace(telemetry_jobs=object()))
    request = Request({"type": "http", "method": "GET", "path": "/api/system/status", "headers": [], "app": app}, receive)

    status = asyncio.create_task(health.system_status(request))
    done, _ = await asyncio.wait({status}, timeout=2)
    if not done:
        # Let the stuck watcher go, so that a failure does not also hang the test session.
        for task in asyncio.all_tasks() - {asyncio.current_task(), status}:
            task.cancel()
        await asyncio.wait({status}, timeout=2)
        pytest.fail("the status request never finished")
    assert status.result() == "status"
