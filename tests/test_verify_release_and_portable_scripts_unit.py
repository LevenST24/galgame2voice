"""Unit tests for scripts/verify_release_version.py and scripts/verify_windows_portable.py."""

import hashlib
import json
from pathlib import Path
import sys
import zipfile

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from verify_release_version import verify_release_version  # noqa: E402
from verify_windows_portable import verify_archive  # noqa: E402


def _create_version_tree(
    root: Path,
    *,
    pyproject_version: str = "1.2.3",
    init_version: str = "1.2.3",
    frontend_version: str = "1.2.3",
    changelog: str = "# Changelog\n\n## [1.2.3] - 2026-01-01\n- Release\n",
) -> None:
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "galgame2voice"\nversion = "{pyproject_version}"\n',
        encoding="utf-8",
    )
    (root / "galgame2voice").mkdir(parents=True, exist_ok=True)
    (root / "galgame2voice" / "__init__.py").write_text(
        f'__version__ = "{init_version}"\n',
        encoding="utf-8",
    )
    (root / "frontend").mkdir(parents=True, exist_ok=True)
    (root / "frontend" / "package.json").write_text(
        json.dumps({"name": "frontend", "version": frontend_version}),
        encoding="utf-8",
    )
    (root / "CHANGELOG.md").write_text(changelog, encoding="utf-8")


def test_verify_release_version_passes_when_all_match(tmp_path: Path):
    _create_version_tree(tmp_path)
    assert verify_release_version(tmp_path) == "1.2.3"
    assert verify_release_version(tmp_path, release_tag="v1.2.3") == "1.2.3"


def test_verify_release_version_fails_on_metadata_mismatch(tmp_path: Path):
    _create_version_tree(tmp_path, frontend_version="1.2.4")
    with pytest.raises(ValueError, match="Version mismatch"):
        verify_release_version(tmp_path)


def test_verify_release_version_fails_on_release_tag_mismatch(tmp_path: Path):
    _create_version_tree(tmp_path)
    with pytest.raises(ValueError, match="Release tag mismatch"):
        verify_release_version(tmp_path, release_tag="v9.9.9")


def test_verify_release_version_fails_when_changelog_section_missing(tmp_path: Path):
    _create_version_tree(tmp_path, changelog="# Changelog\n\n## [1.0.0]\n")
    with pytest.raises(ValueError, match=r"CHANGELOG\.md has no"):
        verify_release_version(tmp_path, release_tag="v1.2.3")


def _write_portable_fixture(
    tmp_path: Path,
    *,
    entries: dict[str, bytes] | None = None,
    duplicate_case_entry: bool = False,
    bad_checksum: bool = False,
) -> tuple[Path, Path]:
    project_root = tmp_path / "repo"
    static_dir = project_root / "galgame2voice" / "static"
    built_dir = project_root / "frontend" / "dist"
    docs_dir = project_root / "docs"
    for d in (static_dir / "assets", built_dir / "assets", docs_dir):
        d.mkdir(parents=True, exist_ok=True)

    index_bytes = b"<html>ok</html>"
    asset_bytes = b"console.log(1);"
    guide_bytes = b"# Portable Guide\n"

    (static_dir / "index.html").write_bytes(index_bytes)
    (static_dir / "assets" / "app.js").write_bytes(asset_bytes)
    (built_dir / "index.html").write_bytes(index_bytes)
    (built_dir / "assets" / "app.js").write_bytes(asset_bytes)
    (docs_dir / "WINDOWS_PORTABLE.md").write_bytes(guide_bytes)

    default_entries: dict[str, bytes] = {
        "Galgame2Voice/Galgame2Voice.exe": b"exe",
        "Galgame2Voice/启动.bat": b"@echo off",
        "Galgame2Voice/数据恢复.bat": b"@echo off",
        "Galgame2Voice/tools/ffmpeg.exe": b"ffmpeg",
        "Galgame2Voice/LICENSE": b"MIT",
        "Galgame2Voice/使用说明.md": guide_bytes,
        "Galgame2Voice/_internal/python311.dll": b"dll",
        "Galgame2Voice/data/.keep": b"",
        "Galgame2Voice/audio/.keep": b"",
        "Galgame2Voice/logs/.keep": b"",
        "Galgame2Voice/characters/.keep": b"",
        "Galgame2Voice/backgrounds/.keep": b"",
        "Galgame2Voice/galgame2voice/static/index.html": index_bytes,
        "Galgame2Voice/galgame2voice/static/assets/app.js": asset_bytes,
    }
    if entries is not None:
        default_entries = entries

    archive = tmp_path / "Galgame2Voice.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        for name, data in default_entries.items():
            bundle.writestr(name, data)
        if duplicate_case_entry:
            bundle.writestr("Galgame2Voice/license", b"dup")

    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    if bad_checksum:
        checksum = "0" * 64
    archive.with_suffix(".zip.sha256").write_text(f"{checksum}  Galgame2Voice.zip\n", encoding="utf-8")
    return archive, project_root


def test_verify_archive_passes_for_valid_bundle(tmp_path: Path):
    archive, project_root = _write_portable_fixture(tmp_path)
    result = verify_archive(archive, project_root=project_root, require_vite_dist=True)
    assert result["frontend_matches_deployed_static"] is True
    assert result["frontend_matches_zip_and_dist"] is True
    assert result["empty_user_folders"] is True
    assert result["no_user_secrets_or_models"] is True


def test_verify_archive_fails_on_checksum_mismatch(tmp_path: Path):
    archive, project_root = _write_portable_fixture(tmp_path, bad_checksum=True)
    with pytest.raises(ValueError, match="checksum"):
        verify_archive(archive, project_root=project_root)


def test_verify_archive_fails_on_case_insensitive_duplicate_entry(tmp_path: Path):
    archive, project_root = _write_portable_fixture(tmp_path, duplicate_case_entry=True)
    with pytest.raises(ValueError, match="Duplicate Windows ZIP entries"):
        verify_archive(archive, project_root=project_root)


def test_verify_archive_fails_on_user_secret_or_model_file(tmp_path: Path):
    archive, project_root = _write_portable_fixture(tmp_path)
    with zipfile.ZipFile(archive, "a") as bundle:
        bundle.writestr("Galgame2Voice/.env", b"SECRET=1")
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(".zip.sha256").write_text(f"{checksum}  Galgame2Voice.zip\n", encoding="utf-8")

    with pytest.raises(ValueError, match="User data or model included"):
        verify_archive(archive, project_root=project_root)


def test_verify_archive_fails_on_non_keep_file_in_user_folder(tmp_path: Path):
    archive, project_root = _write_portable_fixture(tmp_path)
    with zipfile.ZipFile(archive, "a") as bundle:
        bundle.writestr("Galgame2Voice/data/extra.txt", b"unexpected")
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(".zip.sha256").write_text(f"{checksum}  Galgame2Voice.zip\n", encoding="utf-8")

    with pytest.raises(ValueError, match=r"Release data/ must contain only \.keep"):
        verify_archive(archive, project_root=project_root)
