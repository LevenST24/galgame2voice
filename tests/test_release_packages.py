"""What ends up in the downloads: complete, and never with anybody's private files in them."""

import hashlib
from importlib.metadata import PackagePath
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock
import zipfile

import pytest

from scripts import build_windows_portable, package_release
from scripts.verify_release_version import verify_release_version
from scripts.verify_windows_portable import verify_archive

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = [
    "README.md", "LICENSE", "SECURITY.md", ".env.example", "requirements.txt", "启动.bat", "galgame2voice/main.py",
    "galgame2voice/static/index.html", "galgame2voice/static/assets/index-public.js",
    "galgame2voice/static/demo/audio/hello.mp3", "frontend/package.json", "frontend/src/main.js",
    "frontend/public/demo/portrait.webp", "frontend/public/app/manifest.json", "galgame2voice/static/app/icon-512.png",
    "scripts/run_server.py", "scripts/g2v_dist/README.md",
    "tests/test_example.py", "docs/WINDOWS_PORTABLE.md", "docs/licenses/FFmpeg-LICENSE.txt",
]
PRIVATE = [
    ".env", ".aws/credentials", ".claude/settings.json", ".ssh/id_ed25519", "private-notes.md", "export.json",
    "data/settings.json", "data/.master_key", "data/.console_token", "data/engine_cache/tts_infer.yaml",
    "characters/Demo/manifest.json", "characters/Demo/portrait.webp", "characters/Demo/tiny.ckpt", "models/tiny.pth",
    "audio/references/Demo/voice.ogg", "skins/Demo/theme.json", "backgrounds/Demo/background.webp", "logs/output.txt",
    "galgame2voice/static/characters/Demo/manifest.json", "galgame2voice/static/assets/characters/Demo/portrait.webp",
    "galgame2voice/static/old-page.js", "frontend/public/app/photo.png", "galgame2voice/static/assets/photo.webp", "frontend/public/photo.webp",
    "docs/notes.txt", "frontend/.env.local", "frontend/node_modules/demo/index.js", "frontend/dist/assets/old.js",
    "scripts/local-config.json", "scripts/debug_notes.py", "tests/.env.production", "docs/draft.docx",
]


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A checkout with everything that ships and everything a developer or player may have lying in it."""
    root = tmp_path / "project"
    for name in PUBLIC + PRIVATE:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("PRIVATE_SENTINEL" if name in PRIVATE else name, encoding="utf-8")
    (root / "pyproject.toml").write_text('[project]\nname = "galgame2voice"\nversion = "1.2.3"\n', encoding="utf-8")
    monkeypatch.setattr(package_release, "PROJECT_ROOT", root)
    monkeypatch.setattr(build_windows_portable, "PROJECT_ROOT", root)
    return root


def test_source_download_has_the_program_and_nothing_private(project, monkeypatch):
    try:
        (project / "scripts" / "linked.py").symlink_to(project / "data" / "settings.json")
    except OSError:
        pass  # Windows needs a privilege for links
    archive = package_release.build_release_zip()
    assert archive.name == "galgame2voice-v1.2.3.zip"
    checksum = archive.with_suffix(".zip.sha256")
    assert checksum.read_text(encoding="utf-8").split()[0] == hashlib.sha256(archive.read_bytes()).hexdigest()
    with zipfile.ZipFile(archive) as bundle:
        names = {name.removeprefix("galgame2voice-v1.2.3/") for name in bundle.namelist()}
        assert not any(b"PRIVATE_SENTINEL" in bundle.read(name) for name in bundle.namelist())
    empty = {f"{name}/.keep" for name in ("audio", "data", "logs", "characters")}
    assert names == {*PUBLIC, "pyproject.toml", *empty}
    assert not any(package_release.should_include(Path(name)) for name in (*PRIVATE, "../outside.py"))

    before = archive.read_bytes()
    monkeypatch.setattr(zipfile.ZipFile, "write", MagicMock(side_effect=OSError("synthetic interrupted build")))
    with pytest.raises(OSError):
        package_release.build_release_zip()
    assert archive.read_bytes() == before and not list(archive.parent.glob(".g2v-*"))


def test_source_download_needs_a_version_and_a_built_page(project):
    with pytest.raises(ValueError, match="filename-safe"):
        package_release.build_release_zip("../bad")
    (project / "galgame2voice" / "static" / "index.html").unlink()
    with pytest.raises(RuntimeError, match="index.html is missing"):
        package_release.build_release_zip()
    (project / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Could not determine version"):
        package_release.build_release_zip()


@pytest.fixture
def portable(project, tmp_path):
    """Pack the portable folder; extra files can be added or existing ones left out."""
    folder = tmp_path / "Galgame2Voice"
    (folder / "_internal").mkdir(parents=True)
    for name in ("Galgame2Voice.exe", "_internal/python312.dll", "_internal/_cffi_backend.cp312-win_amd64.pyd"):
        (folder / name).write_bytes(b"built")
    (tmp_path / "ffmpeg-win64.exe").write_bytes(b"ffmpeg")
    shutil.copytree(project / "galgame2voice" / "static", project / "frontend" / "dist", dirs_exist_ok=True)
    for tree in (project / "galgame2voice" / "static", project / "frontend" / "dist"):
        shutil.rmtree(tree / "assets" / "characters")
        (tree / "assets" / "photo.webp").unlink()
    suffixes = [".cp312-win_amd64.pyd", ".pyd"]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(build_windows_portable.importlib.machinery, "EXTENSION_SUFFIXES", suffixes)
        build_windows_portable.assemble_portable_files(folder, tmp_path / "ffmpeg-win64.exe")
    archive = tmp_path / "portable.zip"

    def pack(add=(), leave_out=None):
        if leave_out:
            (folder / leave_out).unlink()
        build_windows_portable.write_zip(folder, archive)
        with zipfile.ZipFile(archive, "a") as bundle:
            for name in add:
                bundle.writestr(name, b"added")
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        archive.with_suffix(".zip.sha256").write_text(digest, encoding="utf-8")
        return archive

    pack.folder = folder
    return pack


def test_portable_download_is_complete_and_passes_the_release_check(project, portable):
    archive = portable()
    result = verify_archive(archive, project)
    assert result["empty_user_folders"] and result["no_user_secrets_or_models"]
    assert result["frontend_matches_zip_and_dist"]
    with zipfile.ZipFile(archive) as bundle:
        assert not any(b"PRIVATE_SENTINEL" in bundle.read(name) for name in bundle.namelist())
        assert "Galgame2Voice/_internal/_cffi_backend.pyd" in bundle.namelist()  # Windows' path limit
    start = (portable.folder / "启动.bat").read_bytes()
    assert b"GALGAME2VOICE_BATCH_PAUSES=1" in start and b"\n" not in start.replace(b"\r\n", b"")
    (project / "frontend" / "dist" / "index.html").write_text("newer build", encoding="utf-8")
    assert not verify_archive(archive, project, require_vite_dist=False)["frontend_matches_zip_and_dist"]
    with pytest.raises(ValueError, match="differs from Vite build"):
        verify_archive(archive, project)
    archive.with_suffix(".zip.sha256").write_text("0" * 64, encoding="utf-8")
    with pytest.raises(ValueError, match="checksum"):
        verify_archive(archive, project)


@pytest.mark.parametrize(("name", "message"), [
    ("Galgame2Voice/.ENV", "User data"),
    ("Galgame2Voice/_internal/model.ckpt", "User data"),
    ("Galgame2Voice/characters/Demo/portrait.webp", "only .keep"),
    ("Galgame2Voice/../outside", "Unsafe"),
    ("Galgame2Voice/license", "Duplicate"),
    ("Galgame2Voice/_internal/ffmpeg-win64.exe", "FFmpeg"),
    ("Galgame2Voice/galgame2voice/static/assets/old.js", "static assets differ"),
])
def test_release_check_refuses_files_that_must_not_ship(project, portable, name, message):
    with pytest.raises(ValueError, match=message):
        verify_archive(portable(add=[name]), project)


@pytest.mark.parametrize(("name", "message"), [
    ("启动.bat", "files missing"), ("tools/ffmpeg.exe", "FFmpeg"), ("_internal/python312.dll", "DLL is missing"),
])
def test_release_check_refuses_an_incomplete_download(project, portable, name, message):
    with pytest.raises(ValueError, match=message):
        verify_archive(portable(leave_out=name), project)


def test_licenses_travel_with_the_program(project, tmp_path, monkeypatch):
    for name in ("LICENSE", "python/LICENSE.txt", "code.py"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(name, encoding="utf-8")
    package = SimpleNamespace(metadata={"Name": "demo pkg"}, version="1.0",
                              files=[PackagePath(r"demo-1.0.dist-info\LICENSE"), PackagePath("code.py")],
                              locate_file=lambda relative: tmp_path / re.split(r"[\\/]", str(relative))[-1])
    monkeypatch.setattr("importlib.metadata.distributions", lambda: [package])
    monkeypatch.setattr(sys, "base_prefix", str(tmp_path / "python"))
    target = tmp_path / "licenses"
    build_windows_portable.copy_runtime_licenses(target)
    build_windows_portable.copy_project_licenses(target)
    shipped = {file.relative_to(target).as_posix() for file in target.rglob("*") if file.is_file()}
    assert shipped == {"demo_pkg-1.0/LICENSE", "Python-LICENSE.txt", "FFmpeg-LICENSE.txt"}


@pytest.mark.parametrize(("change", "message"), [
    (None, None),
    (("galgame2voice/__init__.py", '__version__ = "9.9.9"\n'), "Version mismatch"),
    (("frontend/package.json", '{"version": "9.9.9"}'), "Version mismatch"),
    (("CHANGELOG.md", "## [1.0.0]\n"), "has no"),
    ("v1.2.4", "Release tag mismatch"),
])
def test_release_stops_when_the_version_is_not_the_same_everywhere(project, change, message):
    files = {"galgame2voice/__init__.py": '__version__ = "1.2.3"\n', "CHANGELOG.md": "## [1.2.3]\n- Notes\n",
             "frontend/package.json": json.dumps({"version": "1.2.3"})}
    files.update([change] if isinstance(change, tuple) else [])
    for name, text in files.items():
        (project / name).write_text(text, encoding="utf-8")
    tag = change if isinstance(change, str) else "v1.2.3"
    if message is None:
        assert verify_release_version(project, release_tag=tag) == verify_release_version(project) == "1.2.3"
    else:
        with pytest.raises(ValueError, match=message):
            verify_release_version(project, release_tag=tag)


@pytest.mark.parametrize(("configured", "expected"), [(None, "0"), ("1", "1")])
def test_container_asks_for_a_token_unless_told_otherwise(monkeypatch, configured, expected):
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", configured or "")
    if configured is None:
        monkeypatch.delenv("GALGAME2VOICE_AUTH_DISABLED")
    seen = []

    class Main:
        @property
        def run(self):  # importing the real module already reads the setting
            seen.append(os.environ["GALGAME2VOICE_AUTH_DISABLED"])
            return lambda: seen.append("run")

    monkeypatch.setitem(sys.modules, "galgame2voice.main", Main())
    runpy.run_path(str(ROOT / "scripts" / "run_container.py"), run_name="__main__")
    assert seen == [expected, "run"]


@pytest.mark.requires_piped_subprocess
@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch files")
def test_batch_files_explain_a_start_that_cannot_work(portable, tmp_path):
    def double_click(folder, name):
        environment = {**os.environ, "PATH": str(Path(os.environ["SYSTEMROOT"]) / "System32")}
        return subprocess.run(["cmd.exe", "/d", "/c", "call", str(folder / name)], cwd=folder, env=environment,
                              input="", capture_output=True, encoding="utf-8", errors="replace", timeout=30).stdout

    alone = tmp_path / "Temp (1)"  # double-clicked inside the zip window
    alone.mkdir()
    for name in ("启动.bat", "数据恢复.bat"):
        shutil.copy2(portable.folder / name, alone / name)
        assert "全部解压" in double_click(alone, name)
        # Without its Python DLL the program ends with -1 before any of our code runs.
        script = re.sub(r'^"%~dp0Galgame2Voice.exe".*$', "cmd.exe /d /c exit /b -1",
                        (portable.folder / name).read_text(encoding="utf-8"), flags=re.MULTILINE)
        (portable.folder / name).write_text(script, encoding="utf-8", newline="\r\n")
        assert "路径" in double_click(portable.folder, name)
    shutil.copy2(ROOT / "启动.bat", alone / "source.bat")  # the source download on a PC without Python
    assert "windows-x64" in double_click(alone, "source.bat")
