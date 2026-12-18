"""Fast, deterministic unit tests for character_archive_extract and character_package_staging."""

from __future__ import annotations

import io
import json
from pathlib import Path
import stat
import tarfile
from types import SimpleNamespace
from unittest.mock import MagicMock
import zipfile

from fastapi import HTTPException
import pytest

from galgame2voice.services import character_archive_extract as cae
from galgame2voice.services import character_package_staging as cps


# ---------------------------------------------------------------------------
# character_archive_extract: detect_archive_format
# ---------------------------------------------------------------------------


def test_detect_archive_format_zip_and_tar(tmp_path: Path) -> None:
    zip_file = tmp_path / "pkg.zip"
    with zipfile.ZipFile(zip_file, "w") as zf:
        zf.writestr("a.txt", b"hello")
    assert cae.detect_archive_format(zip_file) == "zip"

    tar_file = tmp_path / "pkg.tar"
    with tarfile.open(tar_file, "w") as tf:
        info = tarfile.TarInfo("a.txt")
        data = b"hello"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    assert cae.detect_archive_format(tar_file) == "tar"


@pytest.mark.parametrize(
    "magic",
    [
        b"7z\xbc\xaf\x27\x1c\x00\x04",
        b"Rar!\x1a\x07\x00",
        b"NOT_AN_ARCHIVE",
        b"",
    ],
)
def test_detect_archive_format_rejects_unsupported(tmp_path: Path, magic: bytes) -> None:
    bad = tmp_path / "bad.bin"
    bad.write_bytes(magic)
    with pytest.raises(HTTPException) as exc_info:
        cae.detect_archive_format(bad)
    assert exc_info.value.status_code == 400


# ---------------------------------------------------------------------------
# character_archive_extract: discard_temp_file & sweep_import_leftovers
# ---------------------------------------------------------------------------


def test_discard_temp_file_missing_and_existing(tmp_path: Path) -> None:
    missing = tmp_path / "nope.bin"
    assert cae.discard_temp_file(missing) is True

    existing = tmp_path / "temp.bin"
    existing.write_bytes(b"123")
    assert cae.discard_temp_file(existing) is True
    assert not existing.exists()


def test_discard_temp_file_retries_then_succeeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "locked.bin"
    target.write_bytes(b"123")
    calls = {"n": 0}
    orig_unlink = Path.unlink

    def flaky_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == target and calls["n"] < 2:
            calls["n"] += 1
            raise PermissionError("locked")
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    monkeypatch.setattr(cae.time, "sleep", lambda _s: None)
    assert cae.discard_temp_file(target) is True
    assert not target.exists()


