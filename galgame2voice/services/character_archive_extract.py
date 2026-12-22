"""Archive format detection, safe extraction, ZIP encoding inference, and temp cleanup."""

from __future__ import annotations

import errno
from functools import partial
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tarfile
import time
from typing import Any, Callable, IO, Iterable
import unicodedata
import zipfile
import zlib

from fastapi import HTTPException

from galgame2voice.text_encoding import decode_text
from galgame2voice.utils.logger import describe_storage_error

MAX_IMPORT_BYTES = 8 * 1024 * 1024 * 1024  # 8 GiB
MAX_IMPORT_MEMBERS = 50000
EXTRACT_COPY_CHUNK_BYTES = 256 * 1024  # 256 KiB

SIZE_LIMIT_EXCEEDED_DETAIL = "角色包文件过大（上限 8 GiB），请精简无关文件后重试。"
MEMBER_LIMIT_EXCEEDED_DETAIL = "角色包里的文件太多（超过 50000 个），已停止导入。请确认选对了文件。"
LONG_PATH_DETAIL = (
    "角色包里的文件路径太长（超过 Windows 的 260 个字符限制），没能解压。"
    "请把程序文件夹移到更短的位置（例如 D:\\Galgame2Voice）后再导入。"
)

_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
)
_ILLEGAL_FOLDER_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')

# Antivirus or OneDrive may hold a just-written file for a moment (WinError 32).
TEMP_FILE_DELETE_WAIT_SECONDS = 1.5

# An upload that is still streaming keeps touching its file; a day without a
# change means the server that owned it stopped mid-import.
STALE_IMPORT_TEMP_SECONDS = 24 * 3600

# Names without the UTF-8 flag are in the zipping computer's code page. Simplified
# Chinese Windows (GBK) is the most common source, then Japanese Windows (cp932)
# and Traditional Chinese Windows (cp950, Big5).
_LEGACY_ZIP_ENCODINGS = ("utf-8", "gb18030", "cp932", "cp950")
_MAX_MANIFEST_PROBE_BYTES = 1024 * 1024
_MAX_MANIFEST_PROBE_COUNT = 8

# Files the operating system adds when a folder is zipped or browsed. They
# are never part of a package, and macOS's "Icon\r" would otherwise be
# rejected as an illegal name.
_OS_METADATA_NAMES = frozenset({".ds_store", "icon\r", "thumbs.db", "desktop.ini"})

logger = logging.getLogger("galgame2voice.services.character_archive_extract")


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
    if header.lstrip(b"\xef\xbb\xbf \t\r\n")[:9].lower().startswith((b"<!doctype", b"<html")):
        raise HTTPException(400, "这个文件其实是一个网页，不是压缩包，多半是下载链接失效或需要先登录。请回到下载页面重新下载。")
    raise HTTPException(400, "不支持的文件格式：请选择角色包 .zip 压缩包或直接选择角色包文件夹。")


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
            else "压缩包已损坏或没有下载完整，请重新下载后再导入。"
        )
        raise HTTPException(400, msg) from exc
