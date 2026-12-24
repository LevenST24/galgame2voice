"""Portrait packs on disk: layered (v3), numbered (v2) and legacy (v1). What loads, what is dropped, what is refused."""

import copy
import json
import logging
import os
from pathlib import Path
import struct

import pytest

from galgame2voice.services import portrait_manifest as pm
from galgame2voice.services.portrait_manifest import _validate_v3, load_portrait_manifest

LOOK, FACE = ("looks", "a/uniform"), ("looks", "a/uniform", "faces", "01")
GEOMETRY = {
    "crop": {"left": 540, "top": 865, "width": 792, "height": 1623},
    "faceRect": {"x": 175, "y": 0, "width": 362, "height": 325},
    "headAnchor": {"x": 356, "y": 2},
}


def png(width=1, height=1, tail=b""):
    """The header is all the app reads; the tail tells two pictures apart."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + b"\0" * 4 + tail


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _look(pose, outfit, default_face, faces, body, **extra):
    look = {"pose": pose, "outfit": outfit, "body": body, "defaultFace": default_face, "faces": faces}
    return {**look, **copy.deepcopy(GEOMETRY), **extra}


def make_v3_pack(root):
    """Two poses and two outfits; face 01 of a/uniform has blink, mouth and combined frames."""
    boxes = {
        "body": (600, 900, 700, 1500, 0), "coat": (600, 900, 700, 1500, 1), "blush": (650, 950, 200, 100, 20),
        "calm": (650, 950, 300, 200, 10), "brow": (650, 900, 320, 220, 15), "smile": (650, 950, 300, 200, 10),
        "shut": (650, 950, 300, 200, 10), "half": (650, 950, 300, 200, 10), "sweat": (650, 920, 80, 80, 25),
    }
    layers = {}
    (root / "layers" / "A").mkdir(parents=True, exist_ok=True)
    for name, (x, y, width, height, z) in boxes.items():
        (root / "layers" / "A" / f"{name}.webp").write_bytes(png(tail=name.encode()))
        layers[f"A/{name}"] = {
            "canvas": "A", "file": f"layers/A/{name}.webp",
            "rect": {"x": x, "y": y, "width": width, "height": height}, "z": z, "opacity": 1,
        }
    calm = {"layers": ["A/calm"], "eyesClosed": False}
    data = {
        "version": 3, "defaultOutfit": "uniform", "defaultPose": "a",
        "canvases": {"A": {"width": 1875, "height": 2656}},
        "outfits": {"uniform": {"name": "校服", "icon": "🎒"}, "casual": {"name": "便服", "icon": "👗"}},
        "poses": {"a": {"name": "站姿1", "canvas": "A"}, "b": {"name": "站姿2", "canvas": "A"}},
        "faces": {
            "01": {"label": "平常", "emotion": "gentle", "weights": {"gentle": 3}},
            "02": {"label": "微笑", "emotion": "happy", "weights": {"happy": 3}},
            "14": {"label": "闭眼", "emotion": "gentle", "weights": {"gentle": 1}},
            "20": {"label": "惊讶", "emotion": "surprised"},
        },
        "looks": {
            "a/uniform": _look("a", "uniform", "01", {
                "01": {
                    "layers": ["A/calm", "A/brow"], "eyesClosed": False, "blush": ["A/blush"],
                    "blink": {"half": "16", "closed": "14"}, "mouth": {"closed": "01", "half": "16", "open": "02"},
                    "combinedFrames": {"half:open": "16", "closed:open": "14"},
                },
                "02": {"layers": ["A/smile", "A/brow"], "eyesClosed": False},
                "14": {"layers": ["A/shut", "A/brow"], "eyesClosed": True},
                "16": {"layers": ["A/half", "A/brow"], "eyesClosed": False, "frameOnly": True},
            }, ["A/body", "A/coat"], blush=["A/blush"], fx={"sweat": ["A/sweat"]},
                stage={"scale": 1.05, "offset": {"x": 0, "y": -10}}),
            "b/uniform": _look("b", "uniform", "20", {"20": dict(calm)}, ["A/body"]),
            "a/casual": _look("a", "casual", "01", {"01": dict(calm)}, ["A/body"]),
        },
        "layers": layers,
    }
    write_json(root / "layers.json", data)
    return data


def make_v2_pack(root, **costume):
    (root / "uniform").mkdir(parents=True, exist_ok=True)
    (root / "uniform" / "01.png").write_bytes(png(100, 100))
    data = {
        "version": 2, "default_costume": "uniform",
        "costumes": {"uniform": {"name": "旧校服", "sprites": {"01": {"file": "01.png"}}, **costume}},
        "faces": {"01": {"label": "平常", "primary": "gentle"}},
        "expression_sets": {"gentle": [{"id": "01", "strength": 3}], "sad": [{"id": "gone"}]},
    }
    write_json(root / "expressions.json", data)
    return data


def make_v1_pack(root, **changes):
    (root / "casual").mkdir(parents=True, exist_ok=True)
    for name in ("gentle", "happy"):
        (root / "casual" / f"{name}.png").write_bytes(png())
    write_json(root / "manifest.json", {
        "default_costume": "casual",
        "costumes": [{"id": "casual", "name": "Casual", "icon": "C", "headAnchor": {"x": 1, "y": 1}}],
        "sprites": {"casual": {
            "gentle": {"file": "/static/characters/demo/casual/gentle.png", "description": "Calm"},
            "happy": {"file": "happy.png"}, "sad": {"file": "missing.png"}, "bad": "text", "odd": {"file": 1},
            "script": {"file": "evil.svg"},
        }}, **changes,
    })


@pytest.fixture
def root(tmp_path):
    return tmp_path / "portrait"


def change(data, path, value):
    for key in path[:-1]:
        data = data.setdefault(key, {})
    data[path[-1]] = value


def drop(root, *names):
    for name in names:
        (root / "layers" / "A" / f"{name}.webp").unlink()


# --- v3 ---


def test_v3_pack_loads_with_faces_pools_and_the_v2_keys_the_old_ui_reads(root):
    data = make_v3_pack(root)
    assert _validate_v3(root, data) == (True, "")
    with (root / "layers.json").open("a", encoding="utf-8") as index:
        index.write(" " * 1_300_000)  # Real packs list so many faces that this file passes 1 MiB.
    loaded = load_portrait_manifest(root)
    assert (loaded["enabled"], loaded["version"], loaded["sprites"], loaded["layer_offsets"]) == (True, 3, {}, {})
    assert "legacy" not in loaded
    assert loaded["default_costume"] == loaded["defaultOutfit"] == "uniform"
    assert loaded["default_pose"] == loaded["defaultPose"] == "a"
    uniform, casual = loaded["costumes"]
    assert (uniform["id"], uniform["name"], uniform["icon"], casual["id"]) == ("uniform", "校服", "🎒", "casual")
    assert {key: uniform[key] for key in GEOMETRY} == GEOMETRY and uniform["stage"]["scale"] == 1.05
    # Face 16 exists only as an animation frame: it moves the eyes but is never picked as a face.
    assert set(loaded["faces"]) == {"01", "02", "14", "20"}
    assert (loaded["faces"]["20"]["primary"], loaded["faces"]["20"]["weights"]) == ("surprised", {"surprised": 3})
    pools = loaded["expression_sets"]
    assert pools["gentle"] == [{"id": "01", "strength": 3}, {"id": "14", "strength": 1}]
    assert pools["happy"] == [{"id": "02", "strength": 3}] and pools["sad"] == []
    assert loaded["looks"] == data["looks"] and loaded["layers"] == data["layers"]


def test_an_emotion_without_its_own_face_uses_a_near_one_and_gentle_always_has_one(root):
    data = make_v3_pack(root)
    for face in data["faces"].values():
        face.update(emotion="blush", weights={"blush": 2})
    write_json(root / "layers.json", data)
    pools = load_portrait_manifest(root)["expression_sets"]
    assert pools["gentle"] == [{"id": "01", "strength": 1}]
    assert {"id": "02", "strength": 1} in pools["shy"]


@pytest.mark.parametrize("missing,partners", [
    (("half", "blush", "sweat"), {
        "blink": {"closed": "14"}, "mouth": {"closed": "01", "open": "02"}, "combinedFrames": {"closed:open": "14"}}),
    (("smile",), {"blink": {"half": "16", "closed": "14"}, "combinedFrames": {"half:open": "16", "closed:open": "14"}}),
    (("shut",), {"mouth": {"closed": "01", "half": "16", "open": "02"}, "combinedFrames": {"half:open": "16"}}),
    (("shut", "half"), {"mouth": {"closed": "01", "open": "02"}}),
], ids=["half-blush-fx", "mouth-open", "eyes-closed", "both-eye-frames"])
def test_missing_frame_files_only_cost_their_own_animation(root, missing, partners, caplog):
    make_v3_pack(root)
    before = load_portrait_manifest(root)
    drop(root, *missing)  # Deleted after the first load: the cached manifest must notice.
    after = load_portrait_manifest(root)
    look = after["looks"]["a/uniform"]
    base = look["faces"]["01"]
    assert look["defaultFace"] == "01"
    assert {key: base[key] for key in ("blink", "mouth", "combinedFrames") if key in base} == partners
    kept = [] if "blush" in missing else ["A/blush"]
    assert base["blush"] == look["blush"] == kept
    assert look["fx"]["sweat"] == ([] if "sweat" in missing else ["A/sweat"])
    assert ("14" in after["faces"], "02" in after["faces"]) == ("shut" not in missing, "smile" not in missing)
    assert (after["expression_sets"]["happy"] == []) is ("smile" in missing)
    assert "blink" in before["looks"]["a/uniform"]["faces"]["01"]
    assert f"layers/A/{missing[0]}.webp" in caplog.text


@pytest.mark.parametrize("missing,looks,pose,face", [
    (("coat",), {"b/uniform", "a/casual"}, "b", "20"),
    (("calm",), {"a/uniform"}, "a", "02"),
])
def test_missing_body_or_default_face_moves_to_what_can_still_be_drawn(root, missing, looks, pose, face):
    make_v3_pack(root)
    drop(root, *missing)
    loaded = load_portrait_manifest(root)
    assert set(loaded["looks"]) == looks
    assert (loaded["defaultOutfit"], loaded["defaultPose"], loaded["default_pose"]) == ("uniform", pose, pose)
    assert loaded["looks"][f"{pose}/uniform"]["defaultFace"] == face
    assert [c["id"] for c in loaded["costumes"]] == sorted({key.split("/")[1] for key in looks}, reverse=True)


@pytest.mark.parametrize("make_old,costume,face", [(make_v2_pack, "uniform", "01"), (make_v1_pack, "casual", "happy")])
def test_v3_carries_the_whole_image_pack_and_falls_back_to_it(root, make_old, costume, face, caplog):
    root.mkdir()
    make_old(root)
    whole = load_portrait_manifest(root)
    assert face in whole["sprites"][costume]
    data = make_v3_pack(root)
    loaded = load_portrait_manifest(root)
    assert loaded["version"] == 3 and loaded["legacy"] == whole
    write_json(root / "layers.json", {**data, "version": 999})
    assert load_portrait_manifest(root) == whole
    assert "Invalid layers.json" in caplog.text
    write_json(root / "layers.json", data)
    drop(root, "body")  # Every look needs it.
    assert load_portrait_manifest(root) == whole
    for name in ("expressions.json", "manifest.json"):
        (root / name).unlink(missing_ok=True)
    assert load_portrait_manifest(root) is None


V3_REFUSED = [
    (("version",), 2, "version must be 3"),
    (("canvases", "A", "width"), -100, "width and height must be positive integers"),
    (("canvases", "A/B"), {"width": 1, "height": 1}, ""),
    (("canvases", "画布"), {"width": 1, "height": 1}, ""),
    (("looks",), {}, "'looks' must be a non-empty object"),
    (("poses", "a", "canvas"), "UNKNOWN", "unknown canvas"),
    (("poses", "unused"), {"name": "未用", "canvas": "A"}, "pose 'unused' is not used by any look"),
    (("outfits", "unused"), {"name": "未用"}, "outfit 'unused' is not used by any look"),
    (("outfits", "uniform", "icon"), None, "must not be null"),
    (("defaultPose",), "ghost", "not found in poses"),
    (("defaultOutfit",), "ghost", "defaultOutfit 'ghost' not found in outfits"),
    (("faces", "01", "emotion"), "bogus", "has invalid emotion 'bogus'"),
    (("faces", "01", "weights"), {"bogus": 2}, "weights entry 'bogus' is invalid"),
    (("faces", "01", "weights", "gentle"), float("nan"), ""),
    (("layers", "A/body", "canvas"), "B", "references unknown canvas 'B'"),
    (("layers", "A/body", "rect", "x"), 2000, "lies outside canvas"),
    (("layers", "A/body", "file"), "layers/A/body.jpg", "must end in .webp or .png"),
    (("layers", "A/body", "file"), "../secret.webp", "is not a safe relative path"),
    (("layers", "A/body", "file"), r"layers\A\body.webp", "is not a safe relative path"),
    (("layers", "A/body", "file"), "layers/B/body.webp", "file must match layers/A/<name>.webp or .png"),
    (("layers", "A/body", "file"), "layers/A/bad..name.webp", "file must match layers/A/<name>.webp or .png"),
    ((*LOOK, "pose"), "ghost", "references unknown pose 'ghost'"),
    ((*LOOK, "pose"), "b", "does not match pose/outfit"),
    ((*LOOK, "outfit"), "ghost", "references unknown outfit 'ghost'"),
    ((*LOOK, "crop", "width"), 2500, "crop lies outside canvas"),
    ((*LOOK, "faceRect", "width"), 1000, "faceRect lies outside crop"),
    ((*LOOK, "headAnchor", "x"), 900, "headAnchor lies outside crop"),
    ((*LOOK, "stage", "offset", "x"), float("inf"), ""),
    ((*LOOK, "body"), ["A/missing"], "references unknown layer 'A/missing'"),
    ((*LOOK, "blush"), ["A/missing"], "references unknown layer 'A/missing'"),
    ((*LOOK, "defaultFace"), "99", "defaultFace '99' not in look faces"),
    ((*LOOK, "defaultFace"), "16", "defaultFace '16' must not be frameOnly"),
    ((*LOOK, "faces", "15"), {"layers": ["A/calm"], "eyesClosed": False}, "not found in top-level faces"),
    ((*LOOK, "faces", "16", "frameOnly"), 1, "frameOnly must be a boolean"),
    ((*LOOK, "faces", "14", "blink"), {"closed": "14"}, "has blink but eyesClosed is true"),
    ((*FACE, "blush"), ["A/missing"], "references unknown layer 'A/missing'"),
    ((*FACE, "blink", "closed"), "02", "closed partner '02' must have eyesClosed: true"),
    ((*FACE, "blink", "half"), "99", "partner '99' not in look faces"),
    ((*FACE, "blink", "closed"), "99", "blink closed partner '99' not in look faces"),
    ((*FACE, "mouth", "closed"), "99", "mouth closed partner '99' not in look faces"),
    ((*FACE, "mouth", "open"), "99", "mouth open partner '99' not in look faces"),
    ((*FACE, "mouth", "half"), "99", "mouth half partner '99' not in look faces"),
    ((*FACE, "combinedFrames"), {"bad_key": "16"}, "combinedFrames key 'bad_key' malformed"),
    ((*FACE, "combinedFrames"), {"open:open": "02"}, "has invalid phases"),
    ((*FACE, "combinedFrames"), {"half:open": "99"}, "target '99' not in look faces"),
]


@pytest.mark.parametrize("path,value,reason", V3_REFUSED, ids=lambda v: ".".join(v) if isinstance(v, tuple) else "")
def test_a_wrong_v3_index_is_refused_with_its_reason(root, path, value, reason):
    data = make_v3_pack(root)
    change(data, path, value)
    valid, message = _validate_v3(root, data)
    assert valid is False and message and reason in message


def test_v3_refuses_a_layer_of_another_canvas_and_a_missing_default_look(root):
    data = make_v3_pack(root)
    data["canvases"]["B"] = {"width": 2000, "height": 2700}
    data["layers"]["B/1"] = {**data["layers"]["A/body"], "canvas": "B", "file": "layers/B/1.webp"}
    data["looks"]["a/uniform"]["body"].append("B/1")
    assert "does not match pose canvas" in _validate_v3(root, data)[1]
    data = make_v3_pack(root)
    del data["looks"]["a/uniform"]
    assert "default look 'a/uniform' does not exist in looks" in _validate_v3(root, data)[1]
    assert _validate_v3(root, []) == (False, "layers.json must be a JSON object")


def test_layer_file_that_resolves_outside_its_canvas_is_refused(root, tmp_path, monkeypatch):
    data = make_v3_pack(root)
    target, outside, resolve = root / "layers" / "A" / "body.webp", tmp_path / "outside.webp", Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda self, *a, **kw: outside if self == target else resolve(self, *a, **kw))
    assert "escapes layer canvas folder" in _validate_v3(root, data)[1]

    def broken(self, *args, **kwargs):
        if self == target:
            raise OSError("unreadable link")
        return resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", broken)
    assert "path resolution failed" in _validate_v3(root, data)[1]


# --- v2 and v1 ---


def test_v2_pack_keeps_only_what_exists_on_disk(root):
    data = make_v2_pack(root, faceRect=(rect := {"x": 10, "y": 15, "width": 50, "height": 60}), crop=GEOMETRY["crop"])
    data["costumes"].update(empty={"name": "空", "sprites": {"01": {"file": "gone.png"}}}, bad="text")
    data["default_costume"] = "empty"
    data["faces"]["02"] = {"label": "无图"}
    data["headAnchor"] = {"x": 35, "y": 25}
    write_json(root / "expressions.json", data)
    loaded = load_portrait_manifest(root)
    assert loaded["default_costume"] == "uniform" and list(loaded["sprites"]) == ["uniform"]
    assert list(loaded["faces"]) == ["01"]
    assert loaded["expression_sets"] == {"gentle": [{"id": "01", "strength": 3}], "sad": []}
    [costume] = loaded["costumes"]
    assert (costume["faceRect"], costume["crop"]) == (rect, GEOMETRY["crop"])
    assert (costume["headAnchor"], costume["name"]) == ({"x": 35, "y": 25}, "旧校服")


@pytest.mark.parametrize("field,value", [
    ("faceRect", {"x": 80, "y": 80, "width": 50, "height": 50}),  # Outside the 100x100 picture.
    ("faceRect", {"x": -5, "y": 10, "width": 30, "height": 30}),
    ("faceRect", {"x": 10, "y": 10, "width": 0, "height": 30}),
    ("faceRect", {"x": "10", "y": 10, "width": 30, "height": 30}),
    ("faceRect", {"x": float("nan"), "y": 10, "width": 30, "height": 30}),
    ("headAnchor", {"x": 20}), ("headAnchor", "text"),
    ("crop", {"left": 0, "top": 0, "width": 100}), ("crop", {"left": 0, "top": "bad", "width": 100, "height": 100}),
])
def test_v2_pack_drops_a_wrong_face_window_but_keeps_the_art(root, field, value):
    make_v2_pack(root, **{field: value})
    loaded = load_portrait_manifest(root)
    assert loaded["enabled"] is True and field not in loaded["costumes"][0]


def test_v1_pack_offers_its_existing_images_for_every_emotion(root):
    make_v1_pack(root)
    (root / "casual" / "evil.svg").write_bytes(b"<svg/>")
    loaded = load_portrait_manifest(root)
    assert loaded["sprites"] == {"casual": {
        "gentle": {"file": "gentle.png", "description": "Calm"}, "happy": {"file": "happy.png"}}}
    assert loaded["costumes"] == [{"id": "casual", "name": "Casual", "icon": "C"}]
    assert loaded["faces"]["gentle"] == {"label": "Calm", "primary": "gentle", "parts": [], "blush": None}
    assert loaded["expression_sets"]["happy"][0]["id"] == "happy"
    assert loaded["expression_sets"]["sad"] == [{"id": "gentle", "strength": 1}]
    outside = root.parent / "outside"
    outside.mkdir()
    (outside / "gentle.png").write_bytes(png())
    make_v1_pack(root, costumes=[{"id": "../outside"}], sprites={"../outside": {"gentle": {"file": "gentle.png"}}})
    assert load_portrait_manifest(root) is None


@pytest.mark.parametrize("contents", [
    "{", "[]", '{"costumes": [1]}', '{"costumes": {"casual": {"sprites": []}}}',
    '{"costumes": {"casual": {"sprites": {"01": {"file": "gentle.png"}}}}, "faces": []}',
    '{"costumes": {"casual": {"sprites": {"01": {"file": "gentle.png"}}}}, "faces": {"01": {}}, "expression_sets": {}}',
])
def test_a_broken_v2_index_falls_back_to_v1(root, contents):
    make_v1_pack(root)
    (root / "expressions.json").write_text(contents, encoding="utf-8")
    assert set(load_portrait_manifest(root)["sprites"]["casual"]) == {"gentle", "happy"}
    make_v1_pack(root, sprites="bad")
    assert load_portrait_manifest(root) is None


# --- Cache, saved layer offsets, picture sizes ---


def test_cached_manifest_is_a_private_copy_and_sees_a_picture_replaced_in_place(root, monkeypatch):
    make_v2_pack(root)
    first = load_portrait_manifest(root)
    expected = copy.deepcopy(first)
    first["faces"].clear()
    first["expression_sets"]["gentle"].clear()
    loads = []
    real = pm._load_portrait_manifest_uncached
    monkeypatch.setattr(pm, "_load_portrait_manifest_uncached", lambda *a, **kw: loads.append(1) or real(*a, **kw))
    assert load_portrait_manifest(root) == expected and loads == []
    (root / "uniform" / "01.png").write_bytes(png(50, 50, b"new"))
    load_portrait_manifest(root)
    assert loads == [1]
    monkeypatch.setattr(os, "scandir", lambda path: (_ for _ in ()).throw(OSError("scan failed")))
    assert load_portrait_manifest(root)["enabled"] is True


def test_saved_offsets_move_layers_without_touching_layers_json(root):
    data = make_v3_pack(root)
    offsets = root / "layer_offsets.json"
    write_json(offsets, {"version": 1, "offsets": {"A/calm": {"dx": 7, "dy": -4}}})
    loaded = load_portrait_manifest(root)
    assert loaded["layer_offsets"] == {"A/calm": {"dx": 7, "dy": -4}}
    assert (loaded["layers"]["A/calm"]["rect"]["x"], loaded["layers"]["A/calm"]["rect"]["y"]) == (657, 946)
    assert loaded["layers"]["A/body"] == data["layers"]["A/body"]
    offsets.unlink()
    assert load_portrait_manifest(root)["layers"] == data["layers"]


@pytest.mark.parametrize("content", [
    "{not json", "[]", '{"version": 2, "offsets": {"A/calm": {"dx": 2, "dy": 1}}}', '{"version": 1, "offsets": []}',
    '{"version": 1, "offsets": {"A/calm": {"dx": 201, "dy": 0}}}', '{"version": 1, "offsets": {"A/calm": {"dx": 1.5}}}',
    '{"version": 1, "offsets": {"A/unknown": {"dx": 5, "dy": -5}}}',
])
def test_a_wrong_offsets_file_is_ignored_and_the_portrait_still_shows(root, content, caplog):
    data = make_v3_pack(root)
    (root / "layer_offsets.json").write_text(content, encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        loaded = load_portrait_manifest(root)
    assert loaded["layer_offsets"] == {} and loaded["layers"] == data["layers"]
    assert caplog.records


def _jpeg(width, height, marker=0xC0):
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\0\x01\x01\0\0\x01\0\x01\0\0"
    frame = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\0\x02\x11\0\x03\x11\0"
    return b"\xff\xd8" + app0 + bytes([0xFF, marker]) + struct.pack(">H", len(frame) + 2) + frame + b"\xff\xd9"


def _webp(kind, body):
    return b"RIFF\x16\0\0\0WEBP" + kind + b"\x0a\0\0\0" + body


@pytest.mark.parametrize("content,size", [
    (png(320, 480), (320, 480)),
    (png(0, 100), None),
    (png()[:18], None),
    (_webp(b"VP8 ", b"\0\0\0\x9d\x01\x2a" + struct.pack("<HH", 640, 960)), (640, 960)),
    (_webp(b"VP8L", b"\x2f" + struct.pack("<I", 511 | (1767 << 14)) + b"\0" * 5), (512, 1768)),
    (_webp(b"VP8X", b"\0" * 4 + (1919).to_bytes(3, "little") + (1079).to_bytes(3, "little") + b"\1"), (1920, 1080)),
    (_webp(b"JUNK", b"\0" * 20), None),
    (_jpeg(800, 600), (800, 600)),
    (_jpeg(400, 300, 0xC2), (400, 300)),
    (b"\xff\xd8\xff\xd9" + b"\0" * 16, None),
    (b"\xff\xd8\xff\xe0\0\x01" + b"\0" * 16, None),
    (b"\xff\xd8" + b"\0" * 18, None),
    (b"1234", None),
])
def test_picture_size_is_read_from_its_header(tmp_path, content, size):
    picture = tmp_path / "picture.bin"
    picture.write_bytes(content)
    assert pm._read_image_size(picture) == size
    assert pm._read_image_size(tmp_path / "missing.png") is None
