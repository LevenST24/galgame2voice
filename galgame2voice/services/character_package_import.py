"""Streaming character package archive (.zip / .tar) importer for /api/characters/import."""

from __future__ import annotations

import asyncio
from datetime import datetime
import errno
from functools import partial
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import sys
import tarfile
import tempfile
import time
from typing import Any, Callable, IO, Iterable
import unicodedata
import zipfile
import zlib

from fastapi import HTTPException, Request, status
from fastapi.responses import JSONResponse

from galgame2voice.config import get_settings
from galgame2voice.database.crud_modules.voice_profiles import update_voice_profile
from galgame2voice.database.models import VoiceProfileUpdate
from galgame2voice.database.session import get_db
from galgame2voice.schemas.character_manifest import read_manifest_text
from galgame2voice.services.character_behavior import (
    BEHAVIOR_FILENAME,
    clear_behavior_config_cache,
    validate_behavior_file,
)
from galgame2voice.services.character_identity import (
    AmbiguousProfileName,
    DuplicateCharacterId,
    OWN_VOICE_SUFFIX,
    identity_key,
    own_voice_name,
    owned_package_for_profile,
    select_profile,
)
from galgame2voice.services.character_manager import (
    CharacterManager,
    CharacterPackage,
    format_invalid_package_warning,
    get_character_manager,
)
from galgame2voice.services.character_voice_catalog import _move_folder, _resolved_path, get_character_voice_catalog
from galgame2voice.text_encoding import decode_text
from galgame2voice.utils.async_tasks import await_protected
from galgame2voice.utils.logger import describe_storage_error, sanitize_error_detail
from galgame2voice.utils.path_guard import contains_traversal_payload

MAX_IMPORT_BYTES = 8 * 1024 * 1024 * 1024  # 8 GiB
MAX_IMPORT_MEMBERS = 50000
STREAM_WRITE_BUFFER_BYTES = 1024 * 1024  # 1 MiB
EXTRACT_COPY_CHUNK_BYTES = 256 * 1024  # 256 KiB
MAX_PACKAGE_DISCOVERY_DEPTH = 3

NO_PACKAGE_FOUND_DETAIL = "没有找到角色包：需要包含 manifest.json 的文件夹"
SIZE_LIMIT_EXCEEDED_DETAIL = "角色包文件过大（上限 8 GiB），请精简无关文件后重试。"
MEMBER_LIMIT_EXCEEDED_DETAIL = "角色包里的文件太多（超过 50000 个），已停止导入。请确认选对了文件。"
LONG_PATH_DETAIL = (
    "角色包里的文件路径太长（超过 Windows 的 260 个字符限制），没能解压。"
    "请把程序文件夹移到更短的位置（例如 D:\\Galgame2Voice）后再导入。"
)

logger = logging.getLogger("galgame2voice.services.character_package_import")


def _package_missing_voice_weights(pkg: CharacterPackage) -> bool:
    """True when GPT or SoVITS does not resolve to a file the catalog accepts."""
    missing = CharacterManager._weight_needs_healing
    return missing(pkg.resolve_weight_path("gpt_weights")) or missing(pkg.resolve_weight_path("sovits_weights"))


def _package_import_meta(pkg: CharacterPackage) -> tuple[bool, bool]:
    """Returns (missing_voice_weights, has_behavior) for an imported character package."""
    return (
        _package_missing_voice_weights(pkg),
        (pkg.folder / BEHAVIOR_FILENAME).is_file(),
    )


def _sanitize_staged_behavior_files(staged: list[tuple[str, Path]]) -> list[str]:
    """Validates and normalizes optional root ``behavior.json`` in each staged package.

    Matching runtime semantics, an invalid or oversized ``behavior.json`` does not block
    importing the character package: it is removed from staging with a non-fatal warning.
    Valid files are canonicalized to lowercase ``behavior.json``.
    """
    warnings: list[str] = []
    for folder_name, src_dir in staged:
        resolved_dir = src_dir.resolve()
        try:
            matching_entries = [
                entry
                for entry in resolved_dir.iterdir()
                if entry.name.lower() == BEHAVIOR_FILENAME and (entry.is_file() or entry.is_symlink())
            ]
        except OSError:
            continue
        if not matching_entries:
            continue

        cfg, behavior_path, behavior_err = validate_behavior_file(resolved_dir)
        display_label = _manifest_display_name(resolved_dir) or folder_name

        if behavior_err is not None or cfg is None or behavior_path is None:
            for entry in matching_entries:
                try:
                    if entry.parent.resolve() == resolved_dir:
                        entry.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning("移除无效 behavior.json 失败 (%s): %s", entry, exc)
            reason = behavior_err or "格式无效"
            logger.warning("导入角色包「%s」时跳过无效的 behavior.json：%s", display_label, reason)
            warnings.append(f"角色包「{display_label}」的 behavior.json 无效，已跳过（{reason}）。")
            continue

        canonical = resolved_dir / BEHAVIOR_FILENAME
        # Remove secondary case-variant duplicates on case-sensitive filesystems.
        for entry in matching_entries:
            if entry.name != behavior_path.name and entry.parent.resolve() == resolved_dir:
                try:
                    entry.unlink(missing_ok=True)
                except OSError:
                    pass
        if behavior_path.name != BEHAVIOR_FILENAME:
            # Two-step rename works cleanly on both case-insensitive (Windows/macOS) and case-sensitive OSes.
            tmp_rename = resolved_dir / f".{BEHAVIOR_FILENAME}.{os.getpid()}.tmp"
            try:
                os.replace(behavior_path, tmp_rename)
                os.replace(tmp_rename, canonical)
            except OSError as exc:
                logger.warning("规范化 behavior.json 文件名失败 (%s): %s", behavior_path, exc)
                if tmp_rename.exists() and not canonical.exists():
                    try:
                        os.replace(tmp_rename, behavior_path)
                    except OSError:
                        pass
    return warnings


def _missing_package_detail(filename: str) -> str:
    name = filename.strip().lower()
    if name.endswith((".zip", ".tar", ".tgz", ".tar.gz")):
        return "这个压缩包里没有 manifest.json"
    return NO_PACKAGE_FOUND_DETAIL


_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
)
_ILLEGAL_FOLDER_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


class _ImportValidationError(Exception):
    pass


