"""ZIP member filename encoding inference and manifest string extraction."""

from __future__ import annotations

import json
from typing import Any
import unicodedata
import zipfile

from galgame2voice.text_encoding import decode_text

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
