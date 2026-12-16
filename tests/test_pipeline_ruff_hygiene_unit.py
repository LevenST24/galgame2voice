"""Regression tests for pipeline ruff hygiene and active_turns lifecycle."""

from __future__ import annotations

import asyncio
from pathlib import Path
import shutil
import subprocess
import threading

import pytest

from galgame2voice.utils import active_turns

REPO_ROOT = Path(__file__).resolve().parents[1]

TARGET_FILES = [
    "galgame2voice/services/chat_pipelines/stream_lifecycle.py",
    "galgame2voice/services/chat_pipelines/stream_turn_store.py",
    "galgame2voice/services/chat_pipelines/stream_snapshot.py",
    "galgame2voice/utils/active_turns.py",
]


def test_pipeline_files_pass_ruff_hygiene() -> None:
    ruff_bin = shutil.which("ruff")
    if ruff_bin is None:
        pytest.skip("ruff executable not available on PATH")

    result = subprocess.run(
        [
            ruff_bin,
            "check",
            "--no-cache",
            "--select=F,UP,C4,PIE,RET505,SIM102,SIM105",
            *TARGET_FILES,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"ruff failed:\n{result.stdout}\n{result.stderr}"


def test_pipeline_files_pass_mypy() -> None:
    mypy_bin = shutil.which("mypy")
    if mypy_bin is None:
        pytest.skip("mypy executable not available on PATH")

    result = subprocess.run(
        [mypy_bin, "--follow-imports=silent", *TARGET_FILES],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"mypy failed:\n{result.stdout}\n{result.stderr}"


def test_active_turns_begin_end_and_stop() -> None:
    async def _run() -> None:
        cancel_event = asyncio.Event()
        token = active_turns.begin_turn(cancel_event)
        try:
            assert not cancel_event.is_set()
        finally:
            active_turns.end_turn(token)

    asyncio.run(_run())
    assert active_turns.stop_active_turns(timeout=0.5) is True


def test_active_turns_stop_ignores_closed_loop() -> None:
    loop = asyncio.new_event_loop()
    cancel_event = asyncio.Event()

    async def _register() -> int:
        return active_turns.begin_turn(cancel_event)

    token = loop.run_until_complete(_register())
    loop.close()

    # Run stop_active_turns from another thread with a short timeout;
    # the closed loop raises RuntimeError which must be suppressed.
    results: list[bool] = []
    t = threading.Thread(target=lambda: results.append(active_turns.stop_active_turns(timeout=0.05)))
    t.start()
    t.join(timeout=2.0)

    active_turns.end_turn(token)
    assert results == [False]
