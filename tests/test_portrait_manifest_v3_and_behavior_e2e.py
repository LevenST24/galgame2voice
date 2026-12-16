"""End-to-end integration tests for portrait manifest v3 normalization and character behavior bounds."""

from __future__ import annotations

import json
from pathlib import Path
import struct
import zlib

from pydantic import ValidationError
import pytest

from galgame2voice.schemas.character_behavior import CharacterBehaviorConfig
from galgame2voice.schemas.portrait_manifest import PortraitManifestV3
from galgame2voice.services.character_behavior import (
    GENERIC_DEFAULT_BEHAVIOR,
    NATSUME_BUILTIN_BEHAVIOR,
    resolve_character_behavior,
)
from galgame2voice.services.portrait_manifest import find_portrait_file


def _write_minimal_png(path: Path, width: int = 16, height: int = 16) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw_scanline = b"\x00" + (b"\x00\x00\x00\x00" * width)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(raw_scanline * height)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")
    path.write_bytes(png)


def test_portrait_manifest_v3_normalization_and_case_lookup(tmp_path: Path) -> None:
    pack = tmp_path / "characters" / "heroine"
    _write_minimal_png(pack / "Uniform" / "01.PNG", width=64, height=64)
    _write_minimal_png(pack / "layers" / "stand" / "01.png", width=64, height=64)
    _write_minimal_png(pack / "layers" / "stand" / "02.png", width=64, height=64)

    # Case-insensitive file lookup works cross-platform
    found = find_portrait_file(pack, "uniform/01.png")
    assert found is not None
    assert found.is_file()

    manifest_payload = {
        "version": 3,
        "defaultOutfit": "uniform",
        "defaultPose": "stand",
        "canvases": {"stand": {"width": 64, "height": 64}},
        "outfits": {"uniform": {"name": "Uniform"}},
        "poses": {"stand": {"name": "Stand", "canvas": "stand"}},
        "faces": {
            "gentle": {"emotion": "gentle", "label": "Gentle"},
            "happy": {"emotion": "happy", "label": "Happy"},
        },
        "looks": {
            "stand/uniform": {
                "outfit": "uniform",
                "pose": "stand",
                "crop": {"left": 0, "top": 0, "width": 64, "height": 64},
                "faceRect": {"x": 16, "y": 8, "width": 32, "height": 32},
                "headAnchor": {"x": 32, "y": 24},
                "body": ["base"],
                "defaultFace": "gentle",
                "faces": {
                    "gentle": {"layers": ["base"], "eyesClosed": False},
                    "happy": {"layers": ["alt"], "eyesClosed": False},
                },
            },
        },
        "layers": {
            "base": {
                "file": "layers/stand/01.png",
                "canvas": "stand",
                "rect": {"x": 0, "y": 0, "width": 64, "height": 64},
                "z": 0,
                "opacity": 1.0,
            },
            "alt": {
                "file": "layers/stand/02.png",
                "canvas": "stand",
                "rect": {"x": 0, "y": 0, "width": 64, "height": 64},
                "z": 0,
                "opacity": 1.0,
            },
        },
    }
    manifest = PortraitManifestV3.model_validate(manifest_payload)
    assert manifest.version == 3
    assert manifest.defaultOutfit == "uniform"
    assert manifest.defaultPose == "stand"
    assert "stand/uniform" in manifest.looks


def test_character_behavior_bounds_clamping_and_fallback(tmp_path: Path) -> None:
    # 1. Valid custom behavior.json within bounds
    custom_pack = tmp_path / "characters" / "custom_char"
    custom_pack.mkdir(parents=True, exist_ok=True)
    (custom_pack / "behavior.json").write_text(
        json.dumps(
            {
                "version": "1.0",
                "inherit_default_compliments": False,
                "base_turn_points": 2,
                "max_turn_points": 8,
                "min_turn_points": -5,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    resolved = resolve_character_behavior(character_name="CustomChar", pack_dir=custom_pack)
    assert resolved.base_turn_points == 2
    assert resolved.max_turn_points == 8
    assert resolved.min_turn_points == -5
    assert resolved.inherit_default_compliments is False

    # 2. Out-of-bounds values are rejected by schema and fall back safely to GENERIC_DEFAULT_BEHAVIOR
    with pytest.raises(ValidationError):
        CharacterBehaviorConfig(base_turn_points=9999)

    bad_pack = tmp_path / "characters" / "bad_char"
    bad_pack.mkdir(parents=True, exist_ok=True)
    (bad_pack / "behavior.json").write_text(
        json.dumps({"version": "1.0", "base_turn_points": 9999}),
        encoding="utf-8",
    )
    fallback = resolve_character_behavior(character_name="BadChar", pack_dir=bad_pack)
    assert fallback == GENERIC_DEFAULT_BEHAVIOR

    # 3. Legacy Natsume preset vs non-Natsume character without behavior.json
    natsume_cfg = resolve_character_behavior(character_name="四季夏目", pack_dir=None)
    assert natsume_cfg == NATSUME_BUILTIN_BEHAVIOR

    other_cfg = resolve_character_behavior(character_name="夏目贵志", pack_dir=None)
    assert other_cfg == GENERIC_DEFAULT_BEHAVIOR
