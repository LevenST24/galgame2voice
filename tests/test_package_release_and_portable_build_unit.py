"""Unit tests for scripts.package_release and scripts.build_windows_portable."""

from __future__ import annotations

import hashlib
from pathlib import Path
import zipfile

import pytest

from scripts import build_windows_portable, package_release


def test_read_project_version_from_pyproject(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "galgame2voice"\nversion = "3.11.1"\n', encoding="utf-8")
    monkeypatch.setattr(package_release, "PROJECT_ROOT", tmp_path)
    assert package_release.read_project_version() == "3.11.1"


def test_read_project_version_raises_when_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "galgame2voice"\n', encoding="utf-8")
    monkeypatch.setattr(package_release, "PROJECT_ROOT", tmp_path)
    with pytest.raises(RuntimeError, match="Could not determine version"):
        package_release.read_project_version()


@pytest.mark.parametrize(
    ("rel_path", "expected"),
    [
        (Path("README.md"), True),
        (Path("pyproject.toml"), True),
        (Path("unknown_root.txt"), False),
        (Path(".."), False),
        (Path("galgame2voice/app.py"), True),
        (Path("galgame2voice/app.pyc"), False),
        (Path("galgame2voice/static/index.html"), True),
        (Path("galgame2voice/static/assets/app.js"), True),
        (Path("galgame2voice/static/assets/app.png"), False),
        (Path("galgame2voice/static/demo/audio/line.mp3"), True),
        (Path("galgame2voice/data/galgame2voice.db"), False),
        (Path("galgame2voice/.hidden.py"), False),
        (Path("galgame2voice/_probe_check.py"), False),
        (Path("scripts/package_release.py"), True),
        (Path("scripts/g2v_dist/README.md"), True),
        (Path("scripts/g2v_dist/other.txt"), False),
        (Path("docs/GUIDE.md"), True),
        (Path("docs/licenses/ffmpeg.txt"), True),
        (Path("frontend/package.json"), True),
        (Path("frontend/src/main.js"), True),
        (Path("tests/test_example.py"), True),
    ],
)
def test_should_include_manifest_rules(rel_path: Path, expected: bool) -> None:
    assert package_release.should_include(rel_path) is expected


def test_build_release_zip_validates_version_and_static_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(package_release, "PROJECT_ROOT", tmp_path)
    with pytest.raises(ValueError, match="filename-safe"):
        package_release.build_release_zip("../bad")

    with pytest.raises(RuntimeError, match="index.html is missing"):
        package_release.build_release_zip("1.0.0")


def test_build_release_zip_writes_archive_and_sha256(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "README.md").write_text("# Galgame2Voice\n", encoding="utf-8")
    static_dir = tmp_path / "galgame2voice" / "static"
    static_dir.mkdir(parents=True)
    (static_dir / "index.html").write_text("<html></html>", encoding="utf-8")
    (tmp_path / "galgame2voice" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "galgame2voice" / "data").mkdir()
    (tmp_path / "galgame2voice" / "data" / "secret.db").write_text("ignored", encoding="utf-8")

    monkeypatch.setattr(package_release, "PROJECT_ROOT", tmp_path)
    archive = package_release.build_release_zip("1.2.3")

    assert archive == tmp_path / "dist" / "galgame2voice-v1.2.3.zip"
    assert archive.is_file()
    checksum_file = archive.with_suffix(".zip.sha256")
    assert checksum_file.is_file()
    expected_digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert checksum_file.read_text(encoding="utf-8").strip() == f"{expected_digest}  {archive.name}"

    with zipfile.ZipFile(archive, "r") as bundle:
        names = set(bundle.namelist())
    assert "galgame2voice-v1.2.3/README.md" in names
    assert "galgame2voice-v1.2.3/galgame2voice/static/index.html" in names
    assert "galgame2voice-v1.2.3/galgame2voice/__init__.py" in names
    assert "galgame2voice-v1.2.3/galgame2voice/data/secret.db" not in names


def test_copy_project_licenses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(build_windows_portable, "PROJECT_ROOT", tmp_path)
    dest = tmp_path / "out_licenses"
    build_windows_portable.copy_project_licenses(dest)
    assert dest.is_dir()
    assert list(dest.iterdir()) == []

    licenses_dir = tmp_path / "docs" / "licenses"
    licenses_dir.mkdir(parents=True)
    (licenses_dir / "ffmpeg.txt").write_text("LGPL", encoding="utf-8")
    (licenses_dir / "ignore.md").write_text("skip", encoding="utf-8")

    build_windows_portable.copy_project_licenses(dest)
    assert (dest / "ffmpeg.txt").read_text(encoding="utf-8") == "LGPL"
    assert not (dest / "ignore.md").exists()


def test_assemble_portable_files_and_write_zip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / "proj"
    (project / "galgame2voice" / "static" / "assets").mkdir(parents=True)
    (project / "galgame2voice" / "static" / "index.html").write_text("<html></html>", encoding="utf-8")
    (project / "galgame2voice" / "static" / "assets" / "app.js").write_text("console.log(1);", encoding="utf-8")
    (project / "docs").mkdir(parents=True)
    (project / "docs" / "WINDOWS_PORTABLE.md").write_text("Portable Guide", encoding="utf-8")
    for name in ("LICENSE", "SECURITY.md", ".env.example"):
        (project / name).write_text(name, encoding="utf-8")

    ffmpeg_bin = tmp_path / "ffmpeg-win64.exe"
    ffmpeg_bin.write_bytes(b"MZ")

    monkeypatch.setattr(build_windows_portable, "PROJECT_ROOT", project)

    staging_folder = tmp_path / "staging" / "Galgame2Voice"
    staging_folder.mkdir(parents=True)
    build_windows_portable.assemble_portable_files(staging_folder, ffmpeg_bin)

    assert (staging_folder / "tools" / "ffmpeg.exe").read_bytes() == b"MZ"
    assert (staging_folder / "使用说明.md").read_text(encoding="utf-8") == "Portable Guide"
    for empty_dir in build_windows_portable.PORTABLE_EMPTY_RUNTIME_DIRS:
        assert (staging_folder / empty_dir).is_dir()

    start_bat = (staging_folder / "启动.bat").read_bytes()
    assert b"\r\n" in start_bat
    assert b"GALGAME2VOICE_BATCH_PAUSES=1" in start_bat
    assert (staging_folder / "数据恢复.bat").is_file()

    archive = tmp_path / "portable.zip"
    build_windows_portable.write_zip(staging_folder, archive)
    with zipfile.ZipFile(archive, "r") as bundle:
        names = set(bundle.namelist())
    assert "Galgame2Voice/tools/ffmpeg.exe" in names
    assert "Galgame2Voice/启动.bat" in names
    for empty_dir in build_windows_portable.PORTABLE_EMPTY_RUNTIME_DIRS:
        assert f"Galgame2Voice/{empty_dir}/.keep" in names
