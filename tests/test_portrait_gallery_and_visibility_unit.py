"""Unit tests for scripts/tools/build_portrait_gallery.py and build_face_visibility.py."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from scripts.tools import build_face_visibility as bfv
from scripts.tools import build_portrait_gallery as bpg


def test_costumes_mapping_structure():
    assert len(bpg.COSTUMES) >= 1
    for gallery_name, entry in bpg.COSTUMES.items():
        assert isinstance(gallery_name, str) and gallery_name
        assert isinstance(entry, tuple) and len(entry) == 3
        costume_id, zh_name, icon = entry
        assert costume_id and zh_name and icon


def test_load_index_missing_file_returns_default(tmp_path: Path):
    missing = tmp_path / "expressions.json"
    result = bpg.load_index(missing)
    assert result == {
        "version": 2,
        "pose": "",
        "costumes": {},
        "faces": {},
        "expression_sets": {},
    }


def test_load_index_existing_file_parses_json(tmp_path: Path):
    path = tmp_path / "expressions.json"
    payload = {"version": 2, "pose": "p1", "costumes": {"maid": {}}, "faces": {}, "expression_sets": {}}
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert bpg.load_index(path) == payload


def test_load_index_invalid_json_raises(tmp_path: Path):
    path = tmp_path / "expressions.json"
    path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        bpg.load_index(path)


def test_index_faces_filters_missing_and_carries_blush_and_parts():
    faces_map = {
        "faces": {
            "01": {
                "label": "smile",
                "jp": "笑顔",
                "primary": "happy",
                "weights": {"happy": 1.0},
                "parts": [{"romaji": "egao", "regions": ["mouth"], "extra": "ignored"}],
            },
            "02": {
                "label": "sad",
                "jp": "悲しい",
                "primary": "sad",
                "weights": {"sad": 1.0},
                "parts": [],
            },
            "03": {
                "label": "missing",
                "jp": "なし",
                "primary": "neutral",
                "weights": {},
                "parts": [],
            },
        }
    }
    sprites = {
        "01": {"file": "01.webp", "width": 500, "height": 1080},
        "01h": {"file": "01h.webp", "width": 500, "height": 1080},
        "02": {"file": "02.webp", "width": 500, "height": 1080},
    }

    indexed = bpg.index_faces(faces_map, sprites)
    assert set(indexed.keys()) == {"01", "02"}
    assert indexed["01"]["blush"] == "01h"
    assert indexed["01"]["parts"] == [{"romaji": "egao", "regions": ["mouth"]}]
    assert indexed["02"]["blush"] is None


def test_index_faces_empty_inputs():
    assert bpg.index_faces({"faces": {}}, {"01": {}}) == {}
    assert bpg.index_faces({"faces": {"01": {"label": "a", "jp": "a", "primary": "a", "weights": {}, "parts": []}}}, {}) == {}


def test_cut_sprites_resizes_skips_missing_and_respects_mtime(tmp_path: Path):
    pil_image = pytest.importorskip("PIL.Image")

    src_dir = tmp_path / "src"
    out_dir = tmp_path / "out" / "nested"
    src_dir.mkdir(parents=True)

    # Normal image 200x400 -> aspect ratio 0.5 -> width = round(200 * 1080 / 400) = 540
    pil_image.new("RGBA", (200, 400), (255, 0, 0, 255)).save(src_dir / "01.png")
    # Very narrow image 1x2000 -> width = max(1, round(1 * 1080 / 2000)) = 1
    pil_image.new("RGBA", (1, 2000), (0, 255, 0, 255)).save(src_dir / "01h.png")

    sprites = bpg.cut_sprites(src_dir, out_dir, ["01", "99"])
    assert set(sprites.keys()) == {"01", "01h"}
    assert sprites["01"] == {"file": "01.webp", "width": 540, "height": bpg.SPRITE_HEIGHT}
    assert sprites["01h"] == {"file": "01h.webp", "width": 1, "height": bpg.SPRITE_HEIGHT}
    assert (out_dir / "01.webp").is_file()
    assert (out_dir / "01h.webp").is_file()

    # Second run with newer dest mtime should skip re-encoding
    dest = out_dir / "01.webp"
    src = src_dir / "01.png"
    src_mtime = src.stat().st_mtime
    os.utime(dest, (src_mtime + 10, src_mtime + 10))
    dest_mtime_before = dest.stat().st_mtime

    sprites2 = bpg.cut_sprites(src_dir, out_dir, ["01"])
    assert sprites2["01"]["width"] == 540
    assert dest.stat().st_mtime == dest_mtime_before


def test_build_portrait_gallery_main_skips_missing_dirs_and_writes_index(tmp_path: Path, monkeypatch):
    pil_image = pytest.importorskip("PIL.Image")

    faces_map_path = tmp_path / "faces_map.json"
    faces_map = {
        "faces": {
            "01": {
                "label": "smile",
                "jp": "笑顔",
                "primary": "happy",
                "weights": {"happy": 1.0},
                "parts": [],
            }
        },
        "expression_sets": {"happy": [{"id": "01"}]},
    }
    faces_map_path.write_text(json.dumps(faces_map), encoding="utf-8")

    gallery_dir = tmp_path / "gallery"
    maid_dir = gallery_dir / "poseA" / "メイド服" / "diff1"
    maid_dir.mkdir(parents=True)
    pil_image.new("RGBA", (100, 200), (10, 20, 30, 255)).save(maid_dir / "01.png")

    out_dir = tmp_path / "portrait"
    out_dir.mkdir()

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build_portrait_gallery.py",
            "--faces-map",
            str(faces_map_path),
            "--gallery",
            str(gallery_dir),
            "--pose",
            "poseA",
            "--diff",
            "diff1",
            "--costume",
            "メイド服",
            "--out",
            str(out_dir),
            "--default-costume",
            "maid",
        ],
    )
    bpg.main()

    index_file = out_dir / "expressions.json"
    assert index_file.is_file()
    data = json.loads(index_file.read_text(encoding="utf-8"))
    assert data["pose"] == "poseA"
    assert data["default_costume"] == "maid"
    assert "maid" in data["costumes"]
    assert "01" in data["faces"]


def test_build_portrait_gallery_main_unknown_costume_raises(tmp_path: Path, monkeypatch):
    faces_map_path = tmp_path / "faces_map.json"
    faces_map_path.write_text(json.dumps({"faces": {}, "expression_sets": {}}), encoding="utf-8")
    out_dir = tmp_path / "portrait"
    out_dir.mkdir()

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "build_portrait_gallery.py",
            "--faces-map",
            str(faces_map_path),
            "--gallery",
            str(tmp_path),
            "--costume",
            "nonexistent_costume",
            "--out",
            str(out_dir),
        ],
    )
    with pytest.raises(KeyError):
        bpg.main()


def test_l1_boundary_and_mismatch():
    assert bfv.l1([0, 128, 255], [0, 128, 255]) == 0.0
    assert bfv.l1([0, 0], [255, 255]) == 1.0
    assert bfv.l1([0, 255], [255, 255]) == pytest.approx(0.5)

    with pytest.raises(ValueError):
        bfv.l1([1, 2], [1])


def test_head_signature_returns_expected_length(tmp_path: Path):
    pil_image = pytest.importorskip("PIL.Image")
    img_path = tmp_path / "face.webp"
    pil_image.new("RGB", (128, 256), (120, 120, 120)).save(img_path, "WEBP")

    sig = bfv.head_signature(img_path)
    expected_len = bfv.SIGNATURE_SIZE[0] * bfv.SIGNATURE_SIZE[1]
    assert len(sig) == expected_len
    assert all(0 <= v <= 255 for v in sig)


def test_build_face_visibility_main_ranks_neighbours_and_skips_blush(tmp_path: Path, monkeypatch):
    pil_image = pytest.importorskip("PIL.Image")

    costume_dir = tmp_path / "maid"
    costume_dir.mkdir()

    # Create 3 distinct faces and 1 blush variant (01h)
    for name, color in [("01", 0), ("01h", 50), ("02", 100), ("03", 250)]:
        pil_image.new("L", (100, 200), color).save(costume_dir / f"{name}.webp", "WEBP")

    index_path = tmp_path / "expressions.json"
    index_data = {
        "costumes": {
            "maid": {
                "sprites": {
                    "01": {},
                    "01h": {},
                    "02": {},
                    "03": {},
                    "missing": {},
                }
            }
        },
        "expression_sets": {
            "tsundere": [{"id": "01"}, {"id": "02"}, {"id": "03"}],
            "empty_pool": [],
        },
    }
    index_path.write_text(json.dumps(index_data), encoding="utf-8")

    monkeypatch.setattr(
        sys,
        "argv",
        ["build_face_visibility.py", "--index", str(index_path), "--top", "1"],
    )
    bfv.main()

    updated = json.loads(index_path.read_text(encoding="utf-8"))
    vis = updated["visibility"]["maid"]["tsundere"]
    assert set(vis.keys()) == {"01", "02", "03"}
    # --top 1 caps neighbours to 1; 01's furthest neighbour is 03
    assert len(vis["01"]) == 1
    assert vis["01"][0]["id"] == "03"
    assert vis["01"][0]["delta"] > 0.5
    assert updated["visibility"]["maid"]["empty_pool"] == {}
