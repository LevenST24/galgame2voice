from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from scripts.tools import build_face_expression_map as bfem
from scripts.tools import compose_portrait_layers as cpl


# ---------------------------------------------------------------------------
# build_face_expression_map.py tests
# ---------------------------------------------------------------------------


def test_read_sinfo_strips_nul_and_parses_faces(tmp_path: Path) -> None:
    sinfo = tmp_path / "pose.sinfo.txt"
    content = (
        b"header line\n"
        b"face 01 base \xe8\xa1\xa8\xe6\x83\x85/\xe5\x9f\xba\xe6\x9c\xac\xe8\xa1\xa8\xe6\x83\x85\n"
        b"face\x00 01h base \xe8\xa1\xa8\xe6\x83\x85/\xe7\x85\xa7\xe3\x82\x8c\xe3\x82\x8b\xe9\xa0\xac\n"
        b"other 99 foo\n"
    )
    sinfo.write_bytes(content)

    entries = bfem.read_sinfo(sinfo)
    assert entries == [
        ("01", "表情/基本表情"),
        ("01h", "表情/照れる頬"),
    ]


def test_decompose_longest_first_and_regions() -> None:
    parts = bfem.decompose("追加/7　笑顔1眼口 照れる")
    assert len(parts) == 2
    assert parts[0]["jp"] == "笑顔1"
    assert parts[0]["regions"] == 2
    assert parts[0]["label"] == "微笑眼口"
    assert parts[1]["jp"] == "照れる"
    assert parts[1]["regions"] == 1
    assert parts[1]["label"] == "害羞"

    assert bfem.decompose("表情/未知の表現") == []


def test_merge_tie_breaking_and_empty_default() -> None:
    # Empty parts -> gentle
    info_empty, counts_empty = bfem.merge([])
    assert info_empty == {"primary": "gentle", "weights": {}}
    assert counts_empty == {}

    # Generic (gentle: 2) vs specific (sad: 2) -> sad wins tie
    parts = [
        {"romaji": "base", "regions": 1, "emotions": {"gentle": 2}},
        {"romaji": "lonely", "regions": 1, "emotions": {"sad": 2}},
    ]
    info, counts = bfem.merge(parts)
    assert info["primary"] == "sad"
    assert counts == {"base": 1, "lonely": 1}


def test_build_merges_blush_variants_and_longer_jp(tmp_path: Path) -> None:
    sinfo = tmp_path / "test.sinfo.txt"
    sinfo.write_text(
        "\n".join(
            [
                "face 01 base 表情/基本表情",
                "face 01h base 表情/基本表情 頬",
                "face 02 base 追加/1 寂しい口",
                "face 02 base 追加/10 寂しい眉口",
            ]
        ),
        encoding="utf-8",
    )

    faces = bfem.build([sinfo])
    assert set(faces.keys()) == {"01", "02"}
    assert faces["01"]["kind"] == "core"
    assert faces["01"]["has_blush"] is True
    assert faces["01"]["blush_jp"] == "表情/基本表情 頬"

    assert faces["02"]["kind"] == "extra"
    assert faces["02"]["has_blush"] is False
    assert faces["02"]["jp"] == "追加/10 寂しい眉口"


def test_build_expression_sets_ranking_and_cap() -> None:
    faces = {
        "10": {"primary": "normal"},
        "02": {"primary": "gentle"},
        "01": {"primary": "gentle"},
    }
    # Add 20 happy faces to verify POOL_MAX_SIZE (18) cap
    for i in range(1, 21):
        faces[f"{100 + i}"] = {"primary": "happy"}

    sets = bfem.build_expression_sets(faces)
    assert [e["id"] for e in sets["gentle"]] == ["01", "02", "10"]
    assert [e["strength"] for e in sets["gentle"]] == [3, 3, 2]
    assert len(sets["happy"]) == bfem.POOL_MAX_SIZE


def test_contact_sheet_and_main_skip_sheet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    Image = pytest.importorskip("PIL.Image")

    src = tmp_path / "src"
    gallery = src / "gallery" / "ナツメa" / "ウェイトレス" / "diff1"
    gallery.mkdir(parents=True)
    Image.new("RGBA", (100, 200), (255, 0, 0, 255)).save(gallery / "01.png")

    sinfo = src / "ナツメa.sinfo.txt"
    sinfo.write_text("face 01 base 表情/笑顔1\n", encoding="utf-8")

    # Test contact_sheet directly (02.png missing is skipped cleanly)
    faces = {"01": {"primary": "happy", "weights": {"happy": 2}}, "02": {"primary": "sad", "weights": {"sad": 3}}}
    sheet_out = tmp_path / "sheet.png"
    bfem.contact_sheet(faces, gallery, sheet_out, cols=2)
    assert sheet_out.is_file()

    # Test main with --skip-sheet
    out_json = tmp_path / "faces_map.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["build_face_expression_map.py", "--src", str(src), "--out", str(out_json), "--skip-sheet"],
    )
    bfem.main()
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["pose"] == "ナツメa"
    assert "01" in data["faces"]


