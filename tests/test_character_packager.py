"""The character packager CLI keeps installs inside --target-dir and packs without its own output zip."""

import json
import wave
import zipfile

import pytest

from scripts.tools.character_packager import cmd_install, cmd_pack, cmd_validate


def _wav(path, seconds=4):
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\x01\x00" * 8000 * seconds)


def _package(root, name):
    pkg = root / "src"
    pkg.mkdir()
    _wav(pkg / "gentle.wav")
    (pkg / "manifest.json").write_text(json.dumps({
        "id": "pkg", "name": name,
        "emotions": {"gentle": {"audio": "gentle.wav", "text": "x", "lang": "ja"}},
    }), encoding="utf-8")
    return pkg


@pytest.mark.parametrize("name,folder", [
    ("../../escaped", "escaped"),
    ("a:b", "a_b"),
    ("..", "character_package"),
])
def test_install_puts_the_package_in_one_folder_inside_the_target(tmp_path, name, folder):
    out = tmp_path / "dist" / "pkg.zip"
    assert cmd_pack(_package(tmp_path, name), out) == 0
    target = tmp_path / "a" / "b" / "characters"

    assert cmd_install(out, target) == 0
    assert (target / folder / "manifest.json").is_file()
    assert sorted(p.name for p in target.iterdir()) == [folder]
    assert not (tmp_path / "escaped").exists()


def test_packing_into_the_package_folder_leaves_the_zip_out(tmp_path):
    pkg = _package(tmp_path, "Ann")
    out = pkg / "ann.zip"
    for _ in range(2):  # a second pack over the first must not nest it either
        assert cmd_pack(pkg, out) == 0
        assert sorted(zipfile.ZipFile(out).namelist()) == ["gentle.wav", "manifest.json"]


def test_validate_rejects_a_package_the_app_would_reject(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    pkg = _package(tmp_path, "pkg")
    (pkg / "happy.wav").write_bytes((pkg / "gentle.wav").read_bytes())
    manifest = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
    manifest["emotions"]["happy"] = {"audio": "happy.wav", "text": "y", "lang": "ja"}
    (pkg / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    assert cmd_validate(pkg) == 1
    assert "内容重复" in capsys.readouterr().err
    assert cmd_pack(pkg, tmp_path / "dist" / "pkg.zip") == 1


@pytest.mark.parametrize("audio_rel,place_in_audio_dir", [
    ("gentle.wav", True),
    ("characters/pkg/gentle.wav", False),
])
def test_validate_rejects_audio_outside_the_package_folder(
    tmp_path, monkeypatch, capsys, audio_rel, place_in_audio_dir
):
    from galgame2voice.config import get_settings

    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    pkg = tmp_path / "characters" / "pkg"
    pkg.mkdir(parents=True)
    if place_in_audio_dir:
        audio_dir = get_settings().audio_dir
        audio_dir.mkdir(parents=True, exist_ok=True)
        _wav(audio_dir / "gentle.wav")
    else:
        _wav(pkg / "gentle.wav")
    (pkg / "manifest.json").write_text(json.dumps({
        "id": "pkg", "name": "Pkg",
        "emotions": {"gentle": {"audio": audio_rel, "text": "x", "lang": "ja"}},
    }), encoding="utf-8")

    assert cmd_validate(pkg) == 1
    assert "参考音频不存在" in capsys.readouterr().err
    assert cmd_pack(pkg, tmp_path / "dist" / "pkg.zip") == 1