def test_discard_temp_file_returns_false_when_locked_past_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "stuck.bin"
    target.write_bytes(b"123")

    def always_locked(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError("still locked")

    ticks = iter([0.0, 0.5, 2.0])
    monkeypatch.setattr(Path, "unlink", always_locked)
    monkeypatch.setattr(cae.time, "monotonic", lambda: next(ticks, 2.0))
    monkeypatch.setattr(cae.time, "sleep", lambda _s: None)
    assert cae.discard_temp_file(target) is False


def test_sweep_import_leftovers_filters_and_respects_age(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert cae.sweep_import_leftovers(tmp_path) == 0

    temp_root = tmp_path / "character_import"
    temp_root.mkdir()
    (temp_root / "imp-123").mkdir()
    (temp_root / "imp-123" / "a.txt").write_text("x", encoding="utf-8")
    (temp_root / "up-1.bin").write_bytes(b"x")
    (temp_root / "dl-1.zip.import").write_bytes(b"x")
    keep = temp_root / "keep-me.txt"
    keep.write_text("keep", encoding="utf-8")

    # With older_than=1000, fresh files are kept.
    assert cae.sweep_import_leftovers(tmp_path, older_than=1000) == 0
    assert keep.exists()
    assert (temp_root / "up-1.bin").exists()

    # With older_than=None, all 3 leftover entries are removed, non-leftover stays.
    assert cae.sweep_import_leftovers(tmp_path, older_than=None) == 3
    assert keep.exists()
    assert not (temp_root / "imp-123").exists()
    assert not (temp_root / "up-1.bin").exists()
    assert not (temp_root / "dl-1.zip.import").exists()


# ---------------------------------------------------------------------------
# character_archive_extract: path safety & OS metadata
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_name",
    [
        "../evil.txt",
        "a/../../evil.txt",
        "/abs/path.txt",
        "\\abs\\path.txt",
        "C:drive.txt",
        "bad\x00name.txt",
        "bad\x07ctrl.txt",
        "CON",
        "NUL.txt",
        "COM1.json",
        "trailing_space ",
        "trailing_dot.",
        "bad<char>.txt",
        "bad|pipe.txt",
    ],
)
def test_resolve_safe_extract_path_rejects_unsafe(tmp_path: Path, bad_name: str) -> None:
    with pytest.raises(HTTPException) as exc_info:
        cae._resolve_safe_extract_path(bad_name, tmp_path)
    assert exc_info.value.status_code == 400


def test_resolve_safe_extract_path_normalizes_nfd_and_skips_empty(tmp_path: Path) -> None:
    assert cae._resolve_safe_extract_path("", tmp_path) is None
    assert cae._resolve_safe_extract_path("./", tmp_path) is None
    # NFD "e\u0301" -> NFC "\u00e9"
    dest = cae._resolve_safe_extract_path("pkg/cafe\u0301.txt", tmp_path)
    assert dest == (tmp_path / "pkg" / "caf\u00e9.txt").resolve()


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("__MACOSX/foo.txt", True),
        ("pkg/._manifest.json", True),
        ("pkg/.DS_Store", True),
        ("pkg/Thumbs.db", True),
        ("pkg/desktop.ini", True),
        ("pkg/Icon\r", True),
        ("pkg/manifest.json", False),
        ("pkg/voice/hello.wav", False),
    ],
)
def test_is_os_metadata(name: str, expected: bool) -> None:
    assert cae._is_os_metadata(name) is expected


# ---------------------------------------------------------------------------
# character_archive_extract: _extract_members & extract_archive_safely
# ---------------------------------------------------------------------------


def test_extract_members_limits_and_empty_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Empty file when open_src is None, plus OS metadata skipped
    cae._extract_members(
        [
            ("__MACOSX/._x", False, lambda: io.BytesIO(b"skip")),
            ("pkg/dir", True, None),
            ("pkg/empty.txt", False, None),
        ],
        tmp_path,
        max_bytes=1024,
    )
    assert (tmp_path / "pkg" / "dir").is_dir()
    assert (tmp_path / "pkg" / "empty.txt").read_bytes() == b""
    assert not (tmp_path / "__MACOSX").exists()

    # Size limit exceeded
    with pytest.raises(HTTPException) as exc_info:
        cae._extract_members(
            [("pkg/big.bin", False, lambda: io.BytesIO(b"123456"))],
            tmp_path,
            max_bytes=5,
        )
    assert exc_info.value.status_code == 413

    # Member limit exceeded
    monkeypatch.setattr(cae, "MAX_IMPORT_MEMBERS", 2)
    with pytest.raises(HTTPException) as exc_info2:
        cae._extract_members(
            [("a", False, None), ("b", False, None), ("c", False, None)],
            tmp_path,
            max_bytes=1024,
        )
    assert exc_info2.value.status_code == 413


def test_extract_archive_safely_zip_and_tar(tmp_path: Path) -> None:
    zip_path = tmp_path / "ok.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("char/manifest.json", '{"name": "Alice"}')
    out_zip = tmp_path / "out_zip"
    cae.extract_archive_safely(zip_path, "zip", out_zip)
    assert (out_zip / "char" / "manifest.json").read_text(encoding="utf-8") == '{"name": "Alice"}'

    tar_path = tmp_path / "ok.tar"
    with tarfile.open(tar_path, "w") as tf:
        data = b'{"name": "Bob"}'
        info = tarfile.TarInfo("char/manifest.json")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    out_tar = tmp_path / "out_tar"
    cae.extract_archive_safely(tar_path, "tar", out_tar)
    assert (out_tar / "char" / "manifest.json").read_bytes() == data