# ---------------------------------------------------------------------------
# compose_portrait_layers.py tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["", ".", "..", "a/b", "a\\b", "a:b", 123])
def test_identifier_rejects_invalid_values(bad) -> None:
    with pytest.raises(ValueError, match="Invalid portrait identifier"):
        cpl._identifier(bad)  # type: ignore[arg-type]


def test_identifier_accepts_valid_value() -> None:
    assert cpl._identifier("natsume_a") == "natsume_a"


def _make_coords_and_slices(tmp_path: Path, *, img_size: tuple[int, int] = (20, 40)):
    Image = pytest.importorskip("PIL.Image")
    slices = tmp_path / "slices"
    slices.mkdir(parents=True)
    Image.new("RGBA", img_size, (0, 128, 255, 255)).save(slices / "poseA_body.png")
    Image.new("RGBA", (10, 10), (255, 0, 0, 255)).save(slices / "poseA_face01.png")

    coordinates = {
        "poseA": {
            "layers": [
                {"layer_id": "body", "z_order": 1, "hd": {"left": 0, "top": 0, "width": 20, "height": 40}},
                {"layer_id": "face01", "z_order": 2, "hd": {"left": 5, "top": 5, "width": 10, "height": 10}},
                {"layer_id": "oob", "z_order": 3, "hd": {"left": 15, "top": 0, "width": 10, "height": 10}},
            ]
        }
    }
    plan = {
        "costumes": [
            {
                "id": "casual",
                "pose": "poseA",
                "frame_layer": "body",
                "sprites": {"gentle": ["face01", "body"]},
            }
        ]
    }
    return coordinates, plan, slices


def test_export_portraits_happy_path_and_main(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    Image = pytest.importorskip("PIL.Image")
    coords, plan, slices = _make_coords_and_slices(tmp_path)
    out = tmp_path / "out"

    prov = cpl.export_portraits(coords, plan, slices, out, height=20)
    assert prov["height"] == 20
    assert (out / "composition.json").is_file()
    sprite_path = out / "casual" / "gentle.png"
    assert sprite_path.is_file()
    with Image.open(sprite_path) as im:
        assert im.size == (10, 20)

    # Test main() CLI
    coords_path = tmp_path / "coords.json"
    plan_path = tmp_path / "plan.json"
    coords_path.write_text(json.dumps(coords), encoding="utf-8")
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    cli_out = tmp_path / "cli_out"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "compose_portrait_layers.py",
            "--coordinates",
            str(coords_path),
            "--plan",
            str(plan_path),
            "--slices",
            str(slices),
            "--output",
            str(cli_out),
            "--height",
            "20",
        ],
    )
    cpl.main()
    assert (cli_out / "casual" / "gentle.png").is_file()


def test_export_portraits_validation_failures(tmp_path: Path) -> None:
    pytest.importorskip("PIL.Image")
    coords, plan, slices = _make_coords_and_slices(tmp_path)

    with pytest.raises(ValueError, match="Sprite height must be positive"):
        cpl.export_portraits(coords, plan, slices, tmp_path / "out0", height=0)

    existing = tmp_path / "existing"
    existing.mkdir()
    with pytest.raises(ValueError, match="Output already exists"):
        cpl.export_portraits(coords, plan, slices, existing)

    with pytest.raises(ValueError, match="No portrait sprites requested"):
        cpl.export_portraits(coords, {"costumes": []}, slices, tmp_path / "out_empty")

    dup_costume = {"costumes": [plan["costumes"][0], plan["costumes"][0]]}
    with pytest.raises(ValueError, match="Duplicate costume"):
        cpl.export_portraits(coords, dup_costume, slices, tmp_path / "out_dup")

    dup_stack = {
        "costumes": [
            {"id": "c1", "pose": "poseA", "frame_layer": "body", "sprites": {"gentle": ["body", "body"]}}
        ]
    }
    with pytest.raises(ValueError, match="Empty or duplicate layer stack"):
        cpl.export_portraits(coords, dup_stack, slices, tmp_path / "out_stack")

    oob_plan = {
        "costumes": [
            {"id": "c1", "pose": "poseA", "frame_layer": "body", "sprites": {"gentle": ["body", "oob"]}}
        ]
    }
    with pytest.raises(ValueError, match="Layer exceeds shared frame"):
        cpl.export_portraits(coords, oob_plan, slices, tmp_path / "out_oob")

    # Size mismatch between slice PNG and HD coordinates
    bad_coords, bad_plan, bad_slices = _make_coords_and_slices(tmp_path / "mismatch", img_size=(19, 40))
    with pytest.raises(ValueError, match="Layer size differs from HD coordinates"):
        cpl.export_portraits(bad_coords, bad_plan, bad_slices, tmp_path / "out_mismatch")
