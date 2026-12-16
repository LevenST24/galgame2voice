from __future__ import annotations

from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent

TARGET_FILES = [
    "galgame2voice/services/gpt_sovits_payload.py",
    "galgame2voice/services/chat_pipelines/llm_pipeline.py",
    "galgame2voice/services/chat_pipelines/emotion_continuity.py",
    "galgame2voice/services/chat_pipelines/stream_persist_policy.py",
    "scripts/dev_standins.py",
]


def test_remaining_up_hygiene_ruff() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            "--select=F,UP,C4,PIE,RET505,SIM102,SIM105",
            *TARGET_FILES,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"ruff failed:\n{result.stdout}\n{result.stderr}"


def test_remaining_up_hygiene_mypy() -> None:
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
    assert result.returncode == 0, f"mypy failed:\n{result.stdout}\n{result.stderr}"
