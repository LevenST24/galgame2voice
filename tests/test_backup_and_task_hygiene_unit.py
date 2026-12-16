from __future__ import annotations

import asyncio
from pathlib import Path
import subprocess
import sys

import pytest

from galgame2voice.services.tts_cache_key import _is_corrupt_cached_wav
from galgame2voice.utils.async_tasks import (
    await_protected,
    cancel_and_drain,
    drain_background_tasks,
    gather_owned,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
TARGET_FILES = (
    "galgame2voice/database/backups.py",
    "galgame2voice/utils/async_tasks.py",
    "galgame2voice/services/tts_cache_key.py",
    "galgame2voice/services/telemetry_jobs.py",
)


def test_target_files_pass_ruff_hygiene_rules() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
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
    assert result.returncode == 0, result.stdout + result.stderr


def test_target_files_pass_mypy_follow_imports_silent() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--follow-imports=silent",
            *TARGET_FILES,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.asyncio
async def test_async_tasks_helpers() -> None:
    async def value_task(val: int) -> int:
        await asyncio.sleep(0)
        return val

    assert await await_protected(value_task(7)) == 7
    assert await gather_owned([asyncio.create_task(value_task(1)), asyncio.create_task(value_task(2))]) == [1, 2]

    never_ending = asyncio.create_task(asyncio.sleep(10))
    await cancel_and_drain([never_ending])
    assert never_ending.cancelled()

    straggler = asyncio.create_task(asyncio.sleep(10))
    await drain_background_tasks([straggler], timeout=0.01)
    assert straggler.cancelled()


def test_is_corrupt_cached_wav() -> None:
    assert _is_corrupt_cached_wav(b"", 0) is True
    assert _is_corrupt_cached_wav(b"\x00\x00\x00\x00", 64) is True
    # Valid RIFF/WAVE header with matching size (44 bytes total -> riff_size = 36)
    valid_header = b"RIFF" + (36).to_bytes(4, "little") + b"WAVE"
    assert _is_corrupt_cached_wav(valid_header, 44) is False
    # Truncated RIFF/WAVE file
    assert _is_corrupt_cached_wav(valid_header, 20) is True
