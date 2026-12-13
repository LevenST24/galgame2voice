"""Integrity, budget, attribution, and sync checks for built-in offline demo assets."""

from __future__ import annotations

import builtins
import json
from pathlib import Path
import re
import struct
import subprocess
import sys
from types import SimpleNamespace

import pytest

from galgame2voice.services.emotion_classifier import VALID_EMOTIONS
from scripts.tools import build_demo_assets

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_DEMO = ROOT / "frontend" / "public" / "demo"
STATIC_DEMO = ROOT / "galgame2voice" / "static" / "demo"
LICENSE_FILE = ROOT / "docs" / "licenses" / "DEMO_ASSETS_LICENSE.txt"


def _webp_dimensions(path: Path) -> tuple[int, int]:
    """Read pixel width/height from a RIFF WebP header without external imaging deps."""
    data = path.read_bytes()
    assert data[:4] == b"RIFF" and data[8:12] == b"WEBP", f"{path} is not a valid WebP file"
    chunk = data[12:16]
    if chunk == b"VP8X":
        width = 1 + int.from_bytes(data[24:27], "little")
        height = 1 + int.from_bytes(data[27:30], "little")
        return width, height
    if chunk == b"VP8 ":
        assert data[23:26] == b"\x9d\x01\x2a", f"Invalid VP8 frame start code in {path}"
        w_raw, h_raw = struct.unpack_from("<HH", data, 26)
        return w_raw & 0x3FFF, h_raw & 0x3FFF
    if chunk == b"VP8L":
        assert data[20] == 0x2F, f"Invalid VP8L signature in {path}"
        bits = int.from_bytes(data[21:25], "little")
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    raise AssertionError(f"Unsupported WebP chunk {chunk!r} in {path}")


def test_demo_script_sprites_background_audio_and_budget():
    total = build_demo_assets.verify_demo_bundle(PUBLIC_DEMO)
    assert total <= build_demo_assets.MAX_BUNDLE_BYTES

    script = json.loads((PUBLIC_DEMO / "script.json").read_text(encoding="utf-8"))
    assert script["version"] == 1
    assert script["character"]["name"] == "澄川 栞"
    assert script["background"]["name"] == "海边黄昏"

    # Background dimensions and budget
    bg_path = PUBLIC_DEMO / "bg.webp"
    assert _webp_dimensions(bg_path) == build_demo_assets.BG_SIZE
    assert bg_path.stat().st_size <= build_demo_assets.MAX_BG_BYTES

    # 5 emotion sprites
    sprites_map = script["portrait"]["sprites"]["cardigan"]
    assert set(sprites_map) == set(build_demo_assets.SPRITE_NAMES)
    assert set(sprites_map) <= VALID_EMOTIONS
    for name in build_demo_assets.SPRITE_NAMES:
        sprite_path = PUBLIC_DEMO / "sprites" / f"{name}.webp"
        assert _webp_dimensions(sprite_path) == build_demo_assets.SPRITE_SIZE

    # 8 lines with faithful fields, non-PC button labels, and matching MP3 files
    lines = script["lines"]
    assert len(lines) == 8
    for expected_idx, line in enumerate(lines):
        assert line["index"] == expected_idx
        assert line["emotion"] in VALID_EMOTIONS
        assert line["zh"].strip() and line["ja"].strip() and line["tts"].strip()
        assert not re.search(r"\b(?:Ctrl|F9|F5|F6|F7|Esc)\b|鼠标|键盘", line["zh"])
        chunks = line["audio"]["chunks"]
        assert line["audio"]["status"] == "ready"
        assert len(chunks) == 1
        assert chunks[0]["audio_url"] == f"/static/demo/audio/{expected_idx:02d}.mp3"
        assert chunks[0]["sentence"] == line["ja"]
        mp3_path = PUBLIC_DEMO / "audio" / f"{expected_idx:02d}.mp3"
        assert mp3_path.stat().st_size > 10_000


def test_deployed_static_demo_matches_public_demo():
    pub_files = {p.relative_to(PUBLIC_DEMO): p.read_bytes() for p in PUBLIC_DEMO.rglob("*") if p.is_file()}
    sta_files = {p.relative_to(STATIC_DEMO): p.read_bytes() for p in STATIC_DEMO.rglob("*") if p.is_file()}
    assert pub_files == sta_files


def test_demo_license_and_attribution_notices():
    for path in (LICENSE_FILE, PUBLIC_DEMO / "ATTRIBUTION.txt"):
        text = path.read_text(encoding="utf-8")
        assert 'HTS Voice "Mei"' in text
        assert "Nagoya Institute of Technology" in text
        assert "MMDAgent Project Team" in text
        assert "creativecommons.org/licenses/by/3.0" in text
        assert "AI image generation" in text


def test_build_demo_assets_script_hygiene():
    script_path = ROOT / "scripts" / "tools" / "build_demo_assets.py"
    text = script_path.read_text(encoding="utf-8")
    assert re.findall(r"(?<![A-Za-z0-9_])[A-Za-z]:[/\\]", text) == []
    assert "--with imageio-ffmpeg" in text
    assert "npm run deploy" in text
    result = subprocess.run([sys.executable, str(script_path)], capture_output=True, text=True)
    assert result.returncode == 2


def test_resolve_ffmpeg_prefers_env_then_path_then_imageio_and_errors_cleanly(tmp_path, monkeypatch):
    exe_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    env_bin = tmp_path / exe_name
    env_bin.write_bytes(b"fake-ffmpeg")

    # 1. Explicit FFMPEG_PATH file
    monkeypatch.setenv("FFMPEG_PATH", str(env_bin))
    monkeypatch.setattr("shutil.which", lambda _cmd: "/usr/bin/ffmpeg")
    assert build_demo_assets._resolve_ffmpeg() == str(env_bin.resolve())

    # 1b. Explicit FFMPEG_PATH directory containing ffmpeg
    monkeypatch.setenv("FFMPEG_PATH", str(tmp_path))
    assert build_demo_assets._resolve_ffmpeg() == str(env_bin.resolve())

    # 2. System PATH fallback when FFMPEG_PATH is unset
    monkeypatch.delenv("FFMPEG_PATH", raising=False)
    monkeypatch.setattr("shutil.which", lambda cmd: "/usr/bin/ffmpeg" if cmd == "ffmpeg" else None)
    assert build_demo_assets._resolve_ffmpeg() == "/usr/bin/ffmpeg"

    # 3. imageio_ffmpeg fallback when FFMPEG_PATH and PATH are unavailable
    monkeypatch.setattr("shutil.which", lambda _cmd: None)
    monkeypatch.setitem(sys.modules, "imageio_ffmpeg", SimpleNamespace(get_ffmpeg_exe=lambda: "/bundled/ffmpeg"))
    assert build_demo_assets._resolve_ffmpeg() == "/bundled/ffmpeg"

    # 4. Clear RuntimeError when neither env, PATH, nor imageio_ffmpeg is available
    monkeypatch.delitem(sys.modules, "imageio_ffmpeg", raising=False)
    real_import = builtins.__import__

    def missing_imageio(name, *args, **kwargs):
        if name == "imageio_ffmpeg":
            raise ModuleNotFoundError("No module named 'imageio_ffmpeg'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing_imageio)
    with pytest.raises(RuntimeError, match=r"--with imageio-ffmpeg.*FFMPEG_PATH"):
        build_demo_assets._resolve_ffmpeg()