def _rmtree_force(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return

    def _clear_ro(func: Any, target: str, _exc: Any) -> None:
        try:
            st = os.lstat(target)
            if not stat.S_ISLNK(st.st_mode):
                needed = stat.S_IRWXU if stat.S_ISDIR(st.st_mode) else (stat.S_IRUSR | stat.S_IWUSR)
                os.chmod(target, stat.S_IMODE(st.st_mode) | needed)
            func(target)
        except OSError:
            pass

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_clear_ro)
    else:
        shutil.rmtree(path, onerror=_clear_ro)


# Antivirus or OneDrive may hold a just-written file for a moment (WinError 32).
TEMP_FILE_DELETE_WAIT_SECONDS = 1.5


def discard_temp_file(path: Path) -> bool:
    """Delete a temp file, waiting briefly if another program holds it; never raises.

    Returns True when the path is gone, False when it could not be removed.
    A file that stays locked is cleaned up later instead of failing the import or redeem that used it.
    """
    deadline = time.monotonic() + TEMP_FILE_DELETE_WAIT_SECONDS
    while True:
        try:
            path.unlink(missing_ok=True)
            return True
        except OSError as exc:
            held = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32, 33)
            if not held or time.monotonic() >= deadline:
                logger.warning("Could not delete temp file %s: %s", path.name, exc)
                return False
            time.sleep(0.1)


# An upload that is still streaming keeps touching its file; a day without a
# change means the server that owned it stopped mid-import.
STALE_IMPORT_TEMP_SECONDS = 24 * 3600


def sweep_import_leftovers(data_dir: Path, *, older_than: float | None = STALE_IMPORT_TEMP_SECONDS) -> int:
    """Delete uploads (up-*.bin), redeem links (dl-*.zip.import), and staging folders (imp-*) a crash left behind.

    Packages can be gigabytes, and nothing else ever removes these. With
    older_than=None (server startup, when no import can be running) every
    leftover goes; otherwise only those untouched for that many seconds.
    """
    temp_root = data_dir / "character_import"
    try:
        entries = list(temp_root.iterdir())
    except OSError:
        return 0
    cutoff = None if older_than is None else time.time() - older_than
    removed = 0
    for entry in entries:
        if not (
            entry.name.startswith("imp-")
            or (entry.name.startswith("up-") and entry.name.endswith(".bin"))
            or (entry.name.startswith("dl-") and entry.name.endswith(".zip.import"))
        ):
            continue
        try:
            if cutoff is not None and entry.lstat().st_mtime >= cutoff:
                continue
            if entry.is_dir() and not entry.is_symlink():
                _rmtree_force(entry)
            else:
                entry.unlink(missing_ok=True)
            removed += 1
        except OSError as exc:
            logger.warning("Could not remove leftover import file %s: %s", entry.name, exc)
    return removed


def detect_archive_format(archive_path: Path) -> str:
    """Detects 'zip' or 'tar' strictly from leading magic bytes."""
    with archive_path.open("rb") as fh:
        header = fh.read(512)
    if header.startswith(b"PK"):
        return "zip"
    if header.startswith(b"7z\xbc\xaf\x27\x1c"):
        raise HTTPException(400, "暂不支持 .7z 压缩包，请先解压后直接选择或拖入文件夹，或改用 .zip 格式。")
    if header.startswith(b"Rar!\x1a\x07"):
        raise HTTPException(400, "暂不支持 .rar 压缩包，请先解压后直接选择或拖入文件夹，或改用 .zip 格式。")
    if len(header) >= 262 and header[257:262] == b"ustar":
        return "tar"
    raise HTTPException(400, "不支持的文件格式：请选择角色包 .zip 压缩包或直接选择角色包文件夹。")


# Names without the UTF-8 flag are in the zipping computer's code page. Simplified
# Chinese Windows (GBK) is the most common source, then Japanese Windows (cp932)
# and Traditional Chinese Windows (cp950, Big5).
_LEGACY_ZIP_ENCODINGS = ("utf-8", "gb18030", "cp932", "cp950")
_MAX_MANIFEST_PROBE_BYTES = 1024 * 1024
_MAX_MANIFEST_PROBE_COUNT = 8


def _raw_zip_member_name(info: zipfile.ZipInfo) -> bytes | None:
    """The stored bytes of a name without the UTF-8 flag, else None.

    orig_filename is used because on Windows zipfile turns every 0x5C byte of
    filename into "/", and 0x5C is the second byte of many GBK and cp932
    characters (黒, 運, ソ, 表 ...).
    """
    if info.flag_bits & 0x800:
        return None
    try:
        return info.orig_filename.encode("cp437").split(b"\0", 1)[0]
    except UnicodeEncodeError:
        return None


def _add_portrait_sprite_paths(found: set[str], costume_id: str, entries: Any) -> None:
    costume = unicodedata.normalize("NFC", costume_id.replace("\\", "/")).strip("/")
    if not costume or not isinstance(entries, dict):
        return
    found.add(costume)
    for sprite in entries.values():
        if isinstance(sprite, dict) and isinstance(sprite.get("file"), str):
            filename = unicodedata.normalize("NFC", sprite["file"].replace("\\", "/")).rsplit("/", 1)[-1]
            if filename:
                found.add(filename)
                found.add(f"{costume}/{filename}")


def _manifest_strings(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> set[str]:
    """Every string and portrait costume/file path in a manifest.json or expressions.json member."""
    if info.file_size > _MAX_MANIFEST_PROBE_BYTES:
        return set()
    try:
        with zf.open(info) as fh:
            raw = fh.read(_MAX_MANIFEST_PROBE_BYTES + 1)
        if len(raw) > _MAX_MANIFEST_PROBE_BYTES:
            return set()
        data = json.loads(decode_text(raw))
    except Exception:
        return set()
    found: set[str] = set()
    if isinstance(data, dict):
        costumes = data.get("costumes")
        if isinstance(costumes, dict):
            for cid, costume in costumes.items():
                if isinstance(cid, str) and isinstance(costume, dict):
                    _add_portrait_sprite_paths(found, cid, costume.get("sprites"))
        sprites = data.get("sprites")
        if isinstance(sprites, dict):
            for cid, entries in sprites.items():
                if isinstance(cid, str):
                    _add_portrait_sprite_paths(found, cid, entries)
    stack: list[Any] = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, str):
            found.add(unicodedata.normalize("NFC", item.replace("\\", "/")).strip("/"))
    return found


