from __future__ import annotations

import hashlib
import json
import struct
import sys
import types
import wave
from pathlib import Path

import pytest

from scripts.tools import audit_character_emotions as ace
from scripts.tools import build_demo_assets as bda


def _write_wav(path: Path, *, frames: int = 16000, rate: int = 8000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x01\x00" * frames)


def _write_minimal_ogg(path: Path, *, sample_rate: int = 44100, granule: int = 220500) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = b"OggS" + b"\x00" * 24 + b"\x01vorbis" + b"\x00\x00\x00\x00" + b"\x02" + struct.pack("<I", sample_rate)
    footer = b"\x00" * 32 + b"OggS" + b"\x00\x00" + struct.pack("<q", granule) + b"\x00" * 16
    path.write_bytes(header + b"\x00" * 1024 + footer)


# ---------------------------------------------------------------------------
# build_demo_assets.py tests
# ---------------------------------------------------------------------------


def test_find_raw_file_priority_and_missing(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="Missing raw source image"):
        bda._find_raw_file(tmp_path, "gentle")

    jpg = tmp_path / "gentle.jpg"
    png = tmp_path / "gentle.png"
    jpg.write_bytes(b"jpg")
    assert bda._find_raw_file(tmp_path, "gentle") == jpg

    png.write_bytes(b"png")
    assert bda._find_raw_file(tmp_path, "gentle") == png


def test_chroma_key_despill_clears_green_and_preserves_foreground() -> None:
    np = pytest.importorskip("numpy")
    Image = pytest.importorskip("PIL.Image")

    arr = np.zeros((10, 10, 3), dtype=np.uint8)
    # Pure chroma green background
    arr[:, :, 1] = 255
    # Reddish foreground block in center
    arr[3:7, 3:7] = [220, 40, 40]
    # Enclosed green pixel inside foreground
    arr[5, 5] = [0, 255, 0]

    out = bda.chroma_key_despill(Image.fromarray(arr, mode="RGB"))
    out_arr = np.asarray(out)

    assert out.mode == "RGBA"
    # Corner background is transparent
    assert out_arr[0, 0, 3] == 0
    # Foreground pixel is opaque
    assert out_arr[4, 4, 3] == 255
    # Enclosed green pixel is cleared
    assert out_arr[5, 5, 3] == 0


def test_crop_to_aspect_and_resize_branches() -> None:
    Image = pytest.importorskip("PIL.Image")

    # Wider than target 16:9 -> horizontal crop
    wide = Image.new("RGB", (400, 100), color=(10, 20, 30))
    res_wide = bda.crop_to_aspect_and_resize(wide, (160, 90))
    assert res_wide.size == (160, 90)

    # Taller than target 16:9 -> vertical crop
    tall = Image.new("RGB", (100, 400), color=(10, 20, 30))
    res_tall = bda.crop_to_aspect_and_resize(tall, (160, 90))
    assert res_tall.size == (160, 90)

    # Exact target size -> unchanged
    exact = Image.new("RGB", (160, 90), color=(10, 20, 30))
    res_exact = bda.crop_to_aspect_and_resize(exact, (160, 90))
    assert res_exact.size == (160, 90)


def test_resolve_ffmpeg_env_dir_file_and_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exe_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"

    # 1. FFMPEG_PATH pointing directly to a file
    ff_file = tmp_path / exe_name
    ff_file.write_bytes(b"stub")
    monkeypatch.setenv("FFMPEG_PATH", str(ff_file))
    assert Path(bda._resolve_ffmpeg()) == ff_file.resolve()

    # 2. FFMPEG_PATH pointing to a directory containing bin/ffmpeg
    bin_dir = tmp_path / "pkg" / "bin"
    bin_dir.mkdir(parents=True)
    bin_ff = bin_dir / exe_name
    bin_ff.write_bytes(b"stub")
    monkeypatch.setenv("FFMPEG_PATH", str(tmp_path / "pkg"))
    assert Path(bda._resolve_ffmpeg()) == bin_ff.resolve()

    # 3. Missing everywhere raises RuntimeError
    monkeypatch.delenv("FFMPEG_PATH", raising=False)
    monkeypatch.setattr(bda.shutil, "which", lambda _name: None)
    fake_mod = types.ModuleType("imageio_ffmpeg")
    fake_mod.get_ffmpeg_exe = lambda: ""
    monkeypatch.setitem(sys.modules, "imageio_ffmpeg", fake_mod)
    with pytest.raises(RuntimeError, match="FFmpeg executable not found"):
        bda._resolve_ffmpeg()


def test_verify_demo_bundle_success_and_failures(tmp_path: Path) -> None:
    out_dir = tmp_path / "demo"
    out_dir.mkdir()

    with pytest.raises(FileNotFoundError, match="Missing .*script.json"):
        bda.verify_demo_bundle(out_dir)

    script = {"lines": [{"index": 1}]}
    (out_dir / "script.json").write_text(json.dumps(script), encoding="utf-8")

    with pytest.raises(FileNotFoundError, match="Missing sprite"):
        bda.verify_demo_bundle(out_dir)

    sprites = out_dir / "sprites"
    sprites.mkdir()
    for name in bda.SPRITE_NAMES:
        (sprites / f"{name}.webp").write_bytes(b"w" * 10)

    with pytest.raises(FileNotFoundError, match="Missing background"):
        bda.verify_demo_bundle(out_dir)

    (out_dir / "bg.webp").write_bytes(b"b" * 10)
    with pytest.raises(FileNotFoundError, match="Missing attribution"):
        bda.verify_demo_bundle(out_dir)

    (out_dir / "ATTRIBUTION.txt").write_text("ok", encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="Missing audio clip"):
        bda.verify_demo_bundle(out_dir)

    audio = out_dir / "audio"
    audio.mkdir()
    (audio / "01.mp3").write_bytes(b"a" * 10)

    total = bda.verify_demo_bundle(out_dir, max_bytes=1024)
    assert total > 0

    with pytest.raises(ValueError, match="exceeds budget"):
        bda.verify_demo_bundle(out_dir, max_bytes=1)


def test_synthesize_demo_audio_empty_text_and_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    np = pytest.importorskip("numpy")

    script_path = tmp_path / "script.json"
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    fake_ojt = types.ModuleType("pyopenjtalk")
    fake_ojt.tts = lambda text, half_tone=1.0, speed=1.1: (np.zeros(800, dtype=np.float32), 16000)
    monkeypatch.setitem(sys.modules, "pyopenjtalk", fake_ojt)
    monkeypatch.setattr(bda, "_resolve_ffmpeg", lambda: "ffmpeg")

    # Empty text raises ValueError
    script_path.write_text(json.dumps({"lines": [{"index": 1, "tts": "   "}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="empty Japanese TTS text"):
        bda.synthesize_demo_audio(script_path, out_dir)

    # Valid line succeeds with mocked subprocess
    def fake_run(cmd, check=True, stdout=None, stderr=None):
        mp3_path = Path(cmd[-1])
        mp3_path.write_bytes(b"MP3DATA")

    monkeypatch.setattr(bda.subprocess, "run", fake_run)
    script_path.write_text(json.dumps({"lines": [{"index": 1, "ja": "こんにちは"}]}), encoding="utf-8")
    stats = bda.synthesize_demo_audio(script_path, out_dir)
    assert len(stats) == 1
    assert stats[0][0] == 1
    assert stats[0][1] == pytest.approx(800 / 16000.0)
    assert stats[0][2] == 7


def test_build_demo_assets_main_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert bda.main(["--out-dir", str(tmp_path)]) == 2

    called: list[Path] = []
    monkeypatch.setattr(bda, "verify_demo_bundle", lambda out_dir: called.append(out_dir) or 100)
    rc = bda.main(["--skip-images", "--skip-audio", "--out-dir", str(tmp_path)])
    assert rc == 0
    assert called == [tmp_path]


# ---------------------------------------------------------------------------
# audit_character_emotions.py tests
# ---------------------------------------------------------------------------


def test_get_audio_duration_wav_ogg_and_invalid(tmp_path: Path) -> None:
    assert ace.get_audio_duration(tmp_path / "missing.wav") == 0.0

    txt = tmp_path / "note.txt"
    txt.write_text("hi", encoding="utf-8")
    assert ace.get_audio_duration(txt) == 0.0

    wav = tmp_path / "ok.wav"
    _write_wav(wav, frames=32000, rate=8000)
    assert ace.get_audio_duration(wav) == pytest.approx(4.0)

    bad_wav = tmp_path / "bad.wav"
    bad_wav.write_bytes(b"not a wav")
    assert ace.get_audio_duration(bad_wav) == 0.0

    ogg = tmp_path / "ok.ogg"
    _write_minimal_ogg(ogg, sample_rate=44100, granule=220500)
    assert ace.get_audio_duration(ogg) == pytest.approx(5.0)

    bad_ogg = tmp_path / "bad.ogg"
    bad_ogg.write_bytes(b"OggS" + b"\x00" * 50)
    assert ace.get_audio_duration(bad_ogg) == 0.0


def test_md5_file(tmp_path: Path) -> None:
    p = tmp_path / "data.bin"
    payload = b"galgame2voice-test"
    p.write_bytes(payload)
    assert ace.md5_file(p) == hashlib.md5(payload).hexdigest()


def test_audit_characters_happy_path_and_strict_duration(tmp_path: Path) -> None:
    cdir = tmp_path / "heroine"
    emotions = {}
    for idx, emo in enumerate(ace.REQUIRED_EMOTIONS):
        rel = f"audio/{emo}.wav"
        # 4.0s + distinct frame counts so MD5s are unique
        _write_wav(cdir / rel, frames=32000 + idx * 100, rate=8000)
        emotions[emo] = {"audio": rel, "text": f"line {emo}"}

    (cdir / "manifest.json").write_text(
        json.dumps({"name": "Heroine", "emotions": emotions}),
        encoding="utf-8",
    )

    total, passed, errors = ace.audit_characters(tmp_path, strict_duration=True)
    assert total == len(ace.REQUIRED_EMOTIONS)
    assert passed == len(ace.REQUIRED_EMOTIONS)
    assert errors == []


def test_audit_characters_failure_paths(tmp_path: Path) -> None:
    # 1. Corrupt manifest.json
    bad_char = tmp_path / "01_bad_json"
    bad_char.mkdir()
    (bad_char / "manifest.json").write_text("{broken", encoding="utf-8")

    # 2. Various emotion slot errors
    err_char = tmp_path / "02_errors"
    err_char.mkdir()
    small_wav = err_char / "small.wav"
    small_wav.write_bytes(b"tiny")

    short_wav = err_char / "short.wav"
    _write_wav(short_wav, frames=8000, rate=8000)  # 1.0s < 3.0s

    ok_wav = err_char / "ok.wav"
    _write_wav(ok_wav, frames=32000, rate=8000)  # 4.0s

    manifest = {
        "name": "Err",
        "emotions": {
            "gentle": {"audio": "", "text": "a"},  # missing audio field
            "happy": {"audio": "ok.wav", "text": ""},  # missing text field
            "angry": {"audio": "missing.wav", "text": "a"},  # file not found
            "sad": {"audio": "small.wav", "text": "a"},  # too small
            "shy": {"audio": "short.wav", "text": "a"},  # duration < 3.0s
            "tsundere": {"audio": "ok.wav", "text": "a"},  # valid
            # "cool" missing entirely, and let's test duplicate MD5 by adding another valid-looking one?
        },
    }
    (err_char / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    total, passed, errors = ace.audit_characters(tmp_path, strict_duration=True)
    assert total == len(ace.REQUIRED_EMOTIONS)
    assert passed == 1
    assert len(errors) == 7  # 1 bad json + 6 failed emotions

    # With strict_duration=False, short.wav passes
    _, passed_relaxed, _ = ace.audit_characters(tmp_path, strict_duration=False)
    assert passed_relaxed == 2


def test_audit_characters_duplicate_md5_and_main_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cdir = tmp_path / "dup"
    _write_wav(cdir / "shared.wav", frames=32000, rate=8000)
    emotions = {emo: {"audio": "shared.wav", "text": f"t-{emo}"} for emo in ace.REQUIRED_EMOTIONS}
    (cdir / "manifest.json").write_text(json.dumps({"name": "Dup", "emotions": emotions}), encoding="utf-8")

    total, passed, errors = ace.audit_characters(tmp_path, strict_duration=True)
    assert total == 7
    assert passed == 1
    assert any("shares identical audio" in e for e in errors)

    monkeypatch.setattr(sys, "argv", ["audit_character_emotions.py", "--chars-dir", str(tmp_path)])
    assert ace.main() == 1
