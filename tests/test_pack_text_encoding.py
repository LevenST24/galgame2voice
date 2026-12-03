"""Notepad on Chinese Windows saves a character pack's text files as ANSI (GBK).

A valid GBK manifest.json used to be rejected as "不是有效的 JSON", and a GBK
system_prompt.txt showed a raw 'utf-8' codec error.
"""

import io
import json
import wave
import zipfile

import pytest

from galgame2voice.schemas.character_manifest import read_manifest_text
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.character_package_import import extract_archive_safely
from galgame2voice.services.character_voice_catalog import _stage_manifest_system_prompt
from scripts.tools.character_packager import cmd_install, cmd_validate

MANIFEST = {"id": "alice", "name": "爱丽丝",
            "emotions": {"gentle": {"audio": "gentle.wav", "text": "こんにちは", "lang": "ja"}}}


def _wav(path, seconds=4):
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\x01\x00" * 8000 * seconds)


def _package(tmp_path, manifest_bytes):
    pkg = tmp_path / "爱丽丝"
    pkg.mkdir()
    _wav(pkg / "gentle.wav")
    (pkg / "manifest.json").write_bytes(manifest_bytes)
    return pkg


def _load(tmp_path, pkg):
    return CharacterManager(characters_dir=tmp_path)._load_and_validate_package(pkg, pkg / "manifest.json")


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "gbk", "utf-16"])
def test_manifest_saved_in_a_windows_encoding_loads(tmp_path, encoding):
    pkg = _package(tmp_path, json.dumps(MANIFEST, ensure_ascii=False).encode(encoding))

    loaded = _load(tmp_path, pkg)

    assert loaded.is_valid, loaded.validation_errors
    assert loaded.manifest.name == "爱丽丝"
    assert loaded.manifest.emotions["gentle"].text == "こんにちは"


def test_gbk_system_prompt_txt_loads(tmp_path):
    pkg = _package(tmp_path, json.dumps(MANIFEST, ensure_ascii=False).encode("utf-8"))
    (pkg / "system_prompt.txt").write_bytes("你是爱丽丝。".encode("gbk"))

    loaded = _load(tmp_path, pkg)

    assert loaded.is_valid, loaded.validation_errors
    assert loaded.system_prompt == "你是爱丽丝。"


def test_undecodable_manifest_says_how_to_fix_it(tmp_path):
    pkg = _package(tmp_path, b'{"name": "\x81\xff"}')

    loaded = _load(tmp_path, pkg)

    assert not loaded.is_valid
    assert any("UTF-8" in err and "编码" in err for err in loaded.validation_errors), loaded.validation_errors


def test_packager_validates_a_gbk_manifest(tmp_path):
    pkg = _package(tmp_path, json.dumps(MANIFEST, ensure_ascii=False).encode("gbk"))

    assert cmd_validate(pkg) == 0


def test_persona_write_back_reads_a_gbk_manifest(tmp_path):
    pkg = _package(tmp_path, json.dumps(MANIFEST, ensure_ascii=False).encode("gbk"))
    manifest_path = pkg / "manifest.json"

    tmp = _stage_manifest_system_prompt(manifest_path, manifest_path.read_bytes(), "新的人设")

    data = json.loads(read_manifest_text(tmp))
    assert data["name"] == "爱丽丝"
    assert data["system_prompt"] == "新的人设"


def test_gbk_background_and_portrait_manifests_are_not_skipped(tmp_path):
    from galgame2voice.services.background_manifest import load_background_packs
    from galgame2voice.services.portrait_manifest import load_portrait_manifest

    pack = tmp_path / "backgrounds" / "cafe"
    pack.mkdir(parents=True)
    (pack / "day.webp").write_bytes(b"RIFF....WEBP")
    (pack / "manifest.json").write_bytes(json.dumps({
        "version": 1, "work": "cafe", "name": "喫茶ステラ",
        "backgrounds": [{"id": "stella", "name": "咖啡店", "variants": {"day": "day.webp"}}],
    }, ensure_ascii=False).encode("gbk"))
    portrait = tmp_path / "portrait"
    (portrait / "uniform").mkdir(parents=True)
    (portrait / "uniform" / "gentle.png").write_bytes(b"\x89PNG")
    (portrait / "manifest.json").write_bytes(json.dumps({
        "costumes": [{"id": "uniform", "name": "制服"}],
        "sprites": {"uniform": {"gentle": {"file": "gentle.png"}}},
    }, ensure_ascii=False).encode("gbk"))

    assert [p.name for p in load_background_packs(tmp_path / "backgrounds")] == ["喫茶ステラ"]
    assert load_portrait_manifest(portrait)["costumes"][0]["name"] == "制服"


@pytest.mark.parametrize("encoding", ["gbk", "utf-16"])
def test_cp932_zip_extracts_audio_when_manifest_is_gbk_or_utf16(tmp_path, encoding):
    audio = "refs/通常ボイス.wav"
    manifest = json.dumps(
        {"id": "yuzu", "name": "柚子", "emotions": {"gentle": {"audio": audio, "text": "こんにちは", "lang": "ja"}}},
        ensure_ascii=False,
    ).encode(encoding)
    entries = {"yuzu/manifest.json": manifest, f"yuzu/{audio}": b"RIFF"}
    buf = io.BytesIO()
    swaps = []
    with zipfile.ZipFile(buf, "w") as zf:
        for i, (name, data) in enumerate(entries.items()):
            raw = name.encode("cp932")
            placeholder = (f"{i:02d}" + "q" * len(raw))[: len(raw)]
            swaps.append((placeholder.encode(), raw))
            zf.writestr(placeholder, data)
    blob = buf.getvalue()
    for placeholder, raw in swaps:
        blob = blob.replace(placeholder, raw)

    archive = tmp_path / "yuzu.zip"
    archive.write_bytes(blob)
    out = tmp_path / "out"
    extract_archive_safely(archive, "zip", out)

    names = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())
    assert names == sorted(["yuzu/manifest.json", f"yuzu/{audio}"])


def test_packager_install_reports_undecodable_manifest_instead_of_crashing(tmp_path, capsys):
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("manifest.json", b'{"name": "\x81\xff"}')

    assert cmd_install(archive, tmp_path / "characters") == 1
    err = capsys.readouterr().err
    assert "UTF-8" in err and "编码" in err
