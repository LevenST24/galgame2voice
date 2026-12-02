import asyncio
import subprocess
import threading
from unittest.mock import MagicMock

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.main import create_app
from galgame2voice.routers.config import _apply_sovits_url_update
from galgame2voice.services.engine_runtime import EngineLaunch
from scripts import run_server

HOST = "127.0.0.1"
PORT = 9880
REMOTE_URL = "http://10.0.0.8:9880"
LOCAL_URL = "http://127.0.0.1:9880"


@pytest.fixture(autouse=True)
def clean_sovits_env(monkeypatch, tmp_path):
    monkeypatch.delenv("GALGAME2VOICE_GPT_SOVITS_BASE_URL", raising=False)
    monkeypatch.delenv("GPT_SOVITS_BASE_URL", raising=False)
    monkeypatch.setattr(run_server, "PROJECT_ROOT", tmp_path)


def _set_spawned_engine(monkeypatch, proc=None, launch=None, started_at=None):
    monkeypatch.setattr(run_server, "_SPAWNED_SOVITS_PROC", proc)
    monkeypatch.setattr(run_server, "_SPAWNED_SOVITS_LAUNCH", launch)
    monkeypatch.setattr(run_server, "_SPAWNED_SOVITS_STARTED_AT", started_at)


def _setup_owned_engine(monkeypatch, tmp_path=None, *, pid=4242, poll_value=None):
    pid_file = None
    if tmp_path is not None:
        monkeypatch.setattr(run_server, "PROJECT_ROOT", tmp_path)
        pid_file = tmp_path / "gptsovits.pid"
        pid_file.write_text(str(pid), encoding="utf-8")

    proc = MagicMock(pid=pid)
    proc.poll.return_value = poll_value
    launch = EngineLaunch(proc, HOST, PORT, "cuda", True, started_at=1.0)
    _set_spawned_engine(monkeypatch, proc, launch, 1.0)
    return pid_file, proc, launch


def _stub_terminate(monkeypatch, mark_exited_proc=None):
    killed = []

    def terminate(pid, timeout=2.0):
        killed.append(pid)
        if mark_exited_proc is not None:
            mark_exited_proc.poll.return_value = 0

    monkeypatch.setattr(run_server, "terminate_process_tree", terminate)
    return killed


async def _post_sovits_url(url: str):
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        return await client.post("/api/config", json={"gpt_sovits_url": url})


def _install_restart_lock_probe(monkeypatch):
    from galgame2voice.routers import health

    inner = threading.Lock()
    cleanup_waiting = threading.Event()

    class _RestartLock:
        def acquire(self, blocking=True, timeout=-1):
            if blocking and inner.locked():
                cleanup_waiting.set()
            if timeout is None or timeout < 0:
                return inner.acquire(blocking)
            return inner.acquire(blocking, timeout)

        def release(self):
            inner.release()

        def locked(self):
            return inner.locked()

    monkeypatch.setattr(health, "_engine_restart_lock", _RestartLock())
    return inner, cleanup_waiting


def _assert_engine_kept(proc, launch, pid_file, started_at=1.0):
    assert run_server._SPAWNED_SOVITS_PROC is proc
    assert run_server._SPAWNED_SOVITS_LAUNCH is launch
    assert run_server._SPAWNED_SOVITS_STARTED_AT == started_at
    assert pid_file is None or pid_file.exists()


