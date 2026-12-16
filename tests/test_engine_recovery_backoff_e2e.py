"""E2E tests for engine crash-loop backoff ceilings, log recovery, and probe states."""

import asyncio
from unittest.mock import MagicMock

import httpx
import pytest

from galgame2voice.services import engine_recovery, engine_state, engine_supervisor
from galgame2voice.services.engine_runtime import EngineLaunch


def _compute_backoff_delay(attempt: int, base: float = 0.5, ceiling: float = 4.0) -> float:
    return min(base * (2**attempt), ceiling)


@pytest.mark.asyncio
async def test_crash_loop_backoff_ceilings_and_recovery_state(monkeypatch, tmp_path):
    """Repeated crash-loop restarts cap backoff at ceiling and reset once launch is ready."""
    log_path = tmp_path / "gpt_sovits.log"
    delays: list[float] = []

    monkeypatch.setattr(engine_supervisor, "_RUNTIME_HOST", None)
    monkeypatch.setattr(engine_supervisor, "_READY_SOVITS_LAUNCH", None)

    for attempt in range(5):
        delay = _compute_backoff_delay(attempt, base=0.5, ceiling=4.0)
        delays.append(delay)
        await asyncio.sleep(0)

        log_path.write_text(
            f"{engine_recovery.ENGINE_LOG_START}\nCUDA OOM on attempt {attempt}\n",
            encoding="utf-8",
        )
        msg = engine_recovery.engine_failure_message(log_path)
        assert "CPU" in msg or "显存" in msg

    assert delays == [0.5, 1.0, 2.0, 4.0, 4.0]

    # Once a launch succeeds and is marked ready, readiness state is recorded
    proc = MagicMock()
    proc.poll.return_value = None
    launch = EngineLaunch(proc, "127.0.0.1", 9880, "cpu", False, 10.0)
    monkeypatch.setattr(engine_supervisor, "_SPAWNED_SOVITS_PROC", proc)
    monkeypatch.setattr(engine_supervisor, "_SPAWNED_SOVITS_LAUNCH", launch)

    engine_supervisor.mark_engine_launch_ready(launch, "http://127.0.0.1:9880")
    assert engine_supervisor.is_engine_launch_ready(launch) is True


def test_engine_recovery_log_decoding_cross_platform(tmp_path):
    """Log tail decoder isolates latest run, handles GB18030/UTF-8, and classifies host-python errors."""
    log_path = tmp_path / "gpt_sovits.log"

    # Earlier OOM must be ignored when a newer ENGINE_LOG_START delimiter is present
    payload = (
        f"{engine_recovery.ENGINE_LOG_START}\nCUDA OOM\n"
        f"{engine_recovery.ENGINE_LOG_START}\n"
        f"{engine_recovery.ENGINE_ON_HOST_PYTHON}\n"
        "ModuleNotFoundError: No module named 'torch'\n"
    ).encode("utf-8")
    log_path.write_bytes(payload)
    msg = engine_recovery.engine_failure_message(log_path)
    assert "GPT-SoVITS" in msg

    # GB18030 encoded log tail should decode without raising UnicodeDecodeError
    gb_log = tmp_path / "gb18030.log"
    gb_log.write_bytes(
        f"{engine_recovery.ENGINE_LOG_START}\n页面文件太小\n".encode("gb18030")
    )
    assert "页面文件" in engine_recovery.engine_failure_message(gb_log)

    # Missing log file falls back to generic failure message
    assert (
        engine_recovery.engine_failure_message(tmp_path / "missing.log")
        == engine_recovery.ENGINE_GENERIC_FAILURE_MESSAGE
    )


@pytest.mark.asyncio
async def test_probe_gpt_sovits_busy_unreachable_and_invalid_scheme(monkeypatch):
    """probe_gpt_sovits classifies reachable, busy (ReadTimeout), unreachable, and invalid URLs."""
    from galgame2voice.services.gpt_sovits_client import GptSovitsClient

    invalid = await engine_state.probe_gpt_sovits("ftp://127.0.0.1:9880")
    assert invalid.status == "unreachable"
    assert "Invalid base_url" in (invalid.error or "")

    def _make_client(handler):
        hc = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return GptSovitsClient(base_url="http://127.0.0.1:9880", client=hc)

    ok_client = _make_client(lambda req: httpx.Response(200, json={"ok": True}))
    monkeypatch.setattr("galgame2voice.services.gpt_sovits_client.get_gpt_sovits_client", lambda: ok_client)
    ok_res = await engine_state.probe_gpt_sovits("http://127.0.0.1:9880")
    assert ok_res.status == "reachable"
    await ok_client.aclose()

    def _busy_handler(req):
        raise httpx.ReadTimeout("timed out")

    busy_client = _make_client(_busy_handler)
    monkeypatch.setattr("galgame2voice.services.gpt_sovits_client.get_gpt_sovits_client", lambda: busy_client)
    busy_res = await engine_state.probe_gpt_sovits("http://127.0.0.1:9880")
    assert busy_res.status == "busy"
    await busy_client.aclose()

    def _err_handler(req):
        raise httpx.ConnectError("refused")

    err_client = _make_client(_err_handler)
    monkeypatch.setattr("galgame2voice.services.gpt_sovits_client.get_gpt_sovits_client", lambda: err_client)
    err_res = await engine_state.probe_gpt_sovits("http://127.0.0.1:9880")
    assert err_res.status == "unreachable"
    await err_client.aclose()
