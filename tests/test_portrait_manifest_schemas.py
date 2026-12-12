"""Unit tests for declarative portrait manifest schemas and edge-case validation/normalization."""

from __future__ import annotations

import json
import logging
import os
import struct
from pathlib import Path
from typing import Any

import pytest

from galgame2voice.schemas.portrait_manifest import PortraitManifestV3
from galgame2voice.services import portrait_manifest as pm
from galgame2voice.services.portrait_manifest import (
    _normalize,
    _normalize_v3,
    _validate_v3,
    clear_portrait_manifest_cache,
    load_portrait_manifest,
)

TINY_WEBP = b"RIFF\x18\x00\x00\x00WEBPVP8L\x0c\x00\x00\x00/\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"


def _make_png(width: int, height: int) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"


def _make_webp_vp8(width: int, height: int) -> bytes:
    # 12 bytes RIFF/WEBP + 8 bytes VP8 chunk header + 6 bytes frame tag/sync + 4 bytes dims = 30 bytes
    header = b"RIFF\x16\x00\x00\x00WEBPVP8 \x0a\x00\x00\x00" + b"\x00\x00\x00\x9d\x01\x2a"
    return header + struct.pack("<HH", width, height)


def _make_webp_vp8l(width: int, height: int) -> bytes:
    # Bits 0..13 = width - 1, bits 14..27 = height - 1 starting at offset 21.
    bits = ((width - 1) & 0x3FFF) | (((height - 1) & 0x3FFF) << 14)
    return b"RIFF\x14\x00\x00\x00WEBPVP8L\x08\x00\x00\x00\x2f" + struct.pack("<I", bits)


def _make_webp_vp8x(width: int, height: int) -> bytes:
    # 12 bytes RIFF/WEBP + 8 bytes VP8X chunk header + 4 bytes flags + 3 bytes w-1 + 3 bytes h-1 = 30 bytes
    w_bytes = (width - 1).to_bytes(3, "little")
    h_bytes = (height - 1).to_bytes(3, "little")
    return b"RIFF\x16\x00\x00\x00WEBPVP8X\x0a\x00\x00\x00\x00\x00\x00\x00" + w_bytes + h_bytes


def _make_jpeg(width: int, height: int, *, sof_marker: int = 0xC0, prefix_app0: bool = True) -> bytes:
    out = bytearray(b"\xff\xd8")
    if prefix_app0:
        app0 = b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
        out += b"\xff\xe0" + struct.pack(">H", len(app0) + 2) + app0
    sof_body = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    out += bytes([0xFF, sof_marker]) + struct.pack(">H", len(sof_body) + 2) + sof_body
    out += b"\xff\xd9"
    return bytes(out)


