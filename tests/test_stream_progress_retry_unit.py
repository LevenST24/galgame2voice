"""Unit test for stream_progress_browser done/retry handling in run_layout_browser."""

import threading

from test_home_layout_browser import run_layout_browser


def test_run_layout_browser_retries_when_done_is_false_and_resets_events(monkeypatch):
    page_ready = threading.Event()
    disconnected = threading.Event()
    attempts = 0
    seen_states = []

    class FakeProc:
        def __init__(self, cmd, *, stdout, stderr, **kwargs):
            nonlocal attempts
            attempts += 1
            seen_states.append((attempts, page_ready.is_set(), disconnected.is_set()))
            self.returncode = 0
            if attempts == 1:
                # Simulate an early exit before /finished, with disconnected set.
                disconnected.set()
                stdout.write(b"<html></html>")
            else:
                page_ready.set()
                stdout.write(b"<html>ok</html>")

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr("test_home_layout_browser.subprocess.Popen", FakeProc)

    result = run_layout_browser(
        ["chromium", "--headless"],
        reset=lambda: (page_ready.clear(), disconnected.clear()),
        done=page_ready.is_set,
    )

    assert attempts == 2
    assert seen_states == [(1, False, False), (2, False, False)]
    assert page_ready.is_set()
    assert not disconnected.is_set()
    assert result.stdout == b"<html>ok</html>"
