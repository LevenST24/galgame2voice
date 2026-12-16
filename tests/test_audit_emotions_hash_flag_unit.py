from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

from scripts.tools.audit_character_emotions import md5_file

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_md5_file_returns_exact_hex_digest(tmp_path: Path) -> None:
    sample = tmp_path / "sample.bin"
    payload = b"galgame2voice-emotion-audio-sample"
    sample.write_bytes(payload)

    expected = hashlib.md5(payload, usedforsecurity=False).hexdigest()
    assert md5_file(sample) == expected


def test_audit_character_emotions_passes_ruff_s324() -> None:
    target = REPO_ROOT / "scripts" / "tools" / "audit_character_emotions.py"
    result = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--select=S324", str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"ruff S324 failed:\n{result.stdout}\n{result.stderr}"