def test_extract_archive_safely_rejects_symlinks_and_corrupt(tmp_path: Path) -> None:
    # Zip symlink
    sym_zip = tmp_path / "sym.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        info = zipfile.ZipInfo("link")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, b"/etc/passwd")
    with pytest.raises(HTTPException) as exc_info:
        cae.extract_archive_safely(sym_zip, "zip", tmp_path / "out1")
    assert exc_info.value.status_code == 400

    # Tar symlink
    sym_tar = tmp_path / "sym.tar"
    with tarfile.open(sym_tar, "w") as tf:
        info = tarfile.TarInfo("link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    with pytest.raises(HTTPException) as exc_info2:
        cae.extract_archive_safely(sym_tar, "tar", tmp_path / "out2")
    assert exc_info2.value.status_code == 400

    # Corrupt zip
    bad_zip = tmp_path / "bad.zip"
    bad_zip.write_bytes(b"PK\x03\x04corrupt")
    with pytest.raises(HTTPException) as exc_info3:
        cae.extract_archive_safely(bad_zip, "zip", tmp_path / "out3")
    assert exc_info3.value.status_code == 400

    # Corrupt tar
    bad_tar = tmp_path / "bad.tar"
    bad_tar.write_bytes(b"not a tar")
    with pytest.raises(HTTPException) as exc_info4:
        cae.extract_archive_safely(bad_tar, "tar", tmp_path / "out4")
    assert exc_info4.value.status_code == 400


def test_extract_archive_safely_long_path_and_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    zip_path = tmp_path / "ok.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("a.txt", b"1")

    def raise_perm(*_a: object, **_kw: object) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(cae, "_extract_members", raise_perm)
    with pytest.raises(HTTPException) as exc_info:
        cae.extract_archive_safely(zip_path, "zip", tmp_path / "out_perm")
    assert exc_info.value.status_code == 403

    def raise_long(*_a: object, **_kw: object) -> None:
        err = OSError("too long")
        err.errno = cae.errno.ENAMETOOLONG
        raise err

    monkeypatch.setattr(cae, "_extract_members", raise_long)
    with pytest.raises(HTTPException) as exc_info2:
        cae.extract_archive_safely(zip_path, "zip", tmp_path / "out_long")
    assert exc_info2.value.status_code == 409


# ---------------------------------------------------------------------------
# character_package_staging: path, backup, left-out files, manifests, validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("weights/a.ckpt", "weights/a.ckpt"),
        ("  'weights\\a.ckpt'  ", "weights/a.ckpt"),
        ("", None),
        ("../secret.ckpt", None),
        ("/abs/path.ckpt", None),
        ("C:/abs/path.ckpt", None),
    ],
)
def test_safe_relative_package_path(raw: str, expected: str | None) -> None:
    assert cps._safe_relative_package_path(raw) == expected


def test_backup_installed_folder_replaces_old_backup(tmp_path: Path) -> None:
    chars_dir = tmp_path / "characters"
    backup_root = tmp_path / "backups"
    chars_dir.mkdir()
    backup_root.mkdir()

    # Missing target -> None
    backups: list[tuple[Path, Path]] = []
    assert cps._backup_installed_folder("alice", chars_dir, backup_root, backups, "20260101-000000") is None

    # Existing target + older backup
    (chars_dir / "alice").mkdir()
    (chars_dir / "alice" / "manifest.json").write_text('{"name":"Alice"}', encoding="utf-8")
    old_bak = backup_root / "alice-20250101-000000"
    old_bak.mkdir()

    bak = cps._backup_installed_folder("alice", chars_dir, backup_root, backups, "20260101-000000")
    assert bak == backup_root / "alice-20260101-000000"
    assert bak.is_dir()
    assert not old_bak.exists()
    assert not (chars_dir / "alice").exists()
    assert backups == [(chars_dir / "alice", bak)]


def test_keep_left_out_files_links_manifest_and_tracks_carried(tmp_path: Path) -> None:
    target = tmp_path / "target"
    backup = tmp_path / "backup"
    (target / "weights").mkdir(parents=True)
    (backup / "weights").mkdir(parents=True)
    (backup / "audio").mkdir(parents=True)

    (target / "manifest.json").write_text(
        json.dumps({"gpt_weights": "weights/gpt.ckpt"}),
        encoding="utf-8",
    )
    (backup / "weights" / "gpt.ckpt").write_bytes(b"gpt")
    (backup / "audio" / "other.wav").write_bytes(b"wav")

    carried: set[Path] = set()
    cps._keep_left_out_files(target, backup, {"audio/other.wav", "../escape.wav"}, carried)

    assert (target / "weights" / "gpt.ckpt").read_bytes() == b"gpt"
    assert (target / "audio" / "other.wav").read_bytes() == b"wav"
    # Only files not in manifest go into carried
    assert carried == {(target / "audio" / "other.wav").resolve()}