def _zip_name_references(zf: zipfile.ZipFile) -> set[str]:
    """Paths (and their parent folders) that the archive's manifest.json and expressions.json name."""
    references: set[str] = set()
    probed = 0
    for info in zf.infolist():
        if info.filename.replace("\\", "/").rsplit("/", 1)[-1] in ("manifest.json", "expressions.json"):
            if probed >= _MAX_MANIFEST_PROBE_COUNT:
                break
            probed += 1
            references |= _manifest_strings(zf, info)
    for ref in list(references):
        parts = ref.split("/")
        references.update("/".join(parts[:i]) for i in range(1, len(parts)))
    return references


def _reference_score(name: str, references: set[str]) -> int:
    """How many trailing path parts of an archive name match a path the manifest refers to."""
    parts = unicodedata.normalize("NFC", name.replace("\\", "/")).strip("/").split("/")
    return max((len(parts) - i for i in range(len(parts)) if "/".join(parts[i:]) in references), default=0)


def _choose_zip_name_encoding(zf: zipfile.ZipFile) -> tuple[str, set[str]]:
    """Pick the one code page for the archive's unflagged names, with the manifest's paths.

    The candidate under which most names match the paths its manifest.json and
    portrait expressions.json files refer to is used. UTF-8 wins ties, so an
    archive whose names are all valid UTF-8 stays UTF-8 unless the manifest
    shows otherwise: some GBK names (微笑, 笑) happen to be valid UTF-8 bytes.
    Without a better match the fallback is GBK, which decodes almost any byte
    string.
    """
    raw_names = [(info, raw) for info in zf.infolist() if (raw := _raw_zip_member_name(info)) is not None]
    if not any(any(b >= 0x80 for b in raw) for _, raw in raw_names):
        return "utf-8", set()
    decoded: dict[str, list[str]] = {}
    for enc in _LEGACY_ZIP_ENCODINGS:
        try:
            decoded[enc] = [raw.decode(enc) for _, raw in raw_names]
        except UnicodeDecodeError:
            continue
    references = _zip_name_references(zf)

    def matches(names: list[str]) -> int:
        return sum(_reference_score(name, references) for name in names)

    best, score = "gb18030", matches(decoded.get("gb18030", []))
    for enc in ("cp932", "cp950"):
        if enc in decoded and (enc_score := matches(decoded[enc])) > score:
            best, score = enc, enc_score
    if "utf-8" in decoded and matches(decoded["utf-8"]) >= score:
        return "utf-8", references
    # A tie (say ASCII clip names under a Japanese folder name): Japanese bytes read as GBK land outside
    # GB2312's common characters, and GBK hanzi read as cp932 turn into half-width katakana.
    if (
        best == "gb18030"
        and "cp932" in decoded
        and matches(decoded["cp932"]) == score
        and not _plausible_gbk(decoded.get("gb18030"))
        and not any("\uff61" <= ch <= "\uff9f" for name in decoded["cp932"] for ch in name)
    ):
        return "cp932", references
    return best, references


def _plausible_gbk(names: list[str] | None) -> bool:
    if names is None:
        return False
    for name in names:
        for ch in name:
            if ord(ch) >= 0x80:
                try:
                    ch.encode("gb2312")
                except UnicodeEncodeError:
                    return False
    return True


def _decode_zip_member_name(
    info: zipfile.ZipInfo, encoding: str = "gb18030", references: set[str] | None = None
) -> str:
    raw = _raw_zip_member_name(info)
    if raw is None:
        return info.filename
    # UTF-8 goes first for GBK archives: GBK decodes almost anything, so a
    # genuinely UTF-8 name in a mixed archive would otherwise be garbled.
    order = ("utf-8", encoding) if encoding == "gb18030" else (encoding, "utf-8")
    candidates: list[str] = []
    for enc in dict.fromkeys((*order, *_LEGACY_ZIP_ENCODINGS)):
        try:
            candidates.append(raw.decode(enc))
        except UnicodeDecodeError:
            continue
    if not candidates:
        return info.filename
    # A GBK name like 笑 is valid UTF-8 too: the reading the manifest refers to wins.
    return max(candidates, key=lambda name: _reference_score(name, references or set()))


def _resolve_safe_extract_path(member_name: str, extract_root: Path) -> Path | None:
    if not member_name:
        return None
    # macOS stores names decomposed (NFD) while manifest.json is typed composed
    # (NFC); Windows and Linux treat the two as different files.
    member_name = unicodedata.normalize("NFC", member_name)
    if (
        "\x00" in member_name
        or any(ord(c) < 32 for c in member_name)
        or member_name.startswith(("/", "\\"))
        or ":" in member_name
    ):
        raise HTTPException(400, "压缩包内包含非法或绝对路径，已拒绝导入。")
    parts: list[str] = []
    for part in member_name.replace("\\", "/").split("/"):
        if not part or part == ".":
            continue
        if part == ".." or part.endswith((" ", ".")) or part.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
            raise HTTPException(400, f"压缩包内包含不安全路径「{part}」，已拒绝导入。")
        if _ILLEGAL_FOLDER_CHARS_RE.search(part):
            raise HTTPException(
                400,
                f"压缩包内包含不安全路径「{part}」，已拒绝导入。文件名含有 Windows 不允许的字符"
                '（\\ / : * ? " < > |），请在打包前改掉这些字符后重新打包。',
            )
        parts.append(part)
    if not parts:
        return None
    root = extract_root.resolve()
    dest = (root / Path(*parts)).resolve()
    if dest == root or not dest.is_relative_to(root):
        raise HTTPException(400, "压缩包内包含越界路径，已拒绝导入。")
    return dest


# Files the operating system adds when a folder is zipped or browsed. They
# are never part of a package, and macOS's "Icon\r" would otherwise be
# rejected as an illegal name.
_OS_METADATA_NAMES = frozenset({".ds_store", "icon\r", "thumbs.db", "desktop.ini"})


def _is_os_metadata(member_name: str) -> bool:
    parts = [part for part in member_name.replace("\\", "/").split("/") if part]
    if not parts:
        return False
    name = parts[-1]
    return "__MACOSX" in parts or name.startswith("._") or name.lower() in _OS_METADATA_NAMES