def _assert_engine_cleared(pid_file):
    assert run_server._SPAWNED_SOVITS_PROC is None
    assert run_server._SPAWNED_SOVITS_LAUNCH is None
    assert run_server._SPAWNED_SOVITS_STARTED_AT is None
    assert pid_file is None or not pid_file.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("env_url,posted,owned,poll_value,url,source,stops", [
    pytest.param(None, REMOTE_URL, True, None, REMOTE_URL, "db", True, id="remote_stops_owned"),
    pytest.param(None, LOCAL_URL, True, None, LOCAL_URL, "default", False, id="local_keeps_owned"),
    pytest.param(None, REMOTE_URL, False, None, REMOTE_URL, "db", False, id="remote_without_owned"),
    pytest.param(None, REMOTE_URL, True, 1, REMOTE_URL, "db", False, id="remote_owned_already_exited"),
    pytest.param(LOCAL_URL, REMOTE_URL, True, None, LOCAL_URL, "env", False, id="local_env_beats_remote_save"),
    pytest.param(REMOTE_URL, LOCAL_URL, True, None, REMOTE_URL, "env", True, id="remote_env_beats_local_save"),
])
async def test_effective_remote_url_stops_only_a_live_owned_engine(
    monkeypatch, tmp_path, env_url, posted, owned, poll_value, url, source, stops,
):
    if env_url:
        monkeypatch.setenv("GALGAME2VOICE_GPT_SOVITS_BASE_URL", env_url)
    pid_file = proc = launch = None
    if owned:
        pid_file, proc, launch = _setup_owned_engine(monkeypatch, tmp_path, poll_value=poll_value)
    else:
        _set_spawned_engine(monkeypatch)
    killed = _stub_terminate(monkeypatch, proc)
    resp = await _post_sovits_url(posted)
    assert resp.status_code == 200
    assert resp.json()["effective_sovits_url"] == url
    assert resp.json()["effective_sovits_source"] == source
    # An engine that already exited is never signalled.
    assert killed == ([4242] if stops else [])
    if url == REMOTE_URL:
        _assert_engine_cleared(pid_file)
    else:
        _assert_engine_kept(proc, launch, pid_file)


@pytest.mark.asyncio
async def test_saving_remote_url_preserves_records_when_termination_fails_and_process_alive(monkeypatch, tmp_path):
    pid_file, proc, launch = _setup_owned_engine(monkeypatch, tmp_path)

    def failing_kill(pid, timeout=2.0):
        raise RuntimeError("process kill failed")

    monkeypatch.setattr(run_server, "terminate_process_tree", failing_kill)
    resp = await _post_sovits_url(REMOTE_URL)

    assert resp.status_code == 200
    assert resp.json()["effective_sovits_url"] == REMOTE_URL
    _assert_engine_kept(proc, launch, pid_file)


@pytest.mark.asyncio
async def test_saving_remote_url_preserves_records_when_wait_times_out(monkeypatch, tmp_path):
    pid_file, proc, launch = _setup_owned_engine(monkeypatch, tmp_path)
    proc.wait.side_effect = subprocess.TimeoutExpired(cmd="fake", timeout=3)
    killed = _stub_terminate(monkeypatch)
    resp = await _post_sovits_url(REMOTE_URL)

    assert resp.status_code == 200
    assert killed == [4242]
    _assert_engine_kept(proc, launch, pid_file)


@pytest.mark.asyncio
async def test_saving_remote_url_cleans_records_if_process_exits_after_wait_timeout(monkeypatch, tmp_path):
    pid_file, proc, _ = _setup_owned_engine(monkeypatch, tmp_path)
    poll_states = [None, 0]
    proc.poll.side_effect = lambda: poll_states.pop(0) if poll_states else 0
    proc.wait.side_effect = subprocess.TimeoutExpired(cmd="fake", timeout=3)
    killed = _stub_terminate(monkeypatch)
    resp = await _post_sovits_url(REMOTE_URL)

    assert resp.status_code == 200
    assert killed == [4242]
    _assert_engine_cleared(pid_file)


