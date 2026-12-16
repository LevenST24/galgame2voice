from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SECURITY_MODULES = [
    "galgame2voice/security/rate_limit.py",
    "galgame2voice/security/auth.py",
    "galgame2voice/security/media_urls.py",
]


def test_security_modules_pass_ruff_typing_and_sim105() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            "--no-cache",
            "--select=F,UP006,UP012,UP035,UP045,SIM105",
            *SECURITY_MODULES,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"ruff failed:\n{result.stdout}\n{result.stderr}"


def test_security_modules_pass_mypy(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--cache-dir",
            str(tmp_path / "mypy-cache"),
            "--follow-imports=silent",
            *SECURITY_MODULES,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"mypy failed:\n{result.stdout}\n{result.stderr}"