def _extract_members(
    members: Iterable[tuple[str, bool, Callable[[], IO[bytes] | None] | None]],
    extract_dir: Path,
    max_bytes: int,
) -> None:
    actual_total = 0
    member_count = 0
    for member_name, is_dir, open_src in members:
        member_count += 1
        if member_count > MAX_IMPORT_MEMBERS:
            raise HTTPException(413, MEMBER_LIMIT_EXCEEDED_DETAIL)
        if _is_os_metadata(member_name):
            continue
        dest = _resolve_safe_extract_path(member_name, extract_dir)
        if dest is None:
            continue
        if is_dir:
            dest.mkdir(parents=True, exist_ok=True)
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        src = open_src() if open_src else None
        if src is None:
            dest.write_bytes(b"")
            continue
        with src, dest.open("wb") as out:
            while chunk := src.read(EXTRACT_COPY_CHUNK_BYTES):
                actual_total += len(chunk)
                if actual_total > max_bytes:
                    raise HTTPException(413, SIZE_LIMIT_EXCEEDED_DETAIL)
                out.write(chunk)


def _is_long_path_error(exc: OSError) -> bool:
    winerror = getattr(exc, "winerror", None)
    return (
        winerror == 206
        or exc.errno == errno.ENAMETOOLONG
        or (winerror == 3 and bool(exc.filename) and len(str(exc.filename)) >= 248)
    )


def extract_archive_safely(
    archive_path: Path, fmt: str, extract_dir: Path, *, max_bytes: int = MAX_IMPORT_BYTES
) -> None:
    try:
        extract_dir.mkdir(parents=True, exist_ok=True)
        if fmt == "zip":
            with zipfile.ZipFile(archive_path, "r") as zf:
                if len(zf.infolist()) > MAX_IMPORT_MEMBERS:
                    raise HTTPException(413, MEMBER_LIMIT_EXCEEDED_DETAIL)
                name_encoding, name_references = _choose_zip_name_encoding(zf)

                def _zip_members() -> Iterable[tuple[str, bool, Callable[[], IO[bytes] | None] | None]]:
                    for info in zf.infolist():
                        mode = (info.external_attr >> 16) & 0xFFFF
                        if stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR):
                            raise HTTPException(400, "压缩包内包含符号链接或特殊文件，已拒绝导入。")
                        name = _decode_zip_member_name(info, name_encoding, name_references)
                        is_dir = info.is_dir() or name.endswith(("/", "\\"))
                        yield name, is_dir, None if is_dir else partial(zf.open, info, "r")

                _extract_members(_zip_members(), extract_dir, max_bytes)
            return

        with tarfile.open(archive_path, mode="r:", encoding="utf-8") as tf:

            def _tar_members() -> Iterable[tuple[str, bool, Callable[[], IO[bytes] | None] | None]]:
                for m in tf:
                    if not (m.isfile() or m.isdir()):
                        raise HTTPException(400, "归档内包含符号链接或特殊文件，已拒绝导入。")
                    yield m.name, m.isdir(), None if m.isdir() else partial(tf.extractfile, m)

            _extract_members(_tar_members(), extract_dir, max_bytes)
    except HTTPException:
        raise
    except (zipfile.BadZipFile, tarfile.TarError, zlib.error, RuntimeError, OSError, EOFError, ValueError) as exc:
        if isinstance(exc, OSError):
            if storage_msg := describe_storage_error(exc):
                raise HTTPException(507, storage_msg) from exc
            if _is_long_path_error(exc):
                raise HTTPException(409, LONG_PATH_DETAIL) from exc
            if isinstance(exc, PermissionError):
                raise HTTPException(403, "数据目录没有写入权限，角色包未能导入。请把程序文件夹移到有写入权限的位置后重试。") from exc
        if fmt != "zip":
            raise HTTPException(400, "读取文件夹归档失败，请重新选择角色包后重试。") from exc
        msg = (
            "压缩包设有密码，请先解压后再导入角色包文件夹。"
            if "encrypted" in str(exc).lower()
            else "压缩包已损坏或不是有效的 .zip 文件。"
        )
        raise HTTPException(400, msg) from exc


def _resolve_folder_name(raw_name: str, pkg_dir: Path | None = None) -> str:
    base = (raw_name or "").replace("\\", "/").strip("/").rsplit("/", 1)[-1].strip()
    if pkg_dir is not None:
        for ext in (".tar.gz", ".zip", ".tar", ".tgz"):
            if base.lower().endswith(ext):
                base = base[: -len(ext)]
                break
        if not base.strip(". "):
            try:
                raw = json.loads(read_manifest_text(pkg_dir / "manifest.json"))
                base = next(
                    (
                        raw[k]
                        for k in ("id", "name")
                        if isinstance(raw, dict) and isinstance(raw.get(k), str) and raw[k].strip()
                    ),
                    "",
                )
            except Exception:
                base = ""
    cleaned = _ILLEGAL_FOLDER_CHARS_RE.sub("_", base.strip()).strip(". ")[:100].rstrip(". ")
    if not cleaned or cleaned in {".", ".."}:
        return "character_package"
    return f"_{cleaned}" if cleaned.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES else cleaned


def _is_portrait_manifest(cur_dir: Path, manifest_file: Path, depth: int) -> bool:
    if depth == 0 or cur_dir.name.lower() != "portrait":
        return False
    try:
        raw = json.loads(read_manifest_text(manifest_file))
        return isinstance(raw, dict) and ("sprites" in raw or "costumes" in raw) and "emotions" not in raw
    except Exception:
        return False


def discover_extracted_packages(extract_dir: Path, *, filename: str = "") -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    saw_background_pack = False

    def _walk(cur_dir: Path, depth: int) -> None:
        nonlocal saw_background_pack
        manifest_file = cur_dir / "manifest.json"
        if manifest_file.is_file() and not _is_portrait_manifest(cur_dir, manifest_file, depth):
            try:
                raw = json.loads(read_manifest_text(manifest_file))
            except Exception:
                raw = None
            if isinstance(raw, dict) and isinstance(raw.get("backgrounds"), list) and "emotions" not in raw:
                saw_background_pack = True
                return
            found.append(
                (_resolve_folder_name(filename, cur_dir) if depth == 0 else _resolve_folder_name(cur_dir.name), cur_dir)
            )
            return
        if depth >= MAX_PACKAGE_DISCOVERY_DEPTH:
            return
        for child in sorted(cur_dir.iterdir(), key=lambda p: p.name):
            if child.is_dir() and not child.is_symlink() and child.name != "__MACOSX":
                _walk(child, depth + 1)

    _walk(extract_dir, 0)
    if not found and saw_background_pack:
        raise HTTPException(
            422,
            "这是背景包，不是角色包；请把背景包文件夹放进程序目录下的 backgrounds 文件夹，无需重启程序，刷新网页即可。",
        )
    if not found:
        raise HTTPException(422, _missing_package_detail(filename))
    seen: set[str] = set()
    for folder_name, _ in found:
        if folder_name in seen:
            raise HTTPException(422, f"导入内容中包含多个同名角色包文件夹「{folder_name}」，请重命名后重试。")
        seen.add(folder_name)
    return found


