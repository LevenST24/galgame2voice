"""E2E tests for engine supervisor lifecycle, lock contention, and endpoint classification."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from galgame2voice.services import engine_runtime, engine_state, engine_supervisor
from galgame2voice.services.engine_runtime import EngineLaunch
from galgame2voice.services.sovits_endpoint import parse_sovits_endpoint


@pytest.fixture
def isolated_supervisor(monkeypatch, tmp_path):
    """Reset supervisor and engine_state globals for each test."""
    monkeypatch.setattr(engine_supervisor, "_RUNTIME_HOST", None)
    monkeypatch.setattr(engine_supervisor, "_SPAWNED_SOVITS_PROC", None)
    monkeypatch.setattr(engine_supervisor, "_SPAWNED_SOVITS_LAUNCH", None)
    monkeypatch.setattr(engine_supervisor, "_SPAWNED_SOVITS_STARTED_AT", None)
    monkeypatch.setattr(engine_supervisor, "_READY_SOVITS_LAUNCH", None)
    monkeypatch.setattr(engine_state, "_engine_restart_target", None)
    if engine_state._engine_restart_lock.locked():
        engine_state._engine_restart_lock.release()
    return engine_supervisor.DefaultEngineSupervisor(), tmp_path


@pytest.mark.asyncio
async def test_concurrent_restart_lock_contention(isolated_supervisor):
    """Only one caller can hold the restart lock; others see contention and target status."""
    supervisor, _ = isolated_supervisor
    ep_a = parse_sovits_endpoint("http://127.0.0.1:9880", source="default")
    ep_b = parse_sovits_endpoint("http://127.0.0.1:9881", source="db")

    lock = engine_state.try_begin_engine_restart(ep_a.base_url)
    assert lock is not None
    assert engine_state.is_restarting_endpoint(ep_a) is True
    assert engine_state.is_restarting_endpoint(ep_b) is False
    assert supervisor.is_restarting(ep_a) is True

    # Concurrent attempt must fail non-blockingly
    contended = engine_state.try_begin_engine_restart(ep_b.base_url)
    assert contended is None
    assert engine_state.is_restarting_endpoint(ep_a) is True

    engine_state.finish_engine_restart(lock)
    assert engine_state.is_restarting_endpoint(ep_a) is False

    # Now another caller can acquire via restart_guard
    with supervisor.restart_guard(ep_b.base_url):
        assert supervisor.is_restarting(ep_b) is True
        assert engine_state.try_begin_engine_restart(ep_a.base_url) is None

    assert supervisor.is_restarting(ep_b) is False


@pytest.mark.asyncio
async def test_managed_vs_external_endpoint_classification(isolated_supervisor, monkeypatch):
    """Managed local launches are distinguished from external local and remote endpoints."""
    supervisor, _ = isolated_supervisor
    proc = MagicMock()
    proc.poll.return_value = None
    launch = EngineLaunch(proc, "0.0.0.0", 9880, "cuda", True, 10.0)

    monkeypatch.setattr(engine_supervisor, "_SPAWNED_SOVITS_PROC", proc)
    monkeypatch.setattr(engine_supervisor, "_SPAWNED_SOVITS_LAUNCH", launch)

    managed_loopback = parse_sovits_endpoint("http://127.0.0.1:9880", source="default")
    managed_localhost = parse_sovits_endpoint("http://localhost:9880", source="default")
    external_port = parse_sovits_endpoint("http://127.0.0.1:9885", source="db")
    remote_ep = parse_sovits_endpoint("http://192.168.1.50:9880", source="db")

    assert supervisor.get_managed_launch(managed_loopback) is launch
    assert supervisor.get_managed_launch(managed_localhost) is launch
    assert supervisor.get_managed_precision(managed_loopback) == "FP16"
    assert supervisor.get_managed_launch(external_port) is None
    assert supervisor.get_managed_precision(external_port) is None
    assert supervisor.get_managed_launch(remote_ep) is None
    assert supervisor.get_managed_precision(remote_ep) is None

    engine_supervisor.mark_engine_launch_ready(launch, managed_loopback.base_url)
    assert engine_supervisor.is_engine_launch_ready(launch) is True

    # Exited managed process retains launch ownership but reports no live precision
    proc.poll.return_value = 1
    assert supervisor.get_managed_launch(managed_loopback) is launch
    assert supervisor.get_managed_precision(managed_loopback) is None


@pytest.mark.asyncio
async def test_clean_shutdown_cancellation_and_stop_owned_local_engine(isolated_supervisor, monkeypatch):
    """Stopping owned local engine terminates process tree, clears state, and handles cancellation."""
    supervisor, tmp_path = isolated_supervisor
    pid_file = tmp_path / "gptsovits.pid"
    pid_file.write_text("4242", encoding="utf-8")

    proc = MagicMock()
    proc.pid = 4242
    poll_states = iter([None, 0, 0])
    proc.poll.side_effect = lambda: next(poll_states, 0)
    launch = EngineLaunch(proc, "127.0.0.1", 9880, "cpu", False, 10.0)

    monkeypatch.setattr(engine_supervisor, "_SPAWNED_SOVITS_PROC", proc)
    monkeypatch.setattr(engine_supervisor, "_SPAWNED_SOVITS_LAUNCH", launch)

    terminated = []
    monkeypatch.setattr(engine_supervisor, "terminate_process_tree", lambda pid: terminated.append(pid))
    monkeypatch.setattr(
        "galgame2voice.services.gpt_sovits_client.get_gpt_sovits_client",
        lambda: SimpleNamespace(base_url="http://192.168.1.99:9880"),
    )

    supervisor.stop_owned_local_engine_for_remote("http://192.168.1.99:9880", project_root=tmp_path)

    assert terminated == [4242]
    assert supervisor.get_owned_process() is None
    assert not pid_file.exists()

    # Cancelling an async task holding restart_guard must cleanly release the lock
    started = asyncio.Event()

    async def guarded_task():
        with supervisor.restart_guard("http://127.0.0.1:9880"):
            started.set()
            await asyncio.sleep(10)

    task = asyncio.create_task(guarded_task())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert engine_state._engine_restart_lock.locked() is False
    assert engine_state._engine_restart_target is None


def test_engine_runtime_entrypoint_and_guard_preparation(tmp_path):
    """Entrypoint wrapper and guard script are generated with valid Python syntax."""
    engine_dir = tmp_path / "engine"
    engine_dir.mkdir()
    (engine_dir / "api_v2.py").write_text("print('ok')\n", encoding="utf-8")
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()

    entrypoint = engine_runtime.prepare_engine_entrypoint(engine_dir, cache_dir)
    guard = engine_runtime.write_engine_guard(cache_dir)

    assert Path(entrypoint).exists()
    assert Path(guard).exists()
    compile(Path(entrypoint).read_text(encoding="utf-8"), str(entrypoint), "exec")
    compile(Path(guard).read_text(encoding="utf-8"), str(guard), "exec")
