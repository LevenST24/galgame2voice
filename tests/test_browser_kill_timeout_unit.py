"""Unit tests for bounded process cleanup in run_layout_browser."""

import os
import subprocess

import pytest

from tests import test_home_layout_browser as browser_mod


class _HangingProc:
    def __init__(self, cmd, *, wait_hangs_after_kill=False):
        self.pid = 43210
        self.returncode = None
        self._cmd = cmd
        self._killed = False
        self._wait_hangs_after_kill = wait_hangs_after_kill
        self.wait_timeouts = []
        self.kill_calls = 0

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        if not self._killed:
            raise subprocess.TimeoutExpired(self._cmd, timeout)
        if self._wait_hangs_after_kill:
            raise subprocess.TimeoutExpired(self._cmd, timeout)
        return 1

    def kill(self):
        self._killed = True
        self.kill_calls += 1


@pytest.mark.skipif(os.name != "nt", reason="taskkill is Windows-only")
def test_run_layout_browser_handles_taskkill_timeout(monkeypatch):
    procs = []
    taskkill_calls = []

    def fake_popen(*args, **kwargs):
        proc = _HangingProc(["chrome", "--headless"])
        procs.append(proc)
        return proc

    monkeypatch.setattr(browser_mod.subprocess, "Popen", fake_popen)

    def fake_run(cmd, **kwargs):
        taskkill_calls.append((cmd, kwargs.get("timeout")))
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))

    monkeypatch.setattr(browser_mod.subprocess, "run", fake_run)

    with pytest.warns(UserWarning), pytest.raises(subprocess.TimeoutExpired):
        browser_mod.run_layout_browser(["chrome", "--headless"])

    assert len(procs) == 2
    assert len(taskkill_calls) == 2
    assert all(timeout == browser_mod.TASKKILL_TIMEOUT_SECONDS for _, timeout in taskkill_calls)
    for proc in procs:
        assert proc.kill_calls == 1
        assert proc.wait_timeouts == [
            browser_mod.BROWSER_TIMEOUT_SECONDS,
            browser_mod.PROC_KILL_WAIT_SECONDS,
        ]


def test_run_layout_browser_handles_post_kill_wait_timeout(monkeypatch):
    proc = _HangingProc(["chrome", "--headless"], wait_hangs_after_kill=True)

    monkeypatch.setattr(browser_mod.subprocess, "Popen", lambda *a, **kw: proc)
    monkeypatch.setattr(browser_mod.subprocess, "run", lambda *a, **kw: None)
    monkeypatch.setattr(browser_mod.os, "killpg", lambda *a, **kw: None, raising=False)

    with pytest.warns(UserWarning), pytest.raises(subprocess.TimeoutExpired):
        browser_mod.run_layout_browser(["chrome", "--headless"])

    assert proc.kill_calls == 2
    assert proc.wait_timeouts == [
        browser_mod.BROWSER_TIMEOUT_SECONDS,
        browser_mod.PROC_KILL_WAIT_SECONDS,
        browser_mod.BROWSER_TIMEOUT_SECONDS,
        browser_mod.PROC_KILL_WAIT_SECONDS,
    ]
