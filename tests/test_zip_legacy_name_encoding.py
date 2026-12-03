"""Zips made by Windows Explorer store names in the local code page without
the UTF-8 flag.

A Japanese Windows zip (cp932) used to be decoded as GBK, so files landed
under garbled names and the manifest's reference audio was "missing". On
Windows, zipfile also turns every 0x5C byte of such a name into "/", and 0x5C
is the second byte of characters such as 黒 (GBK) and ソ (cp932), which split
those names into bogus folders.
"""

from __future__ import annotations

import io
import json
import struct
import tracemalloc
import zipfile

import pytest

from galgame2voice.services import character_package_import as cpi
from galgame2voice.services.character_package_import import extract_archive_safely
from galgame2voice.services.portrait_manifest import load_portrait_manifest


def _legacy_zip(entries: dict[str, bytes], enc: str) -> bytes:
    """A zip whose names are stored in `enc` bytes without the UTF-8 flag."""
    buf = io.BytesIO()
    swaps = []
    with zipfile.ZipFile(buf, "w") as zf:
        for i, (name, data) in enumerate(entries.items()):
            raw = name.encode(enc)
            placeholder = (f"{i:02d}" + "q" * len(raw))[: len(raw)]
            swaps.append((placeholder.encode(), raw))
            zf.writestr(placeholder, data)
    blob = buf.getvalue()
    for placeholder, raw in swaps:
        blob = blob.replace(placeholder, raw)
    return blob


def _manifest(audio: str) -> bytes:
    return json.dumps({
        "id": "yuzu", "name": "柚子",
        "emotions": {"gentle": {"audio": audio, "text": "声。", "lang": "ja"}},
    }, ensure_ascii=False).encode()


def _extracted(tmp_path, blob: bytes) -> list[str]:
    archive = tmp_path / "a.zip"
    archive.write_bytes(blob)
    out = tmp_path / "out"
    extract_archive_safely(archive, "zip", out)
    return sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())


@pytest.mark.parametrize(("enc", "audio"), [
    ("cp932", "refs/通常ボイス.wav"),
    ("cp932", "refs/ソフト.wav"),
    ("gbk", "refs/温柔语气.wav"),
    ("gbk", "refs/黒猫.wav"),
])
@pytest.mark.parametrize("windows", [False, True])
def test_legacy_zip_names_extract_under_their_real_name(tmp_path, monkeypatch, enc, audio, windows):
    blob = _legacy_zip({"yuzu/manifest.json": _manifest(audio), f"yuzu/{audio}": b"RIFF"}, enc)
    if windows:
        monkeypatch.setattr(zipfile.os, "sep", "\\")  # what zipfile sees on Windows
    archive = tmp_path / "a.zip"
    archive.write_bytes(blob)
    out = tmp_path / "out"
    extract_archive_safely(archive, "zip", out)
    monkeypatch.undo()
    names = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())
    assert names == sorted(["yuzu/manifest.json", f"yuzu/{audio}"])


def test_utf8_names_without_the_flag_stay_utf8(tmp_path):
    audio = "refs/通常ボイス.wav"
    blob = _legacy_zip({"yuzu/manifest.json": _manifest(audio), f"yuzu/{audio}": b"RIFF"}, "utf-8")
    assert _extracted(tmp_path, blob) == sorted(["yuzu/manifest.json", f"yuzu/{audio}"])


def test_cp932_sprite_names_named_only_in_expressions_json(tmp_path):
    """Audio with ASCII names leaves only the v2 portrait index to tell cp932 from GBK."""
    expressions = json.dumps({
        "costumes": {"制服": {"sprites": {"smile": {"file": "笑顔.png"}}}},
        "faces": {"smile": {"label": "笑"}},
        "expression_sets": {"happy": [{"id": "smile"}]},
    }, ensure_ascii=False).encode()
    png = b"\x89PNG\r\n\x1a\n" + b"\0" * 8 + (10).to_bytes(4, "big") * 2
    blob = _legacy_zip({
        "四季ナツメ/manifest.json": _manifest("refs/gentle.wav"),
        "四季ナツメ/refs/gentle.wav": b"RIFF",
        "四季ナツメ/portrait/expressions.json": expressions,
        "四季ナツメ/portrait/制服/笑顔.png": png,
    }, "cp932")
    assert _extracted(tmp_path, blob) == sorted([
        "四季ナツメ/manifest.json",
        "四季ナツメ/refs/gentle.wav",
        "四季ナツメ/portrait/expressions.json",
        "四季ナツメ/portrait/制服/笑顔.png",
    ])
    assert load_portrait_manifest(tmp_path / "out" / "四季ナツメ" / "portrait") is not None


