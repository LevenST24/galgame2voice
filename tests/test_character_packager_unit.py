"""Unit tests for scripts/tools/character_packager.py."""

import json
from pathlib import Path
from types import SimpleNamespace
import zipfile

import pytest

from scripts.tools import character_packager as cp


def _write_manifest(char_dir: Path, name: str = "TestChar") -> None:
    char_dir.mkdir(parents=True, exist_ok=True)
    (char_dir / "manifest.json").write_text(
        json.dumps({"name": name, "emotions": {"happy": {"audio": "happy.wav"}}}),
        encoding="utf-8",
    )


class TestHelpers:
    @pytest.mark.parametrize("rel,expected", [
        (Path("manifest.json"), False),
        (Path("audio/happy.wav"), False),
        (Path("__pycache__/mod.py"), True),
        (Path(".pytest_cache/v/cache"), True),
        (Path(".DS_Store"), True),
        (Path("Thumbs.db"), True),
        (Path(".git/HEAD"), True),
        (Path(".gitignore"), True),
        (Path("sub/mod.pyc"), True),
        (Path("sub/data.tmp"), True),
    ])
    def test_should_ignore(self, rel, expected):
        assert cp.should_ignore(rel) is expected

    def test_behavior_archive_name(self):
        assert cp._behavior_archive_name(Path("Behavior.JSON")) == cp.BEHAVIOR_FILENAME
        assert cp._behavior_archive_name(Path("behavior.json")) == cp.BEHAVIOR_FILENAME
        assert cp._behavior_archive_name(Path("sub/Behavior.JSON")) == "sub\\Behavior.JSON" or (
            cp._behavior_archive_name(Path("sub/Behavior.JSON")) == "sub/Behavior.JSON"
        )


class TestCmdValidate:
    def test_missing_directory_returns_1(self, tmp_path):
        assert cp.cmd_validate(tmp_path / "nonexistent") == 1

    def test_valid_package_with_and_without_behavior(self, tmp_path, monkeypatch):
        char_dir = tmp_path / "char"
        _write_manifest(char_dir)

        monkeypatch.setattr(cp, "validate_character_package", lambda _d: (True, []))
        monkeypatch.setattr(cp, "validate_behavior_file", lambda _d: (None, None, None))
        assert cp.cmd_validate(char_dir) == 0

        fake_cfg = SimpleNamespace(
            positive_keywords=["a"],
            negative_keywords=[],
            easter_eggs=[],
            relationship_stages=[],
            milestones=[],
        )
        monkeypatch.setattr(
            cp,
            "validate_behavior_file",
            lambda _d: (fake_cfg, char_dir / cp.BEHAVIOR_FILENAME, None),
        )
        assert cp.cmd_validate(char_dir) == 0

    def test_invalid_package_or_behavior_returns_1(self, tmp_path, monkeypatch):
        char_dir = tmp_path / "char"
        _write_manifest(char_dir)

        monkeypatch.setattr(cp, "validate_character_package", lambda _d: (False, ["bad manifest"]))
        monkeypatch.setattr(cp, "validate_behavior_file", lambda _d: (None, None, None))
        assert cp.cmd_validate(char_dir) == 1

        monkeypatch.setattr(cp, "validate_character_package", lambda _d: (True, []))
        monkeypatch.setattr(
            cp,
            "validate_behavior_file",
            lambda _d: (None, char_dir / cp.BEHAVIOR_FILENAME, "invalid json"),
        )
        assert cp.cmd_validate(char_dir) == 1


class TestCmdPack:
    def test_pack_aborts_on_validation_failure_unless_forced(self, tmp_path, monkeypatch):
        char_dir = tmp_path / "char"
        _write_manifest(char_dir)
        out_zip = tmp_path / "out.zip"

        monkeypatch.setattr(cp, "validate_character_package", lambda _d: (False, ["err"]))
        monkeypatch.setattr(cp, "validate_behavior_file", lambda _d: (None, None, "bad behavior"))
        assert cp.cmd_pack(char_dir, out_zip, force=False) == 1
        assert not out_zip.exists()

        assert cp.cmd_pack(char_dir, out_zip, force=True) == 0
        assert out_zip.is_file()

    def test_pack_ignores_junk_self_and_canonicalizes_behavior(self, tmp_path, monkeypatch):
        char_dir = tmp_path / "char"
        _write_manifest(char_dir)
        (char_dir / "Behavior.JSON").write_text("{}", encoding="utf-8")
        (char_dir / "__pycache__").mkdir()
        (char_dir / "__pycache__" / "x.pyc").write_bytes(b"123")
        (char_dir / "note.tmp").write_text("tmp", encoding="utf-8")
        out_zip = char_dir / "self.zip"

        monkeypatch.setattr(cp, "validate_character_package", lambda _d: (True, []))
        monkeypatch.setattr(cp, "validate_behavior_file", lambda _d: (None, None, None))
        assert cp.cmd_pack(char_dir, out_zip, force=False) == 0

        with zipfile.ZipFile(out_zip, "r") as zf:
            names = set(zf.namelist())
        assert "manifest.json" in names
        assert cp.BEHAVIOR_FILENAME in names
        assert "Behavior.JSON" not in names
        assert "self.zip" not in names
        assert "note.tmp" not in names
        assert not any("__pycache__" in n for n in names)


class TestCmdInstall:
    def test_missing_zip_returns_1(self, tmp_path):
        assert cp.cmd_install(tmp_path / "missing.zip", tmp_path / "target") == 1

    def test_zip_slip_rejected(self, tmp_path):
        zip_path = tmp_path / "slip.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("../evil.txt", "pwned")
        assert cp.cmd_install(zip_path, tmp_path / "target") == 1

    def test_missing_manifest_rejected(self, tmp_path):
        zip_path = tmp_path / "no_manifest.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("readme.txt", "hi")
        assert cp.cmd_install(zip_path, tmp_path / "target") == 1

    def test_validation_failure_and_force_install(self, tmp_path, monkeypatch):
        zip_path = tmp_path / "pkg.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("manifest.json", json.dumps({"name": "Natsume"}))
            zf.writestr("Behavior.JSON", "{}")

        target_dir = tmp_path / "characters"
        monkeypatch.setattr(cp, "validate_character_package", lambda _d: (False, ["bad"]))
        monkeypatch.setattr(cp, "validate_behavior_file", lambda _d: (None, None, "bad behavior"))
        assert cp.cmd_install(zip_path, target_dir, force=False) == 1

        cleared = []
        monkeypatch.setattr(cp, "clear_behavior_config_cache", lambda: cleared.append(True))
        assert cp.cmd_install(zip_path, target_dir, force=True) == 0
        installed_dir = target_dir / "Natsume"
        assert (installed_dir / "manifest.json").is_file()
        assert (installed_dir / cp.BEHAVIOR_FILENAME).is_file()
        assert cleared == [True]

    def test_malformed_manifest_even_when_forced_returns_1(self, tmp_path, monkeypatch):
        zip_path = tmp_path / "bad_json.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("manifest.json", "{not valid json")
        monkeypatch.setattr(cp, "validate_behavior_file", lambda _d: (None, None, None))
        assert cp.cmd_install(zip_path, tmp_path / "target", force=True) == 1
