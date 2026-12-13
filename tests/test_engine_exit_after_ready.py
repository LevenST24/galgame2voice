from __future__ import annotations

from pathlib import Path

from galgame2voice.services.engine_recovery import ENGINE_LOG_START

from tests.test_engine_status_contract import FakeEngineSupervisor, _get_engine_status, _local_launch


async def test_engine_that_was_ready_then_closed_is_not_reported_as_failed_to_start(tmp_path: Path):
    # The player closes the engine window (or it exits on its own) after it ran fine.
    log_file = tmp_path / "gpt_sovits.log"
    log_file.write_text(f"{ENGINE_LOG_START}\nINFO: Uvicorn running on http://127.0.0.1:9880\n", encoding="utf-8")
    launch = _local_launch(exit_code=None, started_at=100.0)
    supervisor = FakeEngineSupervisor(launch=launch, reachable=True, now=400.0, log_path=log_file)
    assert (await _get_engine_status(supervisor)).json()["state"] == "ready"

    launch.process.exit_code = 0
    supervisor.reachable = False
    body = (await _get_engine_status(supervisor)).json()
    assert body["ready"] is False
    # It did start; telling the player it "未能启动" and to re-pick the folder misleads them.
    assert "未能启动" not in body["message"], body["message"]
    assert body["state"] == "unavailable" and "已关闭" in body["message"]


async def test_engine_that_never_got_ready_still_reports_the_start_failure(tmp_path: Path):
    log_file = tmp_path / "gpt_sovits.log"
    log_file.write_text(f"{ENGINE_LOG_START}\nTraceback: something broke\n", encoding="utf-8")
    launch = _local_launch(exit_code=1, started_at=100.0)
    supervisor = FakeEngineSupervisor(launch=launch, reachable=False, now=110.0, log_path=log_file)
    body = (await _get_engine_status(supervisor)).json()
    assert body["state"] == "failed" and "未能启动" in body["message"]
