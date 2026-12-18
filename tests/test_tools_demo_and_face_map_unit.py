from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from scripts.tools import build_demo_assets, build_face_expression_map


def test_resolve_ffmpeg_from_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exe = tmp_path / "ffmpeg_custom"
    exe.write_text("", encoding="utf-8")
    monkeypatch.setenv("FFMPEG_PATH", str(exe))

    assert build_demo_assets._resolve_ffmpeg() == str(exe.resolve())


def test_resolve_ffmpeg_from_env_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exe_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / exe_name
    exe.write_text("", encoding="utf-8")
    monkeypatch.setenv("FFMPEG_PATH", str(tmp_path))

    assert build_demo_assets._resolve_ffmpeg() == str(exe.resolve())


def test_resolve_ffmpeg_raises_when_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FFMPEG_PATH", raising=False)
    monkeypatch.setattr(build_demo_assets.shutil, "which", lambda _name: None)
    monkeypatch.setitem(sys.modules, "imageio_ffmpeg", None)

    with pytest.raises(RuntimeError, match="FFmpeg executable not found"):
        build_demo_assets._resolve_ffmpeg()


def test_synthesize_demo_audio_passes_timeout_120(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script_path = tmp_path / "script.json"
    script_path.write_text(
        json.dumps({"lines": [{"index": 1, "ja": "こんにちは", "halfTone": 1.0, "speed": 1.0}]}),
        encoding="utf-8",
    )
    out_dir = tmp_path / "out"

    fake_pyopenjtalk = SimpleNamespace(tts=lambda text, half_tone, speed: ([0.0, 100.0, -100.0], 24000))

    class _FakeArray(list):
        def astype(self, _dtype):
            return self

        def tobytes(self) -> bytes:
            return b"\x00\x00" * len(self)

    fake_numpy = SimpleNamespace(
        int16="int16",
        clip=lambda data, _lo, _hi: _FakeArray(data),
    )

    monkeypatch.setitem(sys.modules, "pyopenjtalk", fake_pyopenjtalk)
    monkeypatch.setitem(sys.modules, "numpy", fake_numpy)
    monkeypatch.setattr(build_demo_assets, "_resolve_ffmpeg", lambda: "ffmpeg")

    calls: list[dict] = []

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "kwargs": kwargs})
        Path(cmd[-1]).write_bytes(b"fake-mp3")
        return SimpleNamespace(returncode=0)

    with patch.object(build_demo_assets.subprocess, "run", side_effect=fake_run):
        stats = build_demo_assets.synthesize_demo_audio(script_path, out_dir)

    assert len(calls) == 1
    assert calls[0]["kwargs"].get("timeout") == 120
    assert calls[0]["kwargs"].get("check") is True
    assert len(stats) == 1
    assert stats[0][0] == 1
    assert stats[0][2] == len(b"fake-mp3")


def test_synthesize_demo_audio_empty_text_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script_path = tmp_path / "script.json"
    script_path.write_text(
        json.dumps({"lines": [{"index": 1, "ja": "   "}]}),
        encoding="utf-8",
    )
    monkeypatch.setitem(sys.modules, "pyopenjtalk", MagicMock())
    monkeypatch.setitem(sys.modules, "numpy", MagicMock())
    monkeypatch.setattr(build_demo_assets, "_resolve_ffmpeg", lambda: "ffmpeg")

    with pytest.raises(ValueError, match="empty Japanese TTS text"):
        build_demo_assets.synthesize_demo_audio(script_path, tmp_path / "out")


def _write_valid_bundle(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "script.json").write_text(json.dumps({"lines": [{"index": 1}]}), encoding="utf-8")
    sprites_dir = out_dir / "sprites"
    sprites_dir.mkdir(parents=True, exist_ok=True)
    for name in build_demo_assets.SPRITE_NAMES:
        (sprites_dir / f"{name}.webp").write_bytes(b"s")
    (out_dir / "bg.webp").write_bytes(b"bg")
    (out_dir / "ATTRIBUTION.txt").write_text("attr", encoding="utf-8")
    audio_dir = out_dir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    (audio_dir / "01.mp3").write_bytes(b"mp3")


def test_verify_demo_bundle_ok_and_budget(tmp_path: Path) -> None:
    _write_valid_bundle(tmp_path)
    total = build_demo_assets.verify_demo_bundle(tmp_path, max_bytes=1024 * 1024)
    assert total > 0

    with pytest.raises(ValueError, match="exceeds budget"):
        build_demo_assets.verify_demo_bundle(tmp_path, max_bytes=1)


def test_verify_demo_bundle_missing_files(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="script.json"):
        build_demo_assets.verify_demo_bundle(tmp_path)

    _write_valid_bundle(tmp_path)
    (tmp_path / "audio" / "01.mp3").unlink()
    with pytest.raises(FileNotFoundError, match="Missing audio clip"):
        build_demo_assets.verify_demo_bundle(tmp_path)


def test_crop_to_aspect_and_resize() -> None:
    Image = pytest.importorskip("PIL.Image")

    wide = Image.new("RGB", (400, 100), color=(255, 0, 0))
    cropped_wide = build_demo_assets.crop_to_aspect_and_resize(wide, (100, 100))
    assert cropped_wide.size == (100, 100)

    tall = Image.new("RGB", (100, 400), color=(0, 255, 0))
    cropped_tall = build_demo_assets.crop_to_aspect_and_resize(tall, (100, 100))
    assert cropped_tall.size == (100, 100)


def test_contact_sheet_empty_rgb_and_rgba(tmp_path: Path) -> None:
    Image = pytest.importorskip("PIL.Image")

    empty_out = tmp_path / "empty.png"
    build_face_expression_map.contact_sheet({}, tmp_path, empty_out, cols=0)
    assert empty_out.is_file()
    with Image.open(empty_out) as im:
        assert im.size[0] > 0 and im.size[1] > 0

    gallery = tmp_path / "gallery"
    gallery.mkdir()
    Image.new("RGB", (400, 800), color=(10, 20, 30)).save(gallery / "01.png")
    Image.new("RGBA", (400, 800), color=(10, 20, 30, 128)).save(gallery / "02.png")

    faces = {
        "01": {"primary": "happy", "weights": {"happy": 3}},
        "02": {"primary": "gentle", "weights": {"gentle": 2}},
    }
    sheet_out = tmp_path / "sheet.png"
    build_face_expression_map.contact_sheet(faces, gallery, sheet_out, cols=2)
    assert sheet_out.is_file()
