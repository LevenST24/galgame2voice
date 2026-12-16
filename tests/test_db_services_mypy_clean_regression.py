import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

TARGET_FILES = (
    "galgame2voice/database/commit_hooks.py",
    "galgame2voice/database/crud_modules/voice_profiles.py",
    "galgame2voice/services/metrics_collector.py",
    "galgame2voice/services/audio_cleaner.py",
)


def test_db_services_mypy_clean_regression(tmp_path: Path) -> None:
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
        check=False,
    )
    assert result.returncode == 0, f"mypy failed:\n{result.stdout}\n{result.stderr}"