async def _stream_request_to_file(request: Request, archive_path: Path, max_bytes: int = MAX_IMPORT_BYTES) -> None:
    raw_cl = (request.headers.get("content-length") or "").strip()
    if raw_cl.isdigit() and int(raw_cl) > max_bytes:
        raise HTTPException(413, SIZE_LIMIT_EXCEEDED_DETAIL)
    total, buf = 0, bytearray()
    fh = await asyncio.to_thread(archive_path.open, "wb")
    try:
        async for chunk in request.stream():
            total += len(chunk)
            if total > max_bytes:
                raise HTTPException(413, SIZE_LIMIT_EXCEEDED_DETAIL)
            buf.extend(chunk)
            if len(buf) >= STREAM_WRITE_BUFFER_BYTES:
                await asyncio.to_thread(fh.write, bytes(buf))
                buf.clear()
        if buf:
            await asyncio.to_thread(fh.write, bytes(buf))
    finally:
        await asyncio.to_thread(fh.close)
    if total == 0:
        raise HTTPException(400, "未收到角色包数据，请选择 .zip 压缩包或角色包文件夹。")


def _backup_installed_folder(
    folder_name: str,
    chars_dir: Path,
    backup_root: Path,
    backups: list[tuple[Path, Path]],
    ts: str,
) -> Path | None:
    target = chars_dir / folder_name
    if not target.exists():
        return None
    backup_root.mkdir(parents=True, exist_ok=True)
    # One backup per package: repeated overwrites of multi-GB packages would otherwise fill the disk unseen.
    older = re.compile(rf"{re.escape(folder_name)}-\d{{8}}-\d{{6}}")
    for old in backup_root.iterdir():
        if old.is_dir() and older.fullmatch(old.name):
            _rmtree_force(old)
    backup = backup_root / f"{folder_name}-{ts}"
    _move_folder(target, backup)
    backups.append((target, backup))
    return backup


_VOICE_FILE_COLUMNS = ("gpt_weights_path", "sovits_weights_path", "ref_audio_path")


async def _files_other_voices_use(folder_names: list[str], chars_dir: Path, char_mgr: Any) -> dict[str, set[str]]:
    """Files in each folder that a voice other than that folder's own character points at, relative to the folder."""
    async with get_db() as conn:
        cursor = await conn.execute("SELECT * FROM voice_profiles ORDER BY id;")
        rows = [dict(row) for row in await cursor.fetchall()]

    def _scan() -> dict[str, set[str]]:
        found: dict[str, set[str]] = {}
        for folder_name in folder_names:
            folder = (chars_dir / folder_name).resolve()
            for row in rows:
                own = owned_package_for_profile(row, rows, char_mgr)
                if own is not None and Path(own.folder_path).resolve() == folder:
                    continue  # The character's own voice follows the new manifest.
                for key in _VOICE_FILE_COLUMNS:
                    used = _resolved_path(row.get(key))
                    if used is not None and used != folder and used.is_relative_to(folder):
                        found.setdefault(folder_name, set()).add(used.relative_to(folder).as_posix())
        return found

    return await asyncio.to_thread(_scan)


def _safe_relative_package_path(value: str) -> str | None:
    """Return a clean package-relative POSIX path, or None before touching the filesystem."""
    clean = re.sub(r"^[\s\"']+|[\s\"']+$", "", value)
    if not clean or contains_traversal_payload(clean):
        return None
    norm = clean.replace("\\", "/")
    path = Path(norm)
    if path.is_absolute() or path.anchor or ":" in norm or not path.parts or ".." in path.parts:
        return None
    return path.as_posix()


def _keep_left_out_files(target: Path, backup: Path, used_elsewhere: set[str], carried: set[Path]) -> None:
    """Link back from the backup the files the update left out that are still needed.

    That is the weights the new manifest names (an update may skip the large model files) and
    files other voices use. Links, never moves: the backup must stay whole for a rollback.
    Files kept only for other voices go into carried, so the character's own voice moves off them.
    """
    try:
        raw = json.loads(read_manifest_text(target / "manifest.json"))
    except (OSError, ValueError):
        raw = None
    named = set()
    if isinstance(raw, dict):
        for key in ("gpt_weights", "sovits_weights"):
            if isinstance(value := raw.get(key), str) and (safe_rel := _safe_relative_package_path(value)):
                named.add(safe_rel)
    root, old_root = target.resolve(), backup.resolve()
    for rel in named | used_elsewhere:
        if _safe_relative_package_path(rel) is None:
            continue
        dest, src = target / rel, backup / rel
        try:
            dest_path, src_path = dest.resolve(), src.resolve()
            if not dest_path.is_relative_to(root) or not src_path.is_relative_to(old_root):
                continue
            if dest.exists() or not src_path.is_file():
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                dest.hardlink_to(src_path)
            except OSError:
                try:
                    shutil.copyfile(src_path, dest)
                except OSError:
                    dest.unlink(missing_ok=True)
                    raise
        except OSError as exc:
            logger.warning("更新角色包时没能保留旧文件 %s：%s", rel, exc)
            continue
        if rel not in named:
            carried.add(dest_path)


def _place_packages(
    staged: list[tuple[str, Path]],
    chars_dir: Path,
    backup_root: Path,
    placed: list[Path],
    backups: list[tuple[Path, Path]],
    used_elsewhere: dict[str, set[str]],
    carried: set[Path],
) -> None:
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    for folder_name, src_dir in staged:
        backup = _backup_installed_folder(folder_name, chars_dir, backup_root, backups, ts)
        target = chars_dir / folder_name
        _move_folder(src_dir, target)
        placed.append(target)
        if backup is not None:
            _keep_left_out_files(target, backup, used_elsewhere.get(folder_name, set()), carried)


def _retire_other_folders(
    folder_names: list[str], chars_dir: Path, backup_root: Path, backups: list[tuple[Path, Path]]
) -> None:
    """Move aside folders that already use a staged package's display name."""
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    for folder_name in folder_names:
        _backup_installed_folder(folder_name, chars_dir, backup_root, backups, ts)


