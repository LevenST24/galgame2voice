"""Regression tests for lazy conftest probes, shared test helpers, and SQLite connection hygiene."""

from __future__ import annotations

import ast
from contextlib import closing
import gc
import io
import json
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
from types import SimpleNamespace
import warnings
import wave

import pytest

import conftest
from tests.helpers import MockStreamingLLMAdapter as HelpersRootMockLLM
from tests.helpers.audio import make_test_wav_bytes, write_test_wav
from tests.helpers.llm_mocks import MockStreamingLLMAdapter
from tests.test_chat_streaming_m4 import MockStreamingLLMAdapter as LegacyMockLLM

TESTS_DIR = Path(__file__).resolve().parent


def _dummy_config() -> SimpleNamespace:
    return SimpleNamespace(getoption=lambda _name, default=None: default)


def _dummy_item(*markers: str) -> tuple[SimpleNamespace, list[object]]:
    added: list[object] = []
    return SimpleNamespace(keywords={m: True for m in markers}, add_marker=added.append), added


# ---------------------------------------------------------------------------
# 1. Lazy host capability probes in tests/conftest.py
# ---------------------------------------------------------------------------


@pytest.mark.requires_piped_subprocess
def test_importing_conftest_does_not_eagerly_run_capability_probes():
    """Importing tests/conftest.py must not spawn probe subprocesses or create probe temp dirs."""
    script = (
        "import asyncio, importlib, subprocess, tempfile\n"
        "def fail(*a, **kw):\n"
        "    raise AssertionError(f'eager probe called during import: {a!r}')\n"
        "subprocess.Popen.__init__ = fail\n"
        "asyncio.create_subprocess_exec = fail\n"
        "tempfile.mkdtemp = fail\n"
        "mod = importlib.import_module('tests.conftest')\n"
        "assert mod._CAPABILITY_CACHE == {}, mod._CAPABILITY_CACHE\n"
        "assert 'HOST_SUPPORTS_PIPED_SUBPROCESS' not in mod.__dict__\n"
        "assert 'HOST_SUPPORTS_WRITABLE_TEMP_DIR' not in mod.__dict__\n"
        "assert 'HOST_SUPPORTS_PROCESS_TERMINATION' not in mod.__dict__\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(TESTS_DIR.parent),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_collection_without_capability_markers_runs_zero_probes(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(conftest, "_CAPABILITY_CACHE", {})
    for cap_name, probe_name in conftest._CAPABILITY_PROBE_NAMES.items():
        monkeypatch.delitem(conftest.__dict__, cap_name, raising=False)
        monkeypatch.setattr(conftest, probe_name, lambda name=probe_name: calls.append(name) or True)

    plain_item, plain_marks = _dummy_item()
    conftest.pytest_collection_modifyitems(_dummy_config(), [plain_item])

    assert calls == []
    assert plain_marks == []
    assert conftest._CAPABILITY_CACHE == {}


@pytest.mark.parametrize(
    ("marker_name", "cap_name", "probe_name", "expected_reason"),
    [
        (
            "requires_piped_subprocess",
            "HOST_SUPPORTS_PIPED_SUBPROCESS",
            "_probe_piped_subprocess",
            conftest.PIPED_SUBPROCESS_SKIP_REASON,
        ),
        (
            "requires_writable_temp_dir",
            "HOST_SUPPORTS_WRITABLE_TEMP_DIR",
            "_probe_writable_private_temp_dir",
            conftest.WRITABLE_TEMP_DIR_SKIP_REASON,
        ),
        (
            "requires_process_termination",
            "HOST_SUPPORTS_PROCESS_TERMINATION",
            "_probe_process_termination",
            conftest.PROCESS_TERMINATION_SKIP_REASON,
        ),
    ],
)
@pytest.mark.parametrize("supported", [False, True])
def test_collection_runs_only_needed_probe_and_caches_result(
    monkeypatch, marker_name, cap_name, probe_name, expected_reason, supported
):
    calls: list[str] = []
    monkeypatch.setattr(conftest, "_CAPABILITY_CACHE", {})
    for c_name, p_name in conftest._CAPABILITY_PROBE_NAMES.items():
        monkeypatch.delitem(conftest.__dict__, c_name, raising=False)
        monkeypatch.setattr(
            conftest,
            p_name,
            lambda name=p_name: (calls.append(name), supported if name == probe_name else True)[1],
        )

    marked_item, marked_adds = _dummy_item(marker_name)
    plain_item, plain_adds = _dummy_item()
    conftest.pytest_collection_modifyitems(_dummy_config(), [marked_item, plain_item])

    assert calls == [probe_name]
    assert plain_adds == []
    if supported:
        assert marked_adds == []
    else:
        assert len(marked_adds) == 1
        assert marked_adds[0].name == "skip"
        assert marked_adds[0].kwargs["reason"] == expected_reason

    # A second collection pass reuses the cached probe result without re-running the probe.
    second_item, second_adds = _dummy_item(marker_name)
    conftest.pytest_collection_modifyitems(_dummy_config(), [second_item])
    assert calls == [probe_name]
    assert bool(second_adds) is (not supported)
    assert getattr(conftest, cap_name) is supported
    assert calls == [probe_name]


def test_lazy_module_getattr_and_monkeypatch_override(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(conftest, "_CAPABILITY_CACHE", {})
    for cap_name, probe_name in conftest._CAPABILITY_PROBE_NAMES.items():
        monkeypatch.delitem(conftest.__dict__, cap_name, raising=False)
        monkeypatch.setattr(conftest, probe_name, lambda name=probe_name: calls.append(name) or True)

    assert conftest.HOST_SUPPORTS_WRITABLE_TEMP_DIR is True
    assert calls == ["_probe_writable_private_temp_dir"]

    # Direct module-dict override skips the probe entirely and is honored by _host_supports.
    monkeypatch.setitem(conftest.__dict__, "HOST_SUPPORTS_PIPED_SUBPROCESS", False)
    item, marks = _dummy_item("requires_piped_subprocess")
    conftest.pytest_collection_modifyitems(_dummy_config(), [item])
    assert len(marks) == 1
    assert marks[0].kwargs["reason"] == conftest.PIPED_SUBPROCESS_SKIP_REASON
    assert "_probe_piped_subprocess" not in calls

    # Standard monkeypatch.setattr also overrides an already-cached capability value.
    # Clean up the attribute that MonkeyPatch.undo() writes back into conftest.__dict__
    # (because __getattr__ supplied the old value when setattr ran).
    try:
        with pytest.MonkeyPatch.context() as inner:
            inner.setattr(conftest, "HOST_SUPPORTS_WRITABLE_TEMP_DIR", False)
            w_item, w_marks = _dummy_item("requires_writable_temp_dir")
            conftest.pytest_collection_modifyitems(_dummy_config(), [w_item])
            assert len(w_marks) == 1
            assert w_marks[0].kwargs["reason"] == conftest.WRITABLE_TEMP_DIR_SKIP_REASON
    finally:
        conftest.__dict__.pop("HOST_SUPPORTS_WRITABLE_TEMP_DIR", None)
    assert "HOST_SUPPORTS_WRITABLE_TEMP_DIR" not in conftest.__dict__

    with pytest.raises(AttributeError):
        _ = conftest.NON_EXISTENT_CONFTEST_ATTR


# ---------------------------------------------------------------------------
# 2. Shared WAV helpers in tests/helpers/audio.py
# ---------------------------------------------------------------------------


def test_make_test_wav_bytes_constant_and_square_wave_parity():
    constant = make_test_wav_bytes(duration_sec=0.25, sample_rate=8000, amplitude=123)
    with wave.open(io.BytesIO(constant), "rb") as wf:
        assert (wf.getnchannels(), wf.getsampwidth(), wf.getframerate(), wf.getnframes()) == (1, 2, 8000, 2000)
        assert wf.readframes(2000) == (123).to_bytes(2, "little", signed=True) * 2000

    # Verify square wave matches naive per-sample struct.pack across odd remainders.
    for num_frames, half_period, amplitude in ((150, 40, 3000), (200, 100, 4000), (73, 17, 2000)):
        payload = make_test_wav_bytes(
            sample_rate=16000,
            num_frames=num_frames,
            amplitude=amplitude,
            waveform="square",
            half_period=half_period,
        )
        expected_pcm = b"".join(
            struct.pack("<h", amplitude if (i // half_period) % 2 == 0 else -amplitude)
            for i in range(num_frames)
        )
        with wave.open(io.BytesIO(payload), "rb") as wf:
            assert wf.getnframes() == num_frames
            assert wf.readframes(num_frames) == expected_pcm

    # Stereo square wave duplicates each frame across channels and clamps -32768 safely.
    stereo = make_test_wav_bytes(
        sample_rate=8000, channels=2, num_frames=5, amplitude=-32768, waveform="square", half_period=2
    )
    with wave.open(io.BytesIO(stereo), "rb") as wf:
        assert (wf.getnchannels(), wf.getsampwidth(), wf.getnframes()) == (2, 2, 5)


def test_write_test_wav_and_validation(tmp_path):
    target = tmp_path / "nested" / "clip.wav"
    returned = write_test_wav(target, duration_sec=0.1, sample_rate=16000, frame=b"\x01\x00")
    assert returned == target
    assert target.is_file()
    with wave.open(str(target), "rb") as wf:
        assert (wf.getnchannels(), wf.getsampwidth(), wf.getframerate(), wf.getnframes()) == (1, 2, 16000, 1600)
        assert wf.readframes(1600) == b"\x01\x00" * 1600

    with pytest.raises(ValueError, match="non-negative"):
        make_test_wav_bytes(num_frames=-1)
    with pytest.raises(ValueError, match="sampwidth=2"):
        make_test_wav_bytes(waveform="square", sampwidth=1)
    with pytest.raises(ValueError, match="Unsupported waveform"):
        make_test_wav_bytes(waveform="sawtooth")


# ---------------------------------------------------------------------------
# 3. Shared MockStreamingLLMAdapter and backwards-compatible re-export
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mock_streaming_llm_adapter_shared_and_reexported():
    assert MockStreamingLLMAdapter is HelpersRootMockLLM
    assert MockStreamingLLMAdapter is LegacyMockLLM

    adapter = MockStreamingLLMAdapter(stream_chunks=["a", "b"])
    chunks = [chunk async for chunk in adapter.stream_chat([], model="mock-chat")]
    assert chunks == ["a", "b"]

    sync_resp = await adapter.chat([], model="mock-chat")
    parsed = json.loads(sync_resp.content)
    assert "chinese" in parsed and "japanese" in parsed
    assert (await adapter.test_connection()).success is True
    assert await adapter.list_models() == ["mock-chat"]


# ---------------------------------------------------------------------------
# 4. SQLite connection closure hygiene in tests/
# ---------------------------------------------------------------------------


def test_no_bare_with_sqlite3_connect_in_tests():
    """`with sqlite3.connect(...)` commits/rolls back without closing; wrap with contextlib.closing."""
    offenders: list[str] = []
    for path in sorted(TESTS_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.With):
                continue
            for item in node.items:
                expr = item.context_expr
                if (
                    isinstance(expr, ast.Call)
                    and isinstance(expr.func, ast.Attribute)
                    and isinstance(expr.func.value, ast.Name)
                    and expr.func.value.id == "sqlite3"
                    and expr.func.attr == "connect"
                ):
                    offenders.append(f"{path.relative_to(TESTS_DIR.parent)}:{node.lineno}")
    assert offenders == [], f"Wrap sqlite3.connect with contextlib.closing: {offenders}"


def test_closing_sqlite_helper_path_emits_no_resource_warnings(tmp_path):
    db_file = tmp_path / "hygiene.db"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        with closing(sqlite3.connect(str(db_file))) as conn, conn:
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
            conn.execute("INSERT INTO items (id, val) VALUES (1, 'ok')")
        with closing(sqlite3.connect(str(db_file))) as conn:
            assert conn.execute("SELECT val FROM items WHERE id = 1").fetchone() == ("ok",)
        gc.collect()

    resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
    assert resource_warnings == []
