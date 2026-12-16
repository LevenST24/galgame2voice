"""Adversarial security regression tests for path_guard and character_archive_extract."""

from __future__ import annotations

import io
import stat
import tarfile
import zipfile
from pathlib import Path

import pytest
from fastapi import HTTPException

from galgame2voice.services import character_archive_extract as cae
from galgame2voice.utils.path_guard import (
    PathTraversalError,
    contains_traversal_payload,
    is_windows_device_name,
    validate_path_containment,
)


class TestPathGuardAdversarial:
    @pytest.mark.parametrize(
        "payload",
        [
            "../secret.txt",
            "..\\secret.txt",
            "a/b\\..\\../secret.txt",
            "a\\b/..\\..\\secret.txt",
            "%2e%2e/secret.txt",
            "%2e%2e%2fsecret.txt",
            "%2e%2e%5csecret.txt",
            "%252e%252e%252fsecret.txt",
            "audio\x00.wav",
            "audio%00.wav",
            "\\\\evil-server\\share\\file.wav",
            "//evil-server/share/file.wav",
            "/\\evil-server\\share",
            "\\/evil-server/share",
        ],
    )
    def test_contains_traversal_payload_blocks_adversarial_inputs(self, payload: str) -> None:
        assert contains_traversal_payload(payload) is True

    @pytest.mark.parametrize(
        "name",
        [
            "CON",
            "con",
            "NUL",
            "nul.wav",
            "AUX",
            "aux.txt",
            "PRN",
            "COM1",
            "com9.json",
            "LPT1",
            "lpt9.ogg",
            "subdir/CON.txt",
        ],
    )
    def test_is_windows_device_name_detects_reserved_names(self, name: str) -> None:
        assert is_windows_device_name(name) is True

    def test_validate_path_containment_allows_safe_child(self, tmp_path: Path) -> None:
        root = tmp_path / "workspace"
        root.mkdir()
        target = root / "voice" / "sample.wav"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"RIFF")

        resolved = validate_path_containment(target, allowed_roots=[root])
        assert resolved == target.resolve()

    @pytest.mark.parametrize(
        "malicious_rel",
        [
            "../outside.wav",
            "..\\outside.wav",
            "sub/../../outside.wav",
            "voice\x00.wav",
            "%2e%2e/outside.wav",
            "CON",
            "NUL.wav",
            "COM1.txt",
            "LPT1",
        ],
    )
    def test_validate_path_containment_rejects_traversal_and_devices(
        self, tmp_path: Path, malicious_rel: str
    ) -> None:
        root = tmp_path / "workspace"
        root.mkdir()
        with pytest.raises(PathTraversalError):
            validate_path_containment(malicious_rel, allowed_roots=[root], base_dir=root)

    def test_validate_path_containment_rejects_outside_absolute_path(self, tmp_path: Path) -> None:
        root = tmp_path / "allowed"
        outside = tmp_path / "outside"
        root.mkdir()
        outside.mkdir()
        secret = outside / "secret.txt"
        secret.write_text("secret", encoding="utf-8")

        with pytest.raises(PathTraversalError):
            validate_path_containment(secret, allowed_roots=[root])

    @pytest.mark.parametrize(
        "homoglyph_name",
        [
            "\uff0e\uff0e/outside.txt",
            "\u2024\u2024/outside.txt",
        ],
    )
    def test_unicode_homoglyph_dots_do_not_escape_root(
        self, tmp_path: Path, homoglyph_name: str
    ) -> None:
        root = tmp_path / "workspace"
        root.mkdir()
        resolved = validate_path_containment(homoglyph_name, allowed_roots=[root], base_dir=root)
        assert resolved.is_relative_to(root.resolve())


class TestArchiveExtractAdversarial:
    def _make_zip(self, zip_path: Path, entries: list[tuple[str, bytes, int | None]]) -> None:
        with zipfile.ZipFile(zip_path, "w") as zf:
            for name, data, ext_attr in entries:
                info = zipfile.ZipInfo(name)
                if ext_attr is not None:
                    info.external_attr = ext_attr
                zf.writestr(info, data)

    @pytest.mark.parametrize(
        "bad_entry",
        [
            "/etc/passwd",
            "\\Windows\\System32\\cmd.exe",
            "../../evil.txt",
            "char/../../evil.txt",
            "..\\evil.txt",
            "file.txt:ads_stream",
            "CON",
            "NUL.txt",
            "AUX",
            "PRN",
            "COM1",
            "LPT1",
        ],
    )
    def test_zip_rejects_traversal_ads_null_and_reserved_names(
        self, tmp_path: Path, bad_entry: str
    ) -> None:
        archive = tmp_path / "bad.zip"
        extract_dir = tmp_path / "out"
        self._make_zip(archive, [(bad_entry, b"payload", None)])

        with pytest.raises(HTTPException) as exc_info:
            cae.extract_archive_safely(archive, "zip", extract_dir)
        assert exc_info.value.status_code == 400

    def test_zip_rejects_symlink_entry_cross_platform(self, tmp_path: Path) -> None:
        archive = tmp_path / "symlink.zip"
        extract_dir = tmp_path / "out"
        symlink_attr = (stat.S_IFLNK | 0o777) << 16
        self._make_zip(archive, [("portrait/link.png", b"/etc/passwd", symlink_attr)])

        with pytest.raises(HTTPException) as exc_info:
            cae.extract_archive_safely(archive, "zip", extract_dir)
        assert exc_info.value.status_code == 400

    def test_tar_rejects_symlink_entry(self, tmp_path: Path) -> None:
        archive = tmp_path / "symlink.tar"
        extract_dir = tmp_path / "out"
        with tarfile.open(archive, "w") as tf:
            info = tarfile.TarInfo("portrait/link.png")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            tf.addfile(info)

        with pytest.raises(HTTPException) as exc_info:
            cae.extract_archive_safely(archive, "tar", extract_dir)
        assert exc_info.value.status_code == 400

    def test_tar_rejects_traversal_entry(self, tmp_path: Path) -> None:
        archive = tmp_path / "slip.tar"
        extract_dir = tmp_path / "out"
        with tarfile.open(archive, "w") as tf:
            data = b"evil"
            info = tarfile.TarInfo("../../evil.txt")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))

        with pytest.raises(HTTPException) as exc_info:
            cae.extract_archive_safely(archive, "tar", extract_dir)
        assert exc_info.value.status_code == 400

    def test_zip_rejects_oversized_uncompressed_payload(self, tmp_path: Path) -> None:
        archive = tmp_path / "bomb.zip"
        extract_dir = tmp_path / "out"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("big.bin", b"A" * 4096)

        with pytest.raises(HTTPException) as exc_info:
            cae.extract_archive_safely(archive, "zip", extract_dir, max_bytes=1024)
        assert exc_info.value.status_code == 413

    def test_zip_rejects_excessive_member_count(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cae, "MAX_IMPORT_MEMBERS", 3)
        archive = tmp_path / "many.zip"
        extract_dir = tmp_path / "out"
        self._make_zip(
            archive,
            [(f"f{i}.txt", b"x", None) for i in range(5)],
        )

        with pytest.raises(HTTPException) as exc_info:
            cae.extract_archive_safely(archive, "zip", extract_dir)
        assert exc_info.value.status_code == 413
