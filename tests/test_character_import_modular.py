"""Modularization contract and unit tests for character_package_import decomposition."""

from __future__ import annotations

import ast
import io
import json
from pathlib import Path
import tarfile
import zipfile

from fastapi import HTTPException
import pytest

from galgame2voice.services import (
    character_archive_extract as cae,
    character_package_import as cpi,
    character_package_staging as cps,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _collect_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if base:
                modules.add(base)
            for alias in node.names:
                modules.add(f"{base}.{alias.name}" if base else alias.name)
    return modules


def test_character_package_import_line_count_under_budget() -> None:
    src = REPO_ROOT / "galgame2voice" / "services" / "character_package_import.py"
    loc = len(src.read_text(encoding="utf-8").splitlines())
    assert loc < 650, f"character_package_import.py has {loc} LOC (budget < 650)"


def test_zero_circular_imports_between_import_modules() -> None:
    extract_imports = _collect_imports(REPO_ROOT / "galgame2voice" / "services" / "character_archive_extract.py")
    staging_imports = _collect_imports(REPO_ROOT / "galgame2voice" / "services" / "character_package_staging.py")

    assert not any("character_package_import" in m for m in extract_imports)
    assert not any("character_package_staging" in m for m in extract_imports)
    assert not any(m == "galgame2voice.routers" or m.startswith("galgame2voice.routers.") for m in extract_imports)
    assert not any("character_package_import" in m for m in staging_imports)
    assert not any(m == "galgame2voice.routers" or m.startswith("galgame2voice.routers.") for m in staging_imports)


def test_identity_reexports_from_archive_extract_and_staging() -> None:
    archive_symbols = [
        "MAX_IMPORT_BYTES",
        "MAX_IMPORT_MEMBERS",
        "EXTRACT_COPY_CHUNK_BYTES",
        "SIZE_LIMIT_EXCEEDED_DETAIL",
        "MEMBER_LIMIT_EXCEEDED_DETAIL",
        "LONG_PATH_DETAIL",
        "TEMP_FILE_DELETE_WAIT_SECONDS",
        "STALE_IMPORT_TEMP_SECONDS",
        "_WINDOWS_RESERVED_NAMES",
        "_ILLEGAL_FOLDER_CHARS_RE",
        "_LEGACY_ZIP_ENCODINGS",
        "_MAX_MANIFEST_PROBE_BYTES",
        "_MAX_MANIFEST_PROBE_COUNT",
        "_OS_METADATA_NAMES",
        "_ImportValidationError",
        "_rmtree_force",
        "discard_temp_file",
        "sweep_import_leftovers",
        "detect_archive_format",
        "_raw_zip_member_name",
        "_add_portrait_sprite_paths",
        "_manifest_strings",
        "_zip_name_references",
        "_reference_score",
        "_choose_zip_name_encoding",
        "_plausible_gbk",
        "_decode_zip_member_name",
        "_resolve_safe_extract_path",
        "_is_os_metadata",
        "_extract_members",
        "_is_long_path_error",
        "extract_archive_safely",
    ]
    for sym in archive_symbols:
        assert getattr(cpi, sym) is getattr(cae, sym), f"Identity mismatch for archive symbol {sym}"

    staging_symbols = [
        "_VOICE_FILE_COLUMNS",
        "_OWN_VOICE_COLS",
        "_backup_installed_folder",
        "_files_other_voices_use",
        "_safe_relative_package_path",
        "_keep_left_out_files",
        "_place_packages",
        "_retire_other_folders",
        "_manifest_display_name",
        "_display_name_occupants",
        "_missing_character_audio",
        "_manifest_id_key",
        "_target_installed_folders",
        "_clear_for_restore",
        "_rollback_and_rescan",
        "_staged_identities",
        "_own_voice_clashes",
        "_rename_own_voices",
        "_claim_own_voices",
        "_restore_own_voices",
        "_validate_placed_packages",
    ]
    for sym in staging_symbols:
        assert getattr(cpi, sym) is getattr(cps, sym), f"Identity mismatch for staging symbol {sym}"


def test_monkeypatch_on_character_package_import_syncs_to_submodules(monkeypatch: pytest.MonkeyPatch) -> None:
    orig_members = cae.MAX_IMPORT_MEMBERS
    orig_wait = cae.TEMP_FILE_DELETE_WAIT_SECONDS
    orig_get_db = cps.get_db

    monkeypatch.setattr(cpi, "MAX_IMPORT_MEMBERS", 12)
    monkeypatch.setattr(cpi, "TEMP_FILE_DELETE_WAIT_SECONDS", 0.05)
    sentinel_db = object()
    monkeypatch.setattr(cpi, "get_db", sentinel_db)

    assert cae.MAX_IMPORT_MEMBERS == 12
    assert cpi.MAX_IMPORT_MEMBERS == 12
    assert cae.TEMP_FILE_DELETE_WAIT_SECONDS == 0.05
    assert cpi.TEMP_FILE_DELETE_WAIT_SECONDS == 0.05
    assert cps.get_db is sentinel_db
    assert cpi.get_db is sentinel_db

    monkeypatch.undo()
    assert cae.MAX_IMPORT_MEMBERS == orig_members
    assert cae.TEMP_FILE_DELETE_WAIT_SECONDS == orig_wait
    assert cps.get_db is orig_get_db


def test_detect_archive_format_magic_bytes(tmp_path: Path) -> None:
    zip_path = tmp_path / "pack.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("a.txt", b"ok")
    assert cae.detect_archive_format(zip_path) == "zip"

    tar_path = tmp_path / "pack.tar"
    with tarfile.open(tar_path, "w", format=tarfile.USTAR_FORMAT) as tf:
        info = tarfile.TarInfo("a.txt")
        info.size = 2
        tf.addfile(info, io.BytesIO(b"ok"))
    assert cae.detect_archive_format(tar_path) == "tar"

    sevenz = tmp_path / "pack.7z"
    sevenz.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"\x00" * 32)
    with pytest.raises(HTTPException) as exc_7z:
        cae.detect_archive_format(sevenz)
    assert exc_7z.value.status_code == 400
    assert ".7z" in exc_7z.value.detail

    rar = tmp_path / "pack.rar"
    rar.write_bytes(b"Rar!\x1a\x07\x00" + b"\x00" * 32)
    with pytest.raises(HTTPException) as exc_rar:
        cae.detect_archive_format(rar)
    assert exc_rar.value.status_code == 400
    assert ".rar" in exc_rar.value.detail

    unknown = tmp_path / "bad.bin"
    unknown.write_bytes(b"not an archive")
    with pytest.raises(HTTPException) as exc_unk:
        cae.detect_archive_format(unknown)
    assert exc_unk.value.status_code == 400