def test_display_name_occupants_and_target_installed_folders(tmp_path: Path) -> None:
    chars_dir = tmp_path / "chars"
    staging_dir = tmp_path / "staging"
    chars_dir.mkdir()
    staging_dir.mkdir()

    (chars_dir / "alice_installed").mkdir()
    (chars_dir / "alice_installed" / "manifest.json").write_text(
        json.dumps({"id": "char-alice", "name": "Alice"}),
        encoding="utf-8",
    )

    pkg_dir = staging_dir / "alice (1)"
    pkg_dir.mkdir()
    (pkg_dir / "manifest.json").write_text(
        json.dumps({"id": "char-alice", "name": "alice"}),
        encoding="utf-8",
    )

    occupants = cps._display_name_occupants([("alice (1)", pkg_dir)], chars_dir)
    assert occupants == [("alice", "alice_installed")]

    remapped = cps._target_installed_folders([("alice (1)", pkg_dir)], chars_dir)
    assert remapped == [("alice_installed", pkg_dir)]


def test_staged_identities_skips_broken_and_blank(tmp_path: Path) -> None:
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "manifest.json").write_text("{broken", encoding="utf-8")

    blank = tmp_path / "blank"
    blank.mkdir()
    (blank / "manifest.json").write_text('{"name": "   "}', encoding="utf-8")

    good = tmp_path / "good"
    good.mkdir()
    (good / "manifest.json").write_text(
        json.dumps({"id": "id-1", "name": " Alice ", "aliases": ["Ali", "", 123]}),
        encoding="utf-8",
    )

    assert cps._staged_identities([("bad", bad), ("blank", blank), ("good", good)]) == [
        ("Alice", "id-1", ["id-1", "Ali"])
    ]


def test_validate_placed_packages_paths(tmp_path: Path) -> None:
    pkg_dir = tmp_path / "alice"
    pkg_dir.mkdir()
    pkg = SimpleNamespace(folder=pkg_dir, name="Alice", is_valid=True)

    class FakeMgr:
        def __init__(self, packages: dict[str, SimpleNamespace], owner: SimpleNamespace | None) -> None:
            import threading

            self._catalog_lock = threading.Lock()
            self._packages = packages
            self._owner = owner

        def get_character(self, _name: str) -> SimpleNamespace | None:
            return self._owner

    out: list = []
    # Valid
    mgr_ok = FakeMgr({"alice": pkg}, pkg)
    cps._validate_placed_packages(mgr_ok, [pkg_dir], out)
    assert out == [pkg]

    # Missing manifest
    mgr_missing = FakeMgr({}, None)
    with pytest.raises(cps._ImportValidationError):
        cps._validate_placed_packages(mgr_missing, [pkg_dir], out)

    # Name conflict
    other_pkg = SimpleNamespace(folder=tmp_path / "other", name="Alice", is_valid=True)
    mgr_conflict = FakeMgr({"alice": pkg}, other_pkg)
    with pytest.raises(cps._ImportValidationError):
        cps._validate_placed_packages(mgr_conflict, [pkg_dir], out)


def test_clear_for_restore_moves_aside_when_locked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "locked_dir"
    target.mkdir()
    temp_root = tmp_path / "data"
    monkeypatch.setattr(cps, "get_settings", lambda: SimpleNamespace(data_dir=temp_root))
    monkeypatch.setattr(cps, "_rmtree_force", MagicMock())
    monkeypatch.setattr(cps.time, "sleep", lambda _s: None)

    assert cps._clear_for_restore(target) is True
    assert not target.exists()
    moved_dirs = list((temp_root / "character_import").glob("imp-*"))
    assert len(moved_dirs) == 1
    assert (moved_dirs[0] / "locked_dir").is_dir()