def _manifest_display_name(pkg_dir: Path) -> str:
    try:
        raw = json.loads(read_manifest_text(pkg_dir / "manifest.json"))
    except (OSError, UnicodeDecodeError, ValueError):
        return ""
    name = raw.get("name") if isinstance(raw, dict) else None
    return name.strip() if isinstance(name, str) else ""


def _display_name_occupants(staged: list[tuple[str, Path]], chars_dir: Path) -> list[tuple[str, str]]:
    """(display name, installed folder) when another folder on disk already has that name."""
    installed: dict[str, str] = {}
    try:
        entries = [item for item in chars_dir.iterdir() if item.is_dir()]
    except OSError:
        entries = []
    for item in entries:
        if key := identity_key(name := _manifest_display_name(item)):
            installed.setdefault(key, item.name)
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for folder_name, src_dir in staged:
        name = _manifest_display_name(src_dir)
        taken = installed.get(identity_key(name), "") if name else ""
        if taken and taken != folder_name and taken not in seen:
            seen.add(taken)
            found.append((name, taken))
    return found


def _missing_character_audio(path: str) -> bool:
    """A reference that lived under characters/ and is no longer there."""
    raw = path.strip().strip("\"'")
    if not raw:
        return False
    settings = get_settings()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = settings.project_root / candidate
    try:
        resolved = candidate.resolve()
        root = settings.characters_dir.resolve()
    except OSError:
        return False
    if resolved != root and not resolved.is_relative_to(root):
        return False
    return not resolved.is_file()


def _manifest_id_key(pkg_dir: Path) -> str | None:
    manifest_file = pkg_dir / "manifest.json"
    if not manifest_file.is_file():
        return None
    try:
        raw = json.loads(read_manifest_text(manifest_file))
    except Exception:
        return None
    pkg_id = raw.get("id") if isinstance(raw, dict) else None
    return (identity_key(pkg_id) or None) if isinstance(pkg_id, str) else None


def _target_installed_folders(staged: list[tuple[str, Path]], chars_dir: Path) -> list[tuple[str, Path]]:
    """Send an update of an installed character to that character's folder.

    The folder name comes from the zip's file name, so 「爱丽丝 (1).zip」 for the installed
    「爱丽丝」 would land in a second folder and fail as a duplicate id. Matching by manifest id
    turns it into the usual 「已有同名角色包」 question, and overwrite replaces the right folder.
    """
    installed: dict[str, str | None] = {}
    try:
        for item in chars_dir.iterdir():
            if item.is_dir() and (key := _manifest_id_key(item)):
                installed[key] = None if key in installed else item.name
    except OSError:
        return staged
    if not installed:
        return staged
    taken = {name for name, _ in staged}
    result: list[tuple[str, Path]] = []
    for folder_name, src_dir in staged:
        key = _manifest_id_key(src_dir)
        current = installed.get(key) if key else None
        if current and current != folder_name and current not in taken:
            taken.discard(folder_name)
            taken.add(current)
            folder_name = current
        result.append((folder_name, src_dir))
    return result


def _clear_for_restore(target: Path) -> bool:
    """Empty the spot a backup goes back to. Files another program still holds are moved aside with their folder."""
    for attempt in range(3):
        if attempt:
            time.sleep(0.25)
        _rmtree_force(target)
        if not target.exists():
            return True
    temp_root = get_settings().data_dir / "character_import"
    aside: Path | None = None
    try:
        temp_root.mkdir(parents=True, exist_ok=True)
        aside = Path(tempfile.mkdtemp(prefix="imp-", dir=str(temp_root)))
        os.rename(target, aside / target.name)
    except OSError as exc:
        if aside is not None:
            _rmtree_force(aside)
        logger.warning("Could not clear %s to restore its backup: %s", target, exc)
        return False
    return True


async def _rollback_and_rescan(
    placed: list[Path], backups: list[tuple[Path, Path]], catalog: Any, char_mgr: Any
) -> None:
    def _undo_fs() -> None:
        for target in placed:
            _rmtree_force(target)
        for orig_target, backup in reversed(backups):
            # A rename never lands inside a folder that is still there; on failure the backup stays where it is.
            if backup.exists() and _clear_for_restore(orig_target):
                try:
                    _move_folder(backup, orig_target)
                except OSError as exc:
                    logger.warning("Could not restore %s from %s: %s", orig_target, backup, exc)

    await asyncio.to_thread(_undo_fs)
    try:
        await catalog.rescan_packages_unlocked(character_manager=char_mgr, db_factory=get_db)
    except DuplicateCharacterId:
        pass
    finally:
        clear_behavior_config_cache()


def _staged_identities(staged: list[tuple[str, Path]]) -> list[tuple[str, str, list[str]]]:
    """Name, id, and id plus aliases from each staged manifest; a broken manifest is left to validation."""
    found: list[tuple[str, str, list[str]]] = []
    for _folder, src_dir in staged:
        try:
            data = json.loads(read_manifest_text(src_dir / "manifest.json"))
        except (OSError, ValueError):
            continue
        raw_name = data.get("name") if isinstance(data, dict) else None
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        raw_aliases = data.get("aliases")
        aliases = [a for a in raw_aliases if isinstance(a, str) and a.strip()] if isinstance(raw_aliases, list) else []
        raw_id = data.get("id")
        package_id = raw_id if isinstance(raw_id, str) else ""
        found.append((raw_name.strip(), package_id, [x for x in (package_id, *aliases) if x]))
    return found


async def _own_voice_clashes(staged: list[tuple[str, Path]], char_mgr: Any) -> list[dict[str, Any]]:
    """Voices the user made that a new package would take over: same name or alias, no package behind them."""
    identities = await asyncio.to_thread(_staged_identities, staged)
    if not identities:
        return []
    async with get_db() as conn:
        cursor = await conn.execute("SELECT * FROM voice_profiles ORDER BY id;")
        rows = await cursor.fetchall()
    own_rows = [row for row in rows if char_mgr.get_character(row["name"]) is None]
    clashes: list[dict[str, Any]] = []
    for name, package_id, aliases in identities:
        if char_mgr.get_character(name) is not None:
            continue  # An update of an installed package keeps its own voice.
        rest = list(own_rows)
        while rest:
            try:
                row = select_profile(rest, name, aliases)
            except AmbiguousProfileName:
                break  # Sync already refuses to touch an ambiguous name.
            if row is None:
                break
            rest = [r for r in rest if r["id"] != row["id"]]
            if all(c["profile_id"] != row["id"] for c in clashes):
                clashes.append(
                    {
                        "package": name, "package_id": package_id,
                        "profile_id": row["id"], "profile_name": row["name"], "snap": dict(row),
                    }
                )
    return clashes


