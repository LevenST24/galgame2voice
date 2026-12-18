"""Unit tests for launcher_address, verify_release_version, and verify_windows_portable."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import socket
import zipfile

import pytest

from scripts import launcher_address, verify_release_version, verify_windows_portable


class TestBrowserHosts:
    @pytest.mark.parametrize(
        ("bind_host", "expected"),
        [
            ("0.0.0.0", ("127.0.0.1", "127.0.0.1")),
            ("::", ("::1", "[::1]")),
            ("192.168.1.10", ("192.168.1.10", "192.168.1.10")),
            ("::1", ("::1", "[::1]")),
        ],
    )
    def test_browser_hosts(self, bind_host: str, expected: tuple[str, str]) -> None:
        assert launcher_address.browser_hosts(bind_host) == expected


class TestUsableIpv4:
    @pytest.mark.parametrize("addr", ["192.168.1.5", "10.0.0.2", "172.16.0.1"])
    def test_usable_addresses(self, addr: str) -> None:
        assert launcher_address._usable_ipv4(addr) is True

    @pytest.mark.parametrize(
        "addr",
        [
            "not-an-ip",
            "127.0.0.1",
            "169.254.1.1",
            "0.0.0.0",
            "224.0.0.1",
            "198.18.0.1",
            "198.19.255.254",
        ],
    )
    def test_unusable_or_invalid_addresses(self, addr: str) -> None:
        assert launcher_address._usable_ipv4(addr) is False


class TestDetectLanIpv4:
    def test_deduplicates_filters_and_caps_at_three(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class _FakeSocket:
            def __enter__(self) -> _FakeSocket:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def connect(self, target: tuple[str, int]) -> None:
                assert target == launcher_address._ROUTE_PROBE_TARGET

            def getsockname(self) -> tuple[str, int]:
                return ("192.168.1.10", 0)

        monkeypatch.setattr(socket, "socket", lambda *a, **kw: _FakeSocket())
        monkeypatch.setattr(socket, "gethostname", lambda: "test-host")
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            lambda *a, **kw: [
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.168.1.10", 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("198.18.0.5", 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("10.0.0.2", 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("172.16.0.3", 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.168.2.4", 0)),
            ],
        )

        assert launcher_address._detect_lan_ipv4() == ["192.168.1.10", "10.0.0.2", "172.16.0.3"]

    def test_handles_socket_and_dns_errors(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _boom(*args: object, **kwargs: object) -> object:
            raise OSError("network down")

        monkeypatch.setattr(socket, "socket", _boom)
        monkeypatch.setattr(socket, "gethostname", _boom)
        assert launcher_address._detect_lan_ipv4() == []


class TestLanUrls:
    @pytest.mark.parametrize("bind_host", ["", "   ", "localhost", "LOCALHOST", "127.0.0.1", "::1", "::"])
    def test_non_lan_hosts_return_empty(self, bind_host: str) -> None:
        assert launcher_address.lan_urls(bind_host, 8080) == []

    def test_explicit_hostname_and_ips(self) -> None:
        assert launcher_address.lan_urls("my-host", 8080) == ["http://my-host:8080/"]
        assert launcher_address.lan_urls("192.168.1.50", 8080) == ["http://192.168.1.50:8080/"]
        assert launcher_address.lan_urls("2001:db8::1", 8080) == ["http://[2001:db8::1]:8080/"]

    def test_wildcard_ipv4_uses_detected_lan_ips(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(launcher_address, "_detect_lan_ipv4", lambda: ["192.168.1.20", "10.0.0.5"])
        assert launcher_address.lan_urls("0.0.0.0", 9000) == [
            "http://192.168.1.20:9000/",
            "http://10.0.0.5:9000/",
        ]


def _write_release_tree(
    root: Path,
    *,
    pyproject_version: str = "1.2.3",
    init_version: str = "1.2.3",
    package_version: str = "1.2.3",
    changelog: str = "## [1.2.3]\n- Release notes\n",
) -> None:
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "galgame2voice"\nversion = "{pyproject_version}"\n\n[tool.other]\nversion = "0.0.0"\n',
        encoding="utf-8",
    )
    pkg_dir = root / "galgame2voice"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text(f'__version__ = "{init_version}"\n', encoding="utf-8")
    frontend_dir = root / "frontend"
    frontend_dir.mkdir(parents=True, exist_ok=True)
    (frontend_dir / "package.json").write_text(json.dumps({"version": package_version}), encoding="utf-8")
    (root / "CHANGELOG.md").write_text(changelog, encoding="utf-8")


class TestVerifyReleaseVersion:
    def test_matching_versions_without_tag(self, tmp_path: Path) -> None:
        _write_release_tree(tmp_path)
        assert verify_release_version.verify_release_version(tmp_path) == "1.2.3"

    def test_matching_versions_with_tag_and_changelog(self, tmp_path: Path) -> None:
        _write_release_tree(tmp_path)
        assert verify_release_version.verify_release_version(tmp_path, release_tag="v1.2.3") == "1.2.3"

    def test_version_mismatch_raises(self, tmp_path: Path) -> None:
        _write_release_tree(tmp_path, package_version="9.9.9")
        with pytest.raises(ValueError, match="Version mismatch"):
            verify_release_version.verify_release_version(tmp_path)

    def test_release_tag_mismatch_raises(self, tmp_path: Path) -> None:
        _write_release_tree(tmp_path)
        with pytest.raises(ValueError, match="Release tag mismatch"):
            verify_release_version.verify_release_version(tmp_path, release_tag="v1.2.4")

    def test_missing_changelog_section_raises(self, tmp_path: Path) -> None:
        _write_release_tree(tmp_path, changelog="## [1.0.0]\n")
        with pytest.raises(ValueError, match="CHANGELOG.md has no"):
            verify_release_version.verify_release_version(tmp_path, release_tag="v1.2.3")


def _build_portable_fixture(
    tmp_path: Path,
    *,
    extra_entries: dict[str, bytes] | None = None,
    omit_entries: set[str] | None = None,
    corrupt_checksum: bool = False,
    dist_index_content: bytes = b"<html>app</html>",
    guide_content: bytes = b"# Guide\n",
) -> tuple[Path, Path]:
    project_root = tmp_path / "repo"
    static_dir = project_root / "galgame2voice" / "static"
    (static_dir / "assets").mkdir(parents=True)
    (static_dir / "index.html").write_bytes(b"<html>app</html>")
    (static_dir / "assets" / "app.js").write_bytes(b"console.log(1);")

    dist_dir = project_root / "frontend" / "dist"
    (dist_dir / "assets").mkdir(parents=True)
    (dist_dir / "index.html").write_bytes(dist_index_content)
    (dist_dir / "assets" / "app.js").write_bytes(b"console.log(1);")

    docs_dir = project_root / "docs"
    docs_dir.mkdir(parents=True)
    (docs_dir / "WINDOWS_PORTABLE.md").write_bytes(guide_content)

    prefix = verify_windows_portable.PREFIX
    entries: dict[str, bytes] = {
        prefix + "Galgame2Voice.exe": b"exe",
        prefix + "启动.bat": b"@echo off\n",
        prefix + "数据恢复.bat": b"@echo off\n",
        prefix + "tools/ffmpeg.exe": b"ffmpeg",
        prefix + "LICENSE": b"MIT",
        prefix + "使用说明.md": b"# Guide\n",
        prefix + "_internal/python311.dll": b"dll",
        prefix + "data/.keep": b"",
        prefix + "audio/.keep": b"",
        prefix + "logs/.keep": b"",
        prefix + "characters/.keep": b"",
        prefix + "backgrounds/.keep": b"",
        prefix + "galgame2voice/static/index.html": b"<html>app</html>",
        prefix + "galgame2voice/static/assets/app.js": b"console.log(1);",
    }
    for key in omit_entries or set():
        entries.pop(key, None)
    if extra_entries:
        entries.update(extra_entries)

    archive = tmp_path / "Galgame2Voice-windows.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        for name, data in entries.items():
            bundle.writestr(name, data)

    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if corrupt_checksum:
        digest = "0" * 64
    archive.with_suffix(".zip.sha256").write_text(f"{digest}  {archive.name}\n", encoding="utf-8")
    return archive, project_root


class TestVerifyWindowsPortable:
    def test_valid_archive_passes(self, tmp_path: Path) -> None:
        archive, project_root = _build_portable_fixture(tmp_path)
        result = verify_windows_portable.verify_archive(archive, project_root=project_root)
        assert result["frontend_matches_deployed_static"] is True
        assert result["frontend_matches_zip_and_dist"] is True
        assert result["empty_user_folders"] is True

    def test_checksum_mismatch_raises(self, tmp_path: Path) -> None:
        archive, project_root = _build_portable_fixture(tmp_path, corrupt_checksum=True)
        with pytest.raises(ValueError, match="checksum"):
            verify_windows_portable.verify_archive(archive, project_root=project_root)

    def test_unsafe_path_raises(self, tmp_path: Path) -> None:
        archive, project_root = _build_portable_fixture(tmp_path, extra_entries={"../evil.txt": b"x"})
        with pytest.raises(ValueError, match="Unsafe release path"):
            verify_windows_portable.verify_archive(archive, project_root=project_root)

    @pytest.mark.parametrize(
        "bad_name",
        [
            "Galgame2Voice/.env",
            "Galgame2Voice/data/app.db",
            "Galgame2Voice/model.ckpt",
        ],
    )
    def test_user_data_or_model_raises(self, tmp_path: Path, bad_name: str) -> None:
        archive, project_root = _build_portable_fixture(tmp_path, extra_entries={bad_name: b"secret"})
        with pytest.raises(ValueError, match="User data or model"):
            verify_windows_portable.verify_archive(archive, project_root=project_root)

    def test_duplicate_ffmpeg_raises(self, tmp_path: Path) -> None:
        archive, project_root = _build_portable_fixture(
            tmp_path,
            extra_entries={"Galgame2Voice/ffmpeg.exe": b"dup"},
        )
        with pytest.raises(ValueError, match="FFmpeg"):
            verify_windows_portable.verify_archive(archive, project_root=project_root)

    def test_missing_required_file_raises(self, tmp_path: Path) -> None:
        archive, project_root = _build_portable_fixture(
            tmp_path,
            omit_entries={"Galgame2Voice/LICENSE"},
        )
        with pytest.raises(ValueError, match="Required portable files missing"):
            verify_windows_portable.verify_archive(archive, project_root=project_root)

    def test_missing_python_runtime_dll_raises(self, tmp_path: Path) -> None:
        archive, project_root = _build_portable_fixture(
            tmp_path,
            omit_entries={"Galgame2Voice/_internal/python311.dll"},
            extra_entries={"Galgame2Voice/_internal/other.dll": b"dll"},
        )
        with pytest.raises(ValueError, match="Python runtime DLL"):
            verify_windows_portable.verify_archive(archive, project_root=project_root)

    def test_non_keep_file_in_user_folder_raises(self, tmp_path: Path) -> None:
        archive, project_root = _build_portable_fixture(
            tmp_path,
            extra_entries={"Galgame2Voice/logs/app.log": b"log"},
        )
        with pytest.raises(ValueError, match="must contain only .keep"):
            verify_windows_portable.verify_archive(archive, project_root=project_root)

    def test_vite_dist_mismatch_raises_unless_skipped(self, tmp_path: Path) -> None:
        archive, project_root = _build_portable_fixture(tmp_path, dist_index_content=b"<html>stale</html>")
        with pytest.raises(ValueError, match="Vite build"):
            verify_windows_portable.verify_archive(archive, project_root=project_root, require_vite_dist=True)

        result = verify_windows_portable.verify_archive(archive, project_root=project_root, require_vite_dist=False)
        assert result["frontend_matches_zip_and_dist"] is False

    def test_guide_mismatch_raises(self, tmp_path: Path) -> None:
        archive, project_root = _build_portable_fixture(tmp_path, guide_content=b"# Different\n")
        with pytest.raises(ValueError, match="Portable guide differs"):
            verify_windows_portable.verify_archive(archive, project_root=project_root)
