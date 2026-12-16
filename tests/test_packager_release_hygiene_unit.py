from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from scripts.package_release import should_include
from scripts.tools.character_packager import should_ignore

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_package_release_should_include_hidden_temp_and_demo_paths() -> None:
    assert should_include(Path("galgame2voice/app.py")) is True
    assert should_include(Path("galgame2voice/.hidden/mod.py")) is False
    assert should_include(Path("galgame2voice/pytest-of-user/mod.py")) is False
    assert should_include(Path("galgame2voice/g2v_cap_123/mod.py")) is False
    assert should_include(Path("galgame2voice/static/demo/audio/sample.mp3")) is True
    assert should_include(Path("galgame2voice/audio/sample.wav")) is False


def test_character_packager_should_ignore_pyc_tmp_and_hidden() -> None:
    assert should_ignore(Path("emotions/happy.pyc")) is True
    assert should_ignore(Path("emotions/happy.tmp")) is True
    assert should_ignore(Path(".git/HEAD")) is True
    assert should_ignore(Path("manifest.json")) is False


def test_ruff_pie810_ret505_passes_on_packager_scripts() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            "--select=E,F,PIE810,RET505",
            "scripts/package_release.py",
            "scripts/tools/character_packager.py",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
