"""Unit tests for virtual-time retry in test_engine_status_browser.render_engine_case."""

import json
import subprocess

import pytest

import test_engine_status_browser as mod


class _DummyServer:
    server_port = 12345

    def serve_forever(self):
        return None

    def shutdown(self):
        return None

    def server_close(self):
        return None


def _extract_budget(cmd):
    for arg in cmd:
        if arg.startswith("--virtual-time-budget="):
            return int(arg.split("=", 1)[1])
    raise AssertionError(f"missing --virtual-time-budget in {cmd!r}")


def _ok_result(payload):
    markup = f'<html><body><pre id="engine-result" hidden>{json.dumps(payload)}</pre></body></html>'
    return subprocess.CompletedProcess(["browser"], 0, stdout=markup.encode("utf-8"), stderr=b"")


def _blank_result(markup="<html><body>loading...</body></html>", stderr="browser-stderr-tail"):
    return subprocess.CompletedProcess(
        ["browser"], 0, stdout=markup.encode("utf-8"), stderr=stderr.encode("utf-8")
    )


def _patch_env(monkeypatch, results):
    budgets = []
    monkeypatch.setattr(mod, "browser_path", lambda: "chromium")
    monkeypatch.setattr(mod, "make_layout_server", lambda _handler: _DummyServer())

    def fake_run(cmd):
        budgets.append(_extract_budget(cmd))
        return results.pop(0)

    monkeypatch.setattr(mod, "run_layout_browser", fake_run)
    return budgets


def test_render_engine_case_happy_path_single_call(tmp_path, monkeypatch):
    payload = {"viewport": 1280, "overflow": 0, "left": 10, "right": 500}
    budgets = _patch_env(monkeypatch, [_ok_result(payload)])

    data = mod.render_engine_case(tmp_path, 1280, 900, "console.log(1);", virtual_ms=4000)

    assert data == payload
    assert budgets == [4000]


def test_render_engine_case_retries_once_on_missing_result(tmp_path, monkeypatch):
    payload = {"viewport": 1280, "overflow": 0, "left": 10, "right": 500}
    budgets = _patch_env(monkeypatch, [_blank_result(), _ok_result(payload)])

    with pytest.warns(RuntimeWarning, match="retrying once with 12000"):
        data = mod.render_engine_case(tmp_path, 1280, 900, "console.log(1);", virtual_ms=4000)

    assert data == payload
    assert budgets == [4000, 12000]


def test_render_engine_case_raises_with_diagnostics_after_retry(tmp_path, monkeypatch):
    budgets = _patch_env(
        monkeypatch,
        [
            _blank_result(),
            _blank_result(markup="<html>final-markup-tail</html>", stderr="final-stderr-tail"),
        ],
    )

    with pytest.warns(RuntimeWarning, match="retrying once with 16000"):
        with pytest.raises(AssertionError) as exc_info:
            mod.render_engine_case(tmp_path, 1280, 900, "console.log(1);", virtual_ms=8000)

    msg = str(exc_info.value)
    assert budgets == [8000, 16000]
    assert "final-markup-tail" in msg
    assert "final-stderr-tail" in msg
