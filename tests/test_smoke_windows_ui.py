"""The release smoke test must pass only a portable build whose page really works.

release.yml also runs this file as a plain script, without pytest.
"""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import smoke_windows_portable, smoke_windows_ui  # noqa: E402
from scripts.smoke_windows_turn_reply import verify_sqlite_turn_cardinality  # noqa: E402

BASE_URL = "http://127.0.0.1:8000"
LOADED = {"url": f"{BASE_URL}/", "readyState": "complete"}
AUDIO_URL = "/api/audio/repair.wav"


class TestSmokeWindowsUi(unittest.TestCase):
    def setUp(self) -> None:
        # A '#' or '%' in the install path must not cut a database or browser address short.
        folder = tempfile.TemporaryDirectory(suffix=" #1%20")
        self.addCleanup(folder.cleanup)
        self.scratch = Path(folder.name)

    def _accept(self, answer: dict, page_states: tuple = (LOADED,), stalled_launches: int = 0) -> tuple:
        """Runs the acceptance check against a fake browser whose page reports `answer`."""
        launched, checks, states = [], [], list(page_states)

        def launch(command: list[str], **_kwargs) -> MagicMock:
            launched.append(MagicMock(**{"poll.return_value": None}))
            if len(launched) > stalled_launches:
                profile = next(arg.split("=", 1)[1] for arg in command if arg.startswith("--user-data-dir="))
                Path(profile, "DevToolsActivePort").write_text("9222\n/devtools/browser/fake", encoding="utf-8")
            return launched[-1]

        def send_command(method: str, params: dict | None = None, **_kwargs) -> dict:
            if method != "Runtime.evaluate":
                return {}
            if "document.URL" in params["expression"]:
                state = states.pop(0) if len(states) > 1 else states[0]
                if isinstance(state, Exception):
                    raise state
                return {"result": {"value": state}}
            checks.append(params["expression"])
            return answer

        targets = MagicMock()
        targets.__enter__.return_value.read.return_value = json.dumps(
            [{"type": "page", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/page/fake"}])
        try:
            with patch.object(smoke_windows_ui, "find_browser", return_value=Path("chrome.exe")), \
                 patch.object(smoke_windows_ui.subprocess, "Popen", side_effect=launch), \
                 patch.object(smoke_windows_ui, "make_cdp_client", return_value=MagicMock(send_command=send_command)), \
                 patch("urllib.request.urlopen", return_value=targets):
                result = smoke_windows_ui.run_browser_ui_acceptance(
                    BASE_URL, self.scratch, "s1", "你好", AUDIO_URL, timeout=0.5)
        finally:
            for browser in launched:
                browser.terminate.assert_called_once()
        return result, len(checks), len(launched)

    def test_a_working_page_passes_and_is_checked_once(self) -> None:
        passed = {"ok": True, "steps": {"reply": True}}
        navigating = RuntimeError("Execution context was destroyed.")
        for page_states, stalled in (((LOADED,), 0), ((navigating, LOADED), 0), ((LOADED,), 1)):
            with self.subTest(page_states=page_states, stalled=stalled):
                outcome = self._accept({"result": {"value": passed}}, page_states, stalled)
                self.assertEqual(outcome, (passed, 1, stalled + 1))

    def test_a_broken_page_fails_with_its_reason(self) -> None:
        elsewhere = {"url": f"{BASE_URL}/unexpected", "readyState": "complete"}
        ok = {"result": {"value": {"ok": True}}}
        for answer, state, reason in (
            ({"result": {"value": {"ok": False, "step": "log"}}}, LOADED, "acceptance failed: .*log"),
            ({"result": {}}, LOADED, "acceptance failed"),
            ({"exceptionDetails": {"text": "Uncaught"}}, LOADED, "evaluation error: Uncaught"),
            (ok, elsewhere, "Timed out waiting for initial navigation"),
            (ok, RuntimeError("No target with given id found"), "No target with given id"),
        ):
            with self.subTest(reason=reason):
                with self.assertRaisesRegex((RuntimeError, TimeoutError), reason):
                    self._accept(answer, (state,))
                self.assertRegex((self.scratch / "browser_ui_error.log").read_text(encoding="utf-8"), reason)

    def test_a_host_without_a_browser_is_a_failure_not_a_pass(self) -> None:
        with patch.object(smoke_windows_ui, "find_browser", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "No supported Chromium or Microsoft Edge"):
                smoke_windows_ui.run_browser_ui_acceptance(BASE_URL, self.scratch, "s1", "你好", AUDIO_URL)

    def test_only_a_mounted_home_counts_as_started(self) -> None:
        title = '<section class="adv-title-screen"{}></section>'
        home = f'<div id="advRoot"><div class="adv-stage is-home">{title}</div></div>'
        pages = {
            home.format(""): True,
            home.format(" hidden"): False,
            '<p>支持语音输入与朗读回复</p><script>const fixture="adv-stage adv-title-screen";</script>': False,
        }
        for markup, passes in pages.items():
            rendered = SimpleNamespace(returncode=0, stdout=markup.encode(), stderr=b"")
            with self.subTest(markup=markup), \
                 patch.object(subprocess, "CREATE_NO_WINDOW", 0, create=True), \
                 patch.object(smoke_windows_portable.subprocess, "run", return_value=rendered):
                check = (Path("chrome.exe"), BASE_URL, {}, self.scratch, self.scratch)
                if passes:
                    smoke_windows_portable.check_browser(*check)
                else:
                    with self.assertRaisesRegex(RuntimeError, "did not initialize"):
                        smoke_windows_portable.check_browser(*check)

    def test_a_build_that_carries_someones_voices_is_a_failure(self) -> None:
        shiori = {"package_id": "builtin_shiori", "is_builtin": True}
        smoke_windows_portable.check_fresh_install_profiles([shiori])
        for profiles in ([shiori, {"name": "我的声音"}], []):
            with self.assertRaises(RuntimeError):
                smoke_windows_portable.check_fresh_install_profiles(profiles)

    def test_a_doubled_or_unvoiced_turn_in_the_database_is_a_failure(self) -> None:
        database = self.scratch / "test.db"
        lines = json.dumps([{"index": 0, "audio": {"chunks": [{"audio_url": AUDIO_URL}]}}])
        with closing(sqlite3.connect(database)) as conn:
            conn.execute("PRAGMA user_version = 7")
            conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id, role, lines_json,"
                         " reply_to_message_id)")
            conn.execute("INSERT INTO messages VALUES (1, 's1', 'user', '[]', NULL), (2, 's1', 'assistant', ?, 1)",
                         (lines,))
            conn.commit()
            self.assertEqual(verify_sqlite_turn_cardinality(database, "s1", 1, 2, 0, AUDIO_URL)["total_messages"], 2)
            with self.assertRaises(AssertionError):
                verify_sqlite_turn_cardinality(database, "s1", 1, 2, 0, "/api/audio/other.wav")
            conn.execute("INSERT INTO messages VALUES (3, 's1', 'user', '[]', NULL)")
            conn.commit()
        with self.assertRaisesRegex(AssertionError, "exactly 2 total messages"):
            verify_sqlite_turn_cardinality(database, "s1", 1, 2, 0, AUDIO_URL)


if __name__ == "__main__":
    unittest.main()