async def _rename_own_voices(clashes: list[dict[str, Any]]) -> list[tuple[int, str]]:
    """Move each clashing voice out of the package's way; returns (id, old name) to undo."""
    renamed: list[tuple[int, str]] = []
    async with get_db() as conn:
        cursor = await conn.execute("SELECT name FROM voice_profiles;")
        taken = {identity_key(row["name"]) for row in await cursor.fetchall()}
        taken.update(identity_key(c["package"]) for c in clashes)
        for clash in clashes:
            new_name = own_voice_name(clash["profile_name"], taken)
            await conn.execute(
                "UPDATE voice_profiles SET name = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?;",
                (new_name, clash["profile_id"]),
            )
            renamed.append((clash["profile_id"], clash["profile_name"]))
            clash["renamed_to"] = new_name
        await conn.commit()
    return renamed


async def _claim_own_voices(clashes: list[dict[str, Any]]) -> None:
    """Mark each clashing voice as the package's, so the rescan takes it over instead of keeping both."""
    async with get_db() as conn:
        for clash in clashes:
            await conn.execute(
                "UPDATE voice_profiles SET package_id = ? WHERE id = ?;", (clash["package_id"], clash["profile_id"])
            )
        await conn.commit()


_OWN_VOICE_COLS = (
    "name", "description", "gpt_weights_path", "sovits_weights_path",
    "ref_audio_path", "prompt_text", "prompt_lang", "text_lang", "system_prompt",
)


async def _restore_own_voices(snapshots: list[dict[str, Any]]) -> None:
    if not snapshots:
        return
    async with get_db() as conn:
        for snap in snapshots:
            try:
                await update_voice_profile(
                    conn, snap["id"], VoiceProfileUpdate(**{k: snap[k] for k in _OWN_VOICE_COLS})
                )
            except sqlite3.IntegrityError:
                logger.warning("导入失败后无法恢复音色原名：%s", snap["name"])
            await conn.execute("UPDATE voice_profiles SET package_id = ? WHERE id = ?;", (snap.get("package_id"), snap["id"]))
        await conn.commit()


def _validate_placed_packages(mgr: Any, placed: list[Path], out_pkgs: list[CharacterPackage]) -> None:
    with mgr._catalog_lock:
        by_folder = {pkg.folder.resolve(): pkg for pkg in mgr._packages.values()}
    resolved, invalid = [], []
    for target in placed:
        pkg = by_folder.get(target.resolve())
        if pkg is None:
            raise _ImportValidationError(f"角色包「{target.name}」缺少有效的 manifest.json。")
        resolved.append(pkg)
        if not pkg.is_valid:
            invalid.append(pkg)
    if invalid:
        raise _ImportValidationError(format_invalid_package_warning(invalid) or "导入的角色包不合格。")
    for pkg in resolved:
        if mgr.get_character(pkg.name) is not pkg:
            raise _ImportValidationError(
                f"角色包「{pkg.folder.name}」的角色名「{pkg.name}」与已有角色冲突，请修改 manifest.json 中的 name 或覆盖原角色包。"
            )
    out_pkgs.clear()
    out_pkgs.extend(resolved)