def _make_v3_pack(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    root = tmp_path / "portrait"
    layer_dir = root / "layers" / "A"
    layer_dir.mkdir(parents=True, exist_ok=True)
    for fid in ("body", "face_open", "face_closed", "face_half", "face_talk", "blush"):
        (layer_dir / f"{fid}.webp").write_bytes(TINY_WEBP)

    def _layer(fid: str, z: int) -> dict[str, Any]:
        return {
            "canvas": "A",
            "file": f"layers/A/{fid}.webp",
            "rect": {"x": 0, "y": 0, "width": 200, "height": 300},
            "z": z,
            "opacity": 1,
        }

    data: dict[str, Any] = {
        "version": 3,
        "defaultOutfit": "uniform",
        "defaultPose": "a",
        "canvases": {"A": {"width": 1000, "height": 1500}},
        "outfits": {"uniform": {"name": "校服", "icon": "🎒"}},
        "poses": {"a": {"name": "站姿", "canvas": "A"}},
        "faces": {
            "01": {"label": "平常", "emotion": "gentle", "weights": {"gentle": 3}},
            "02": {"label": "闭眼", "emotion": "gentle", "weights": {"gentle": 1}},
            "03": {"label": "说话", "emotion": "happy", "weights": {"happy": 3}},
        },
        "looks": {
            "a/uniform": {
                "pose": "a",
                "outfit": "uniform",
                "crop": {"left": 0, "top": 0, "width": 800, "height": 1200},
                "faceRect": {"x": 100, "y": 50, "width": 200, "height": 200},
                "headAnchor": {"x": 200, "y": 60},
                "stage": {"scale": 1.05, "offset": {"x": 0, "y": -10}},
                "body": ["A/body"],
                "blush": ["A/blush"],
                "fx": {"sparkle": ["A/blush"]},
                "defaultFace": "01",
                "faces": {
                    "01": {
                        "layers": ["A/face_open"],
                        "eyesClosed": False,
                        "blush": ["A/blush"],
                        "blink": {"half": "half_eye", "closed": "02"},
                        "mouth": {"closed": "01", "half": "half_mouth", "open": "03"},
                        "combinedFrames": {"half:open": "half_eye", "closed:open": "02"},
                    },
                    "02": {"layers": ["A/face_closed"], "eyesClosed": True},
                    "03": {"layers": ["A/face_talk"], "eyesClosed": False},
                    "half_eye": {"layers": ["A/face_half"], "eyesClosed": False, "frameOnly": True},
                    "half_mouth": {"layers": ["A/face_half"], "eyesClosed": False, "frameOnly": True},
                },
            }
        },
        "layers": {
            "A/body": _layer("body", 0),
            "A/face_open": _layer("face_open", 10),
            "A/face_closed": _layer("face_closed", 10),
            "A/face_half": _layer("face_half", 10),
            "A/face_talk": _layer("face_talk", 10),
            "A/blush": _layer("blush", 20),
        },
    }
    return root, data


# ============================================================================
# 1. Image header dimension parsing (PNG, WebP VP8/VP8L/VP8X, JPEG)
# ============================================================================


@pytest.mark.parametrize(
    ("filename", "payload", "expected"),
    [
        ("ok.png", _make_png(320, 480), (320, 480)),
        ("zero.png", _make_png(0, 100), None),
        ("short.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 10, None),
        ("vp8.webp", _make_webp_vp8(640, 960), (640, 960)),
        ("vp8_zero.webp", _make_webp_vp8(0, 960), None),
        ("vp8l.webp", _make_webp_vp8l(512, 768), (512, 768)),
        ("vp8x.webp", _make_webp_vp8x(1920, 1080), (1920, 1080)),
        ("vp8_unknown.webp", b"RIFF\x16\x00\x00\x00WEBPJUNK" + b"\x00" * 20, None),
        ("sof0.jpg", _make_jpeg(800, 600, sof_marker=0xC0, prefix_app0=True), (800, 600)),
        ("sof2.jpg", _make_jpeg(400, 300, sof_marker=0xC2, prefix_app0=False), (400, 300)),
        ("eoi.jpg", b"\xff\xd8\xff\xd9" + b"\x00" * 16, None),
        ("bad_marker.jpg", b"\xff\xd8\x00\x00" + b"\x00" * 16, None),
        ("short_len.jpg", b"\xff\xd8\xff\xe0\x00" + b"\x00" * 11, None),
        ("bad_len.jpg", b"\xff\xd8\xff\xe0\x00\x01" + b"\x00" * 16, None),
        ("tiny.bin", b"1234", None),
        ("unknown.bin", b"0123456789abcdef0123", None),
    ],
)
def test_read_image_size_formats_and_malformed_headers(
    tmp_path: Path, filename: str, payload: bytes, expected: tuple[int, int] | None
) -> None:
    img = tmp_path / filename
    img.write_bytes(payload)
    assert pm._read_image_size(img) == expected


def test_read_image_size_missing_and_unreadable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert pm._read_image_size(tmp_path / "does_not_exist.png") is None
    img = tmp_path / "err.png"
    img.write_bytes(_make_png(10, 10))
    monkeypatch.setattr(Path, "open", lambda self, *a, **kw: (_ for _ in ()).throw(OSError("denied")))
    assert pm._read_image_size(img) is None


def test_get_costume_sprite_size_falls_back_to_image_header(tmp_path: Path) -> None:
    costume_dir = tmp_path / "uniform"
    costume_dir.mkdir()
    (costume_dir / "01.png").write_bytes(_make_png(250, 500))
    available = {"01": {"file": "01.png"}}
    assert pm._get_costume_sprite_size(tmp_path, "uniform", available) == (250, 500)


# ============================================================================
# 2. Declarative v3 schema edge cases and error diagnostics
# ============================================================================


def test_v3_schema_accepts_full_manifest_and_tracks_mouth_half_reference(tmp_path: Path) -> None:
    root, data = _make_v3_pack(tmp_path)
    assert _validate_v3(root, data) == (True, "")
    parsed = PortraitManifestV3.model_validate(data)
    assert parsed.find_unused_frame_only_faces() == []


def test_v3_validate_rejects_non_dict_input(tmp_path: Path) -> None:
    for bad in ([], "layers", 123, None):
        valid, reason = _validate_v3(tmp_path, bad)  # type: ignore[arg-type]
        assert valid is False
        assert reason == "layers.json must be a JSON object"


def test_v3_validate_rejects_missing_version_and_empty_containers(tmp_path: Path) -> None:
    root, data = _make_v3_pack(tmp_path)
    del data["version"]
    valid, reason = _validate_v3(root, data)
    assert valid is False
    assert "version must be 3" in reason

    for key in ("canvases", "outfits", "poses", "faces", "looks", "layers"):
        root2, data2 = _make_v3_pack(tmp_path / key)
        data2[key] = {}
        ok, msg = _validate_v3(root2, data2)
        assert ok is False
        assert f"'{key}' must be a non-empty object" in msg


@pytest.mark.parametrize(
    ("mutate", "expected_fragment"),
    [
        (lambda d: d["faces"]["01"].__setitem__("emotion", "bogus"), "has invalid emotion 'bogus'"),
        (lambda d: d["faces"]["01"].__setitem__("weights", {"bogus": 2}), "weights entry 'bogus' is invalid"),
        (
            lambda d: d["looks"]["a/uniform"]["faces"]["01"].__setitem__("combinedFrames", {"open:open": "02"}),
            "has invalid phases",
        ),
        (
            lambda d: d["looks"]["a/uniform"]["faces"]["01"]["blink"].__setitem__("closed", "missing"),
            "blink closed partner 'missing' not in look faces",
        ),
        (
            lambda d: d["looks"]["a/uniform"]["faces"]["01"]["mouth"].__setitem__("closed", "missing"),
            "mouth closed partner 'missing' not in look faces",
        ),
        (
            lambda d: d["looks"]["a/uniform"]["faces"]["01"]["mouth"].__setitem__("half", "missing"),
            "mouth half partner 'missing' not in look faces",
        ),
        (
            lambda d: d["looks"]["a/uniform"]["body"].append("A/missing"),
            "references unknown layer 'A/missing'",
        ),
        (
            lambda d: d["looks"]["a/uniform"].__setitem__("pose", "ghost"),
            "references unknown pose 'ghost'",
        ),
        (
            lambda d: d["looks"]["a/uniform"].__setitem__("outfit", "ghost"),
            "references unknown outfit 'ghost'",
        ),
        (
            lambda d: d["looks"]["a/uniform"]["faces"].__setitem__(
                "unlisted", {"layers": ["A/face_open"], "eyesClosed": False}
            ),
            "not found in top-level faces",
        ),
        (
            lambda d: d.__setitem__("defaultOutfit", "ghost"),
            "defaultOutfit 'ghost' not found in outfits",
        ),
        (
            lambda d: d["layers"]["A/body"].__setitem__("canvas", "NO_SUCH"),
            "references unknown canvas 'NO_SUCH'",
        ),
        (
            lambda d: d["looks"]["a/uniform"]["faces"]["01"]["blush"].append("A/missing"),
            "references unknown layer 'A/missing'",
        ),
        (
            lambda d: d["layers"]["A/body"].__setitem__("file", "layers/A/bad..name.webp"),
            "file must match layers/A/<name>.webp or .png",
        ),
        (
            lambda d: d["outfits"]["uniform"].__setitem__("icon", None),
            "must not be null",
        ),
    ],
)
def test_v3_schema_rejects_invalid_references_and_values(
    tmp_path: Path, mutate: Any, expected_fragment: str
) -> None:
    root, data = _make_v3_pack(tmp_path)
    mutate(data)
    valid, reason = _validate_v3(root, data)
    assert valid is False
    assert expected_fragment in reason


def test_v3_schema_rejects_missing_default_look_combination(tmp_path: Path) -> None:
    root, data = _make_v3_pack(tmp_path)
    data["outfits"]["casual"] = {"name": "便服"}
    data["poses"]["b"] = {"name": "站姿2", "canvas": "A"}
    look_template = data["looks"].pop("a/uniform")
    data["looks"]["a/casual"] = {**look_template, "pose": "a", "outfit": "casual"}
    data["looks"]["b/uniform"] = {**look_template, "pose": "b", "outfit": "uniform"}
    valid, reason = _validate_v3(root, data)
    assert valid is False
    assert "default look 'a/uniform' does not exist in looks" in reason


def test_v3_validate_rejects_layer_escaping_canvas_and_resolve_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, data = _make_v3_pack(tmp_path)
    outside = tmp_path / "outside.webp"
    outside.write_bytes(TINY_WEBP)
    target = root / "layers" / "A" / "body.webp"
    real_resolve = Path.resolve

    monkeypatch.setattr(Path, "resolve", lambda self, *a, **kw: outside if self == target else real_resolve(self, *a, **kw))
    valid, reason = _validate_v3(root, data)
    assert valid is False
    assert "escapes layer canvas folder" in reason

    def fail_target(self: Path, *a: Any, **kw: Any) -> Path:
        if self == target:
            raise OSError("boom")
        return real_resolve(self, *a, **kw)

    monkeypatch.setattr(Path, "resolve", fail_target)
    valid, reason = _validate_v3(root, data)
    assert valid is False
    assert "path resolution failed" in reason

    monkeypatch.setattr(Path, "resolve", lambda self, *a, **kw: (_ for _ in ()).throw(OSError("root boom")))
    valid, reason = _validate_v3(root, data)
    assert valid is False
    assert reason == "portrait root path resolution failed"


# ============================================================================
# 3. Missing-layer pruning, v3 normalization, and v1/v2 normalization edges
# ============================================================================


def test_v3_missing_half_and_blush_layers_prune_cleanly_without_dropping_base_face(tmp_path: Path) -> None:
    root, data = _make_v3_pack(tmp_path)
    # Remove face_half (drops half_eye & half_mouth -> prunes blink.half, mouth.half, and half:open)
    # and remove blush (prunes per-face blush and look blush/fx).
    (root / "layers" / "A" / "face_half.webp").unlink()
    (root / "layers" / "A" / "blush.webp").unlink()
    # Keep only combinedFrames pointing at half_eye so combinedFrames gets deleted completely.
    data["looks"]["a/uniform"]["faces"]["01"]["combinedFrames"] = {"half:open": "half_eye"}
    # Omit weights on face 03 and use an alias-matched primary emotion to cover fallback weighting.
    del data["faces"]["03"]["weights"]
    data["faces"]["03"]["emotion"] = "blush"

    normalized = _normalize_v3(root, data)
    assert normalized is not None
    look = normalized["looks"]["a/uniform"]
    face01 = look["faces"]["01"]
    assert face01["blink"] == {"closed": "02"}
    assert face01["mouth"] == {"closed": "01", "open": "03"}
    assert "combinedFrames" not in face01
    assert face01["blush"] == []
    assert look["blush"] == []
    assert look["fx"]["sparkle"] == []
    assert normalized["costumes"][0]["stage"] == {"scale": 1.05, "offset": {"x": 0, "y": -10}}
    assert normalized["faces"]["03"]["weights"] == {"blush": 3}
    assert any(item == {"id": "03", "strength": 1} for item in normalized["expression_sets"]["shy"])


def test_v3_look_dropped_when_only_frame_only_faces_remain(tmp_path: Path) -> None:
    root, data = _make_v3_pack(tmp_path)
    for fid in ("face_open", "face_closed", "face_talk"):
        (root / "layers" / "A" / f"{fid}.webp").unlink()
    assert _normalize_v3(root, data) is None


def test_v1_v2_available_sprites_and_normalize_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "portrait"
    (root / "casual").mkdir(parents=True)
    (root / "casual" / "01.png").write_bytes(_make_png(50, 50))
    (root / "casual" / "evil.svg").write_bytes(b"<svg/>")

    assert pm._available_sprites(root, "casual", "not_a_dict") == {}
    entries = {
        "good": {"file": "01.png"},
        "bad_entry": "not_a_dict",
        "bad_file_type": {"file": 123},
        "bad_ext": {"file": "evil.svg"},
    }
    assert list(pm._available_sprites(root, "casual", entries)) == ["good"]

    # Legacy manifest with malformed top-level shapes returns None.
    assert _normalize(root, {"costumes": "bad", "sprites": {}}, legacy=True) is None
    assert _normalize(root, {"costumes": [{"id": "casual"}], "sprites": "bad"}, legacy=True) is None

    # v2 manifest with non-dict faces or expression_sets returns None.
    v2_base = {"costumes": {"casual": {"name": "Casual", "sprites": {"01": {"file": "01.png"}}}}}
    assert _normalize(root, {**v2_base, "faces": "bad", "expression_sets": {}}, legacy=False) is None
    assert _normalize(
        root,
        {**v2_base, "faces": {"01": {"label": "Ok"}}, "expression_sets": {"gentle": []}},
        legacy=False,
    ) is None

    # Root resolution failure and sprite resolution failure return empty/None cleanly.
    real_resolve = Path.resolve
    sprite_path = root / "casual" / "01.png"
    monkeypatch.setattr(
        Path,
        "resolve",
        lambda self, *a, **kw: (_ for _ in ()).throw(OSError("denied")) if self == sprite_path else real_resolve(self, *a, **kw),
    )
    assert pm._available_sprites(root, "casual", {"01": {"file": "01.png"}}) == {}

    monkeypatch.setattr(Path, "resolve", lambda self, *a, **kw: (_ for _ in ()).throw(OSError("root denied")))
    assert pm._available_sprites(root, "casual", {"01": {"file": "01.png"}}) == {}


# ============================================================================
# 4. Cache signature and loader fallback edge cases
# ============================================================================


def test_signature_handles_empty_layers_dir_and_scandir_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_portrait_manifest_cache()
    root = tmp_path / "portrait"
    (root / "layers").mkdir(parents=True)
    sig = pm._portrait_manifest_signature(root.resolve())
    assert sig is not None
    assert any(entry[0] == "layers" and entry[2] == () for entry in sig[1])

    # When os.scandir fails, load_portrait_manifest falls back to uncached loading cleanly.
    v3_root, v3_data = _make_v3_pack(tmp_path / "fallback")
    (v3_root / "layers.json").write_text(json.dumps(v3_data), encoding="utf-8")
    monkeypatch.setattr(os, "scandir", lambda path: (_ for _ in ()).throw(OSError("scan failed")))
    loaded = load_portrait_manifest(v3_root)
    assert loaded is not None and loaded["version"] == 3


def test_loader_handles_root_resolve_failure_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root, data = _make_v3_pack(tmp_path)
    (root / "layers.json").write_text(json.dumps(data), encoding="utf-8")
    (root / "expressions.json").write_text(json.dumps({"costumes": {}}), encoding="utf-8")

    monkeypatch.setattr(Path, "resolve", lambda self, *a, **kw: (_ for _ in ()).throw(OSError("resolve failed")))
    with caplog.at_level(logging.WARNING, logger="galgame2voice.services.portrait_manifest"):
        assert load_portrait_manifest(root) is None
        assert pm._load_portrait_manifest_uncached(root) is None
        assert pm._load_whole_image_manifest(root) is None
    assert "portrait root path resolution failed" in caplog.text