@pytest.mark.asyncio
async def test_saving_remote_url_waits_for_restart_lock_then_stops_current_engine(monkeypatch, tmp_path):
    pid_file, old, _ = _setup_owned_engine(monkeypatch, tmp_path, pid=1111)
    new = MagicMock(pid=2222)
    new.poll.return_value = None
    new_launch = EngineLaunch(new, HOST, PORT, "cuda", False, started_at=2.0)

    inner, cleanup_waiting = _install_restart_lock_probe(monkeypatch)
    stop_holder = threading.Event()
    held = threading.Event()
    published = threading.Event()
    loop_blocked = threading.Event()
    progress = threading.Event()
    loop = asyncio.get_running_loop()

    killed = []

    def terminate(pid, timeout=2.0):
        killed.append(pid)
        if pid == new.pid:
            new.poll.return_value = 0
        elif pid == old.pid:
            old.poll.return_value = 0

    monkeypatch.setattr(run_server, "terminate_process_tree", terminate)

    def hold_restart_lock():
        if not inner.acquire(blocking=False):
            return
        held.set()
        try:
            while not cleanup_waiting.wait(0.05):
                if stop_holder.is_set():
                    return
            if stop_holder.is_set():
                return
            loop.call_soon_threadsafe(progress.set)
            if not progress.wait(2):
                loop_blocked.set()
                return
            run_server._SPAWNED_SOVITS_PROC = new
            run_server._SPAWNED_SOVITS_LAUNCH = new_launch
            run_server._SPAWNED_SOVITS_STARTED_AT = 2.0
            pid_file.write_text("2222", encoding="utf-8")
            published.set()
        finally:
            inner.release()

    holder = threading.Thread(target=hold_restart_lock, name="restart-lock-holder")
    holder.start()
    assert held.wait(2), "restart lock holder did not start"

    try:
        resp = await _post_sovits_url(REMOTE_URL)
    finally:
        stop_holder.set()
        holder.join(timeout=5)

    assert not holder.is_alive()
    assert cleanup_waiting.is_set(), "saving a remote URL did not wait for the restart lock"
    assert not loop_blocked.is_set(), "cleanup blocked the event loop while waiting for the restart lock"
    assert published.is_set(), "restart finished publishing before cleanup observed the lock"
    assert resp.status_code == 200
    assert killed == [2222]
    _assert_engine_cleared(pid_file)
    assert not inner.locked()


@pytest.mark.asyncio
async def test_saving_remote_url_keeps_replacement_published_during_wait(monkeypatch, tmp_path):
    pid_file, old, _ = _setup_owned_engine(monkeypatch, tmp_path)
    replacement = MagicMock(pid=5252)
    replacement.poll.return_value = None
    replacement_launch = EngineLaunch(replacement, HOST, PORT, "cuda", False, started_at=2.0)

    killed = _stub_terminate(monkeypatch)

    def wait_and_publish(timeout=None):
        old.poll.return_value = 0
        run_server._SPAWNED_SOVITS_PROC = replacement
        run_server._SPAWNED_SOVITS_LAUNCH = replacement_launch
        run_server._SPAWNED_SOVITS_STARTED_AT = 2.0
        pid_file.write_text("5252", encoding="utf-8")
        return 0

    old.wait.side_effect = wait_and_publish
    resp = await _post_sovits_url(REMOTE_URL)

    assert resp.status_code == 200
    assert killed == [4242]
    _assert_engine_kept(replacement, replacement_launch, pid_file, started_at=2.0)
    assert pid_file.read_text(encoding="utf-8") == "5252"
    assert replacement.poll() is None


@pytest.mark.asyncio
async def test_remote_cleanup_skips_when_a_later_save_switched_back_to_local(monkeypatch):
    _, proc, launch = _setup_owned_engine(monkeypatch, pid=3333)
    inner, cleanup_waiting = _install_restart_lock_probe(monkeypatch)
    killed = _stub_terminate(monkeypatch)

    inner.acquire()
    try:
        remote_save = asyncio.create_task(_apply_sovits_url_update(REMOTE_URL))
        assert await asyncio.to_thread(cleanup_waiting.wait, 5), "remote cleanup did not wait for the restart lock"
        await _apply_sovits_url_update(LOCAL_URL)
    finally:
        inner.release()
    await asyncio.wait_for(remote_save, 5)

    assert killed == []
    assert run_server._SPAWNED_SOVITS_PROC is proc
    assert run_server._SPAWNED_SOVITS_LAUNCH is launch