async def import_character_archive_file(
    request: Request, archive_path: Path, *, filename: str = "", overwrite: bool = False, same_name: str = ""
) -> dict[str, Any] | JSONResponse:
    """Safely unpacks, validates, and installs character package(s) from a local archive file."""
    settings = get_settings()
    temp_root = settings.data_dir / "character_import"
    await asyncio.to_thread(temp_root.mkdir, parents=True, exist_ok=True)
    staging_dir = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="imp-", dir=str(temp_root)))

    try:
        def _prepare() -> tuple[list[tuple[str, Path]], list[str]]:
            fmt = detect_archive_format(archive_path)
            extract_archive_safely(archive_path, fmt, staging_dir / "extracted", max_bytes=MAX_IMPORT_BYTES)
            discard_temp_file(archive_path)
            discovered_pkgs = discover_extracted_packages(staging_dir / "extracted", filename=filename)
            behavior_warns = _sanitize_staged_behavior_files(discovered_pkgs)
            return discovered_pkgs, behavior_warns

        staged, behavior_warnings = await asyncio.to_thread(_prepare)
        lock = getattr(request.app.state, "character_rescan_lock", None)
        if lock is None:
            lock = request.app.state.character_rescan_lock = asyncio.Lock()

        char_mgr, catalog = get_character_manager(), get_character_voice_catalog()
        async with lock:
            chars_dir = char_mgr.characters_dir
            await asyncio.to_thread(chars_dir.mkdir, parents=True, exist_ok=True)
            staged = await asyncio.to_thread(_target_installed_folders, staged, chars_dir)
            existing = [name for name, _ in staged if (chars_dir / name).exists()]
            occupants = await asyncio.to_thread(_display_name_occupants, staged, chars_dir)
            # 同文件夹的更新和换文件夹的同名角色都要先列出来，确认后才挪走。
            blocked = list(dict.fromkeys([*existing, *(folder for _display, folder in occupants)]))
            if blocked and not overwrite:
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={
                        "code": "package_exists",
                        "names": blocked,
                        "detail": f"已有同名角色包：{'、'.join(blocked)}",
                    },
                )
            retired_names = {display for display, _folder in occupants}

            # A voice the user made under the same name would silently get the package's persona and files.
            clashes = await _own_voice_clashes(staged, char_mgr)
            if clashes and same_name not in ("replace", "keep_both"):
                names = [c["profile_name"] for c in clashes]
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={
                        "code": "own_voice_same_name",
                        "names": names,
                        "suffix": OWN_VOICE_SUFFIX,
                        "detail": f"你自己建的音色和角色包同名：{'、'.join(names)}",
                    },
                )

            placed: list[Path] = []
            backups: list[tuple[Path, Path]] = []
            snapshots: list[dict[str, Any]] = []
            carried: set[Path] = set()

            async def _undo() -> None:
                await _restore_own_voices(snapshots)
                await _rollback_and_rescan(placed, backups, catalog, char_mgr)

            try:
                if clashes and same_name in ("keep_both", "replace"):
                    snapshots.extend(c["snap"] for c in clashes)
                    if same_name == "keep_both":
                        await _rename_own_voices(clashes)
                    else:
                        await _claim_own_voices(clashes)
                backup_root = settings.data_dir / "replaced_characters"
                if occupants:
                    await asyncio.to_thread(
                        _retire_other_folders, [folder for _display, folder in occupants], chars_dir, backup_root, backups
                    )
                used_elsewhere = await _files_other_voices_use(existing, chars_dir, char_mgr)
                await asyncio.to_thread(
                    _place_packages, staged, chars_dir, backup_root, placed, backups, used_elsewhere, carried
                )
            except BaseException as exc:
                await await_protected(_undo())
                if not isinstance(exc, Exception):
                    raise
                if isinstance(exc, PermissionError):
                    raise HTTPException(
                        status.HTTP_409_CONFLICT,
                        "角色包文件夹正被其他程序占用，没能替换，原来的角色包没有改动。"
                        "请关闭打开这个文件夹的窗口或程序（例如资源管理器、播放器、杀毒软件）后再试。",
                    ) from exc
                raise HTTPException(500, f"移动角色包失败：{sanitize_error_detail(exc)}") from exc

            imported_pkgs: list[CharacterPackage] = []
            try:
                rescan_res = await catalog.rescan_packages_unlocked(
                    character_manager=char_mgr,
                    db_factory=get_db,
                    validate_before_sync=lambda mgr, _: _validate_placed_packages(mgr, placed, imported_pkgs),
                )
                imported_items: list[dict[str, Any]] = []
                async with get_db() as conn:
                    for pkg in imported_pkgs:
                        prof = await catalog.resolve_profile_by_name(conn, pkg.name, character_manager=char_mgr)
                        if prof is None:
                            raise _ImportValidationError(
                                f"角色包「{pkg.name}」未能同步为可用音色，请检查是否存在同名音色冲突。"
                            )
                        if same_name == "replace" and any(c["profile_id"] == prof.id for c in clashes):
                            d = await asyncio.to_thread(CharacterManager._resolve_package_profile_defaults, pkg)
                            await update_voice_profile(
                                conn, prof.id, VoiceProfileUpdate(
                                    name=pkg.name, description=pkg.manifest.description,
                                    gpt_weights_path=d["gpt_weights"], sovits_weights_path=d["sovits_weights"],
                                    ref_audio_path=d["ref_audio_str"], prompt_text=d["prompt_text"],
                                    prompt_lang=d["prompt_lang"], text_lang="ja",
                                    system_prompt=d["system_prompt"],
                                ),
                            )
                        elif pkg.name in retired_names and _missing_character_audio(prof.ref_audio_path or ""):
                            # 旧文件夹已经备份走了，原来的参考音还指着那边。换成新包里的。
                            d = await asyncio.to_thread(CharacterManager._resolve_package_profile_defaults, pkg)
                            await update_voice_profile(
                                conn, prof.id, VoiceProfileUpdate(
                                    ref_audio_path=d["ref_audio_str"],
                                    prompt_text=d["prompt_text"],
                                    prompt_lang=d["prompt_lang"],
                                ),
                            )
                        # Old files kept only for a custom voice must not hold the character on its old model.
                        stale = [
                            k for k in _VOICE_FILE_COLUMNS
                            if (resolved := _resolved_path(getattr(prof, k, None))) in carried
                            and resolved.is_relative_to(pkg.folder)
                        ]
                        if stale:
                            d = await asyncio.to_thread(CharacterManager._resolve_package_profile_defaults, pkg)
                            fresh = {
                                "gpt_weights_path": d["gpt_weights"], "sovits_weights_path": d["sovits_weights"],
                                "ref_audio_path": d["ref_audio_str"], "prompt_text": d["prompt_text"],
                                "prompt_lang": d["prompt_lang"],
                            }
                            if "ref_audio_path" in stale:
                                stale += ["prompt_text", "prompt_lang"]
                            await update_voice_profile(conn, prof.id, VoiceProfileUpdate(**{k: fresh[k] for k in stale}))
                        missing_weights, has_behavior = await asyncio.to_thread(_package_import_meta, pkg)
                        imported_items.append(
                            {
                                "name": pkg.name,
                                "folder": pkg.folder.name,
                                "character_id": pkg.id,
                                "profile_id": prof.id,
                                "missing_voice_weights": missing_weights,
                                "has_behavior": has_behavior,
                            }
                        )
                    if same_name == "replace" and clashes:
                        taken_ids = {item["profile_id"] for item in imported_items}
                        unclaimed = [c for c in clashes if c["profile_id"] not in taken_ids]
                        for clash in unclaimed:
                            await conn.execute(
                                "UPDATE voice_profiles SET package_id = ? WHERE id = ?;",
                                (clash["snap"].get("package_id"), clash["profile_id"]),
                            )
                        if unclaimed:
                            await conn.commit()
            except (_ImportValidationError, DuplicateCharacterId, HTTPException) as exc:
                await await_protected(_undo())
                raise HTTPException(422, str(getattr(exc, "detail", exc))) from exc
            except BaseException:
                await await_protected(_undo())
                raise

            clear_behavior_config_cache()

            combined_warnings = [w for w in (rescan_res["catalog_warning"], *behavior_warnings) if w]
            return {
                "status": "ok",
                "imported": imported_items,
                "active_profile_id": rescan_res["active_profile_id"],
                "total_profiles": rescan_res["total_profiles"],
                "catalog_warning": "".join(combined_warnings) or None,
                "behavior_warnings": behavior_warnings,
                "kept_own_voices": [
                    {"name": c["profile_name"], "renamed_to": c["renamed_to"]} for c in clashes if "renamed_to" in c
                ],
            }
    finally:
        await asyncio.to_thread(_rmtree_force, staging_dir)


async def import_character_archive(
    request: Request, *, filename: str = "", overwrite: bool = False, same_name: str = ""
) -> dict[str, Any] | JSONResponse:
    """Streams, safely unpacks, validates, and installs character package(s)."""
    temp_root = get_settings().data_dir / "character_import"
    await asyncio.to_thread(temp_root.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread(sweep_import_leftovers, temp_root.parent)
    fd, raw_upload = await asyncio.to_thread(tempfile.mkstemp, prefix="up-", suffix=".bin", dir=str(temp_root))
    os.close(fd)
    upload_path = Path(raw_upload)
    try:
        await _stream_request_to_file(request, upload_path, MAX_IMPORT_BYTES)
        return await import_character_archive_file(
            request, upload_path, filename=filename, overwrite=overwrite, same_name=same_name
        )
    finally:
        await asyncio.to_thread(discard_temp_file, upload_path)