def test_cp932_costume_folder_with_ascii_sprite_names(tmp_path):
    """v2 expressions.json stores the costume folder as a dict key and often uses ASCII sprite files."""
    expressions = json.dumps({
        "costumes": {"制服": {"name": "学校の制服", "sprites": {"01": {"file": "01.png"}}}},
        "faces": {"01": {"label": "笑"}},
        "expression_sets": {"happy": [{"id": "01"}]},
    }, ensure_ascii=False).encode()
    png = b"\x89PNG\r\n\x1a\n" + b"\0" * 8 + (10).to_bytes(4, "big") * 2
    blob = _legacy_zip({
        "四季ナツメ/manifest.json": _manifest("refs/gentle.wav"),
        "四季ナツメ/refs/gentle.wav": b"RIFF",
        "四季ナツメ/portrait/expressions.json": expressions,
        "四季ナツメ/portrait/制服/01.png": png,
    }, "cp932")
    assert _extracted(tmp_path, blob) == sorted([
        "四季ナツメ/manifest.json",
        "四季ナツメ/refs/gentle.wav",
        "四季ナツメ/portrait/expressions.json",
        "四季ナツメ/portrait/制服/01.png",
    ])
    assert load_portrait_manifest(tmp_path / "out" / "四季ナツメ" / "portrait") is not None


def test_gbk_costume_folder_with_ascii_sprite_names_stays_gbk(tmp_path):
    expressions = json.dumps({
        "costumes": {"制服": {"name": "校服", "sprites": {"01": {"file": "01.png"}}}},
        "faces": {"01": {"label": "笑"}},
        "expression_sets": {"happy": [{"id": "01"}]},
    }, ensure_ascii=False).encode()
    png = b"\x89PNG\r\n\x1a\n" + b"\0" * 8 + (10).to_bytes(4, "big") * 2
    blob = _legacy_zip({
        "四季夏目/manifest.json": _manifest("refs/gentle.wav"),
        "四季夏目/refs/gentle.wav": b"RIFF",
        "四季夏目/portrait/expressions.json": expressions,
        "四季夏目/portrait/制服/01.png": png,
    }, "gbk")
    assert _extracted(tmp_path, blob) == sorted([
        "四季夏目/manifest.json",
        "四季夏目/refs/gentle.wav",
        "四季夏目/portrait/expressions.json",
        "四季夏目/portrait/制服/01.png",
    ])
    assert load_portrait_manifest(tmp_path / "out" / "四季夏目" / "portrait") is not None


def test_manifest_probe_bounds_forged_size_and_manifest_count(monkeypatch):
    big = b'{"x":"' + b"a" * (16 * 1024 * 1024) + b'"}'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("yuzu/manifest.json", big)
        raw = "refs/温柔语气.wav".encode("gbk")
        zf.writestr("q" * len(raw), b"RIFF")
    blob = buf.getvalue().replace(b"q" * len(raw), raw)
    real_size = struct.pack("<I", len(big))
    assert blob.count(real_size) == 2
    blob = blob.replace(real_size, struct.pack("<I", 64))

    tracemalloc.start()
    try:
        with zipfile.ZipFile(io.BytesIO(blob), "r") as zf:
            assert zf.getinfo("yuzu/manifest.json").file_size == 64
            cpi._choose_zip_name_encoding(zf)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 4 * cpi._MAX_MANIFEST_PROBE_BYTES

    many = {f"p{i}/manifest.json": _manifest("refs/温柔语气.wav") for i in range(15)}
    many["refs/温柔语气.wav"] = b"RIFF"
    orig_probe = cpi._manifest_strings
    calls = []
    monkeypatch.setattr(cpi, "_manifest_strings", lambda zf, info: calls.append(info.filename) or orig_probe(zf, info))
    with zipfile.ZipFile(io.BytesIO(_legacy_zip(many, "gbk")), "r") as zf:
        cpi._choose_zip_name_encoding(zf)
    assert len(calls) <= 8
