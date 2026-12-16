import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from galgame2voice.services import character_package
from galgame2voice.services.character_package import CharacterPackage

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_ruff_hygiene_switching_and_package():
    targets = [
        "galgame2voice/services/gpt_sovits_switching.py",
        "galgame2voice/services/character_package.py",
    ]
    result = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--select=E,F,SIM102,RUF005", "--ignore=E501", *targets],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"ruff failed:\n{result.stdout}\n{result.stderr}"


def test_character_package_authorized_roots_resolution(tmp_path, monkeypatch):
    pkg_dir = tmp_path / "pkg"
    pkg_dir.mkdir()
    char_dir = tmp_path / "characters"
    char_dir.mkdir()
    extra_root = tmp_path / "extra_root"
    extra_root.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    extra_file = extra_root / "voice.wav"
    extra_file.write_bytes(b"RIFF")
    outside_file = outside_dir / "secret.wav"
    outside_file.write_bytes(b"RIFF")

    fake_settings = SimpleNamespace(
        project_root=tmp_path,
        audio_dir=tmp_path / "audio",
        characters_dir=char_dir,
    )
    monkeypatch.setattr(character_package, "get_settings", lambda: fake_settings)
    monkeypatch.setattr(character_package, "get_authorized_roots", lambda: [extra_root])

    pkg = CharacterPackage(pkg_dir, manifest=SimpleNamespace(system_prompt=""))

    resolved, ambiguous = pkg.find_audio_path(str(extra_file))
    assert resolved == extra_file.resolve()
    assert ambiguous is False

    denied, denied_ambiguous = pkg.find_audio_path(str(outside_file))
    assert denied is None
    assert denied_ambiguous is False
