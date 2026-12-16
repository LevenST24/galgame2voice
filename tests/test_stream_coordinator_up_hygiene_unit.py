"""Regression tests for UP035 and type hygiene on stream_coordinator and audio_concat."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
TARGETS = [
    "galgame2voice/services/chat_pipelines/stream_coordinator.py",
    "galgame2voice/services/chat_pipelines/audio_concat.py",
]


def test_stream_coordinator_and_audio_concat_ruff_hygiene() -> None:
    """Ruff F, UP, C4, PIE, RET505, SIM102, SIM105 checks pass on both modules."""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            "--no-cache",
            "--select=F,UP,C4,PIE,RET505,SIM102,SIM105",
            *TARGETS,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"ruff failed:\n{result.stdout}\n{result.stderr}"


def test_stream_coordinator_and_audio_concat_mypy_hygiene(tmp_path: Path) -> None:
    """Mypy passes cleanly on both modules."""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--cache-dir",
            str(tmp_path / "mypy-cache"),
            "--follow-imports=silent",
            *TARGETS,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"mypy failed:\n{result.stdout}\n{result.stderr}"