@pytest.mark.parametrize(
    "bad_name",
    [
        "../evil.txt",
        "pack/../../evil.txt",
        "/etc/passwd",
        "\\Windows\\System32\\cmd.exe",
        "C:/evil.txt",
        "pack/CON.txt",
        "pack/aux",
        "pack/bad<name>.txt",
        "pack/trail ",
        "pack/trail.",
        "pack/bad\x00name.txt",
    ],
)
def test_resolve_safe_extract_path_rejects_unsafe_paths(tmp_path: Path, bad_name: str) -> None:
    with pytest.raises(HTTPException) as exc:
        cae._resolve_safe_extract_path(bad_name, tmp_path)
    assert exc.value.status_code == 400


def test_resolve_safe_extract_path_normalizes_nfd_and_accepts_safe(tmp_path: Path) -> None:
    # Decomposed Japanese "が" (U+304B U+3099) normalizes to NFC "が" (U+304C)
    dest = cae._resolve_safe_extract_path("pack/か\u3099.wav", tmp_path)
    assert dest is not None
    assert dest == (tmp_path.resolve() / "pack" / "が.wav")
    assert cae._resolve_safe_extract_path("", tmp_path) is None
    assert cae._resolve_safe_extract_path("./", tmp_path) is None


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("__MACOSX/pack/manifest.json", True),
        ("pack/._manifest.json", True),
        ("pack/.DS_Store", True),
        ("pack/Icon\r", True),
        ("pack/Thumbs.db", True),
        ("pack/desktop.ini", True),
        ("pack/manifest.json", False),
        ("pack/refs/gentle.wav", False),
        ("", False),
    ],
)
def test_is_os_metadata_filtering(name: str, expected: bool) -> None:
    assert cae._is_os_metadata(name) is expected


def _build_legacy_zip(entries: dict[str, bytes], encoding: str) -> bytes:
    """Create a ZIP where non-ASCII filenames lack the UTF-8 flag (0x800) and are encoded in `encoding`."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for idx, (name, data) in enumerate(entries.items()):
            raw = name.encode(encoding)
            placeholder = f"p{idx:03d}" + ("x" * max(0, len(raw) - 4))
            assert len(placeholder.encode("ascii")) == len(raw)
            zf.writestr(placeholder, data)
    blob = buf.getvalue()
    for idx, name in enumerate(entries):
        raw = name.encode(encoding)
        placeholder = (f"p{idx:03d}" + ("x" * max(0, len(raw) - 4))).encode("ascii")
        blob = blob.replace(placeholder, raw)
    return blob


def test_zip_encoding_heuristic_gbk_vs_utf8() -> None:
    manifest = json.dumps(
        {
            "id": "alice",
            "name": "爱丽丝",
            "emotions": {"gentle": {"audio": "refs/温柔语音.wav", "text": "hello", "lang": "ja"}},
        },
        ensure_ascii=False,
    ).encode("utf-8")

    gbk_blob = _build_legacy_zip(
        {
            "alice/manifest.json": manifest,
            "alice/refs/温柔语音.wav": b"RIFF",
        },
        "gbk",
    )
    with zipfile.ZipFile(io.BytesIO(gbk_blob), "r") as zf:
        enc, refs = cae._choose_zip_name_encoding(zf)
        assert enc == "gb18030"
        decoded_names = [cae._decode_zip_member_name(info, enc, refs) for info in zf.infolist()]
        assert "alice/refs/温柔语音.wav" in decoded_names

    # Pure UTF-8 flagged zip returns utf-8 immediately
    utf8_buf = io.BytesIO()
    with zipfile.ZipFile(utf8_buf, "w") as zf:
        zf.writestr("alice/manifest.json", manifest)
        zf.writestr("alice/refs/温柔语音.wav", b"RIFF")
    with zipfile.ZipFile(io.BytesIO(utf8_buf.getvalue()), "r") as zf:
        enc, _refs = cae._choose_zip_name_encoding(zf)
        assert enc == "utf-8"
