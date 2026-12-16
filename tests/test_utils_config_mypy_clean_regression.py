from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

TARGET_FILES = [
    "galgame2voice/utils/audio_concat.py",
    "galgame2voice/utils/stage_direction_emotion.py",
    "galgame2voice/config.py",
    "galgame2voice/adapters/llm/moonshot_adapter.py",
]


def test_utils_config_moonshot_mypy_clean(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--cache-dir",
            str(tmp_path / "mypy-cache"),
            "--follow-imports=silent",
            *TARGET_FILES,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, f"mypy failed:\n{result.stdout}\n{result.stderr}"
