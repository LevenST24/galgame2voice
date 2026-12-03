"""Tests for P5 layered portraits (v3), validation, loader precedence, signed media, and acting menu."""

import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db
from galgame2voice.main import create_app
from galgame2voice.routers import characters as characters_router
from galgame2voice.security.media_urls import (
    compute_bucketed_expiry,
    generate_media_signature,
    sign_media_url,
)
from galgame2voice.services.chat_pipelines.acting_menu import build_acting_menu, sanitize_act
from galgame2voice.services.portrait_manifest import (
    _normalize_v3,
    _validate_v3,
    load_portrait_manifest,
)

TINY_WEBP = b"RIFF\x18\x00\x00\x00WEBPVP8L\x0c\x00\x00\x00/\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4"
    b"\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


@asynccontextmanager
async def _portrait_client(base_url="http://127.0.0.1:8080"):
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url=base_url) as client:
        yield client


def write_legacy_pack(root, *, version=2):
    (root / "uniform").mkdir(exist_ok=True)
    (root / "uniform" / "01.png").write_bytes(TINY_PNG)
    data = {
        "version": version,
        "default_costume": "uniform",
        "costumes": {"uniform": {
            "name": "旧校服",
            "crop": {"left": 0, "top": 0, "width": 1, "height": 1},
            "faceRect": {"x": 0, "y": 0, "width": 1, "height": 1},
            "headAnchor": {"x": 0, "y": 0},
            "sprites": {"01": {"file": "01.png", "width": 1, "height": 1}},
        }},
        "faces": {"01": {"label": "平常", "primary": "gentle"}},
        "expression_sets": {"gentle": [{"id": "01", "strength": 3}]},
    }
    if version == 1:
        data["sprites"] = {"uniform": {"gentle": {"file": "01.png"}}}
        data["costumes"] = [{"id": "uniform", "name": "旧校服"}]
    filename = "expressions.json" if version == 2 else "manifest.json"
    (root / filename).write_text(json.dumps(data), encoding="utf-8")


def test_r12_empty_emotion_pools_match_v2(tmp_path):
    root, data = make_valid_v3(tmp_path)
    write_legacy_pack(root)
    v2_path = root / "expressions.json"
    v2_data = json.loads(v2_path.read_text(encoding="utf-8"))
    for emotion in ("thinking", "sad"):
        v2_data["expression_sets"][emotion] = []
    v2_path.write_text(json.dumps(v2_data), encoding="utf-8")
    v2 = load_portrait_manifest(root)
    v3 = _normalize_v3(root, data)
    for emotion in ("thinking", "sad"):
        assert v3["expression_sets"][emotion] == v2["expression_sets"][emotion] == []
    # Only gentle gets a default when there are no matching candidates.
    for face in data["faces"].values():
        face["emotion"] = "happy"
        face["weights"] = {"happy": 3}
    assert _normalize_v3(root, data)["expression_sets"]["gentle"] == [{"id": "01", "strength": 1}]


R12_BAD_REFERENCES = [
    ("poses", "a", "canvas"), ("faces", "01", "emotion"),
    ("layers", "A/1278", "canvas"), ("looks", "a/uniform", "pose"),
    ("looks", "a/uniform", "outfit"), ("looks", "a/uniform", "defaultFace"),
    ("looks", "a/uniform", "body", 0), ("looks", "a/uniform", "blush", 0),
    ("looks", "a/uniform", "fx", "sweat", 0),
    ("looks", "a/uniform", "faces", "01", "layers", 0),
    ("looks", "a/uniform", "faces", "01", "blink", "closed"),
    ("looks", "a/uniform", "faces", "01", "blink", "half"),
    ("looks", "a/uniform", "faces", "01", "mouth", "closed"),
    ("looks", "a/uniform", "faces", "01", "mouth", "open"),
    ("looks", "a/uniform", "faces", "01", "mouth", "half"),
    ("looks", "a/uniform", "faces", "01", "combinedFrames", "closed:open"),
]
R12_BAD_VALUES = [(path, value) for path in R12_BAD_REFERENCES for value in ([], {}, None, True)]
R12_BAD_VALUES += [
    (("looks", "a/uniform", "faces", "14"), value) for value in ([], None, True)
]
R12_BAD_VALUES += [
    (path, value)
    for path in (("faces", "01", "weights", "gentle"),
                 ("looks", "a/uniform", "stage", "offset", "x"),
                 ("looks", "a/uniform", "stage", "offset", "y"))
    for value in (float("nan"), float("inf"), -float("inf"), True, "1", [], {})
]


@pytest.mark.parametrize("legacy_version", [1, 2])
@pytest.mark.parametrize("path,value", R12_BAD_VALUES)
def test_r12_malformed_v3_falls_back_cleanly(tmp_path, path, value, legacy_version):
    root, data = make_valid_v3(tmp_path)
    data["looks"]["a/uniform"]["stage"] = {"scale": 1, "offset": {"x": 0, "y": 0}}
    target = data
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    valid, reason = _validate_v3(root, data)
    assert valid is False and reason
    write_legacy_pack(root, version=legacy_version)
    expected = load_portrait_manifest(root)
    (root / "layers.json").write_text(json.dumps(data), encoding="utf-8")
    assert load_portrait_manifest(root) == expected


@pytest.mark.parametrize("face_override", [False, True])
@pytest.mark.parametrize("act,current_pose,expected", [
    ({"pose": "b", "blush": True}, None, {"pose": "b", "blush": True}),
    ({"blush": True}, "b", {"blush": True}),
    ({"pose": "invalid", "blush": True}, "b", {"blush": True}),
    ({"pose": "a", "blush": True}, "b", {"pose": "a"}),
    ({"blush": True}, None, {}),
    ({"blush": False}, "a", {"blush": False}),
])
def test_r12_blush_uses_effective_pose(tmp_path, face_override, act, current_pose, expected):
    root, data = make_valid_v3(tmp_path)
    data["looks"]["a/uniform"].pop("blush")
    blushing_look = data["looks"]["b/uniform"]
    if face_override:
        blushing_look["faces"]["20"]["blush"] = ["A/1490"]
    else:
        blushing_look["blush"] = ["A/1490"]
    menu = build_acting_menu(_normalize_v3(root, data), "uniform")
    assert menu["blush"] is True
    assert sanitize_act(act, menu, line_index=0, character="R12", current_pose=current_pose) == expected
    # Blush layers in another outfit never enable this one.
    assert build_acting_menu(_normalize_v3(root, data), "casual")["blush"] is False


@pytest.mark.parametrize("file", ["layers/B/1278.webp", "1278.webp", "layers/A/sub/1278.png", "layers/A/bad name.png", "layers/A/1278.PNG"])
def test_v3_layer_file_must_match_canvas_and_filename(tmp_path, file):
    root, data = make_valid_v3(tmp_path)
    data["layers"]["A/1278"]["file"] = file
    assert _validate_v3(root, data)[0] is False


@pytest.mark.parametrize("canvas", ["", "A/B", "A\\B", "画布", "A" * 33, "A.B"])
def test_v3_canvas_id_must_be_route_segment(tmp_path, canvas):
    root, data = make_valid_v3(tmp_path)
    data["canvases"][canvas] = {"width": 1, "height": 1}
    assert _validate_v3(root, data)[0] is False


@pytest.mark.parametrize("version", [1, 2])
def test_v3_attaches_normalized_legacy_with_own_geometry(tmp_path, version):
    root, data = make_valid_v3(tmp_path)
    (root / "layers.json").write_text(json.dumps(data), encoding="utf-8")
    write_legacy_pack(root, version=version)
    if version == 1:
        (root / "expressions.json").write_text("{}", encoding="utf-8")
    loaded = load_portrait_manifest(root)
    assert loaded["version"] == 3
    assert loaded["sprites"] == {}
    assert loaded["layers"]
    assert loaded["legacy"]["sprites"]["uniform"]
    if version == 2:
        assert loaded["legacy"]["costumes"][0]["crop"]["width"] == 1


def test_v3_only_has_no_legacy(tmp_path):
    root, data = make_valid_v3(tmp_path)
    (root / "layers.json").write_text(json.dumps(data), encoding="utf-8")
    loaded = load_portrait_manifest(root)
    assert loaded["sprites"] == {}
    assert "legacy" not in loaded


def test_v3_menu_intersects_labels_and_preserves_per_look_choices(tmp_path):
    root, data = make_valid_v3(tmp_path)
    data["looks"]["b/uniform"]["faces"]["01"] = {"layers": ["A/1511"], "eyesClosed": False}
    data["looks"]["b/uniform"]["faces"]["14"] = {"layers": ["A/1531"], "eyesClosed": True}
    menu = build_acting_menu(_normalize_v3(root, data), "uniform")
    assert menu["faces"] == ["平常", "闭眼"]
    assert menu["pose_names"] == {"a": "站姿1", "b": "站姿2"}
    assert menu["look_faces"]["a"] == ["平常", "微笑", "闭眼", "半闭"]
    assert menu["look_faces"]["b"] == ["惊讶", "平常", "闭眼"]
    assert menu["face_ids"]["微笑"] == ["02"]
    assert sanitize_act({"face": "微笑"}, menu, line_index=0, character="测试", current_pose="a") == {"face": "微笑"}


@pytest.mark.asyncio
@pytest.mark.parametrize("signed", [True, False])
async def test_layer_route_strict_paths_and_auth(setup_v3_character_db, v3_character_pack, monkeypatch, signed):
    profile = setup_v3_character_db
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
    token = "synthetic_p5_console_token"
    async with get_db() as conn:
        await conn.execute(
            "INSERT INTO settings (id, console_token) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET console_token = excluded.console_token", (token,),
        )
        await conn.commit()
    headers = {} if signed else {"Authorization": f"Bearer {token}"}
    base = (f"/api/media/portrait/{profile.id}/layers" if signed else
            f"/api/characters/{profile.id}/portrait/layers")
    path = f"{base}/A/1278.webp"
    url = sign_media_url(path) if signed else path
    async with _portrait_client("http://test") as client:
        if not signed:
            assert (await client.get(path)).status_code == 401
        good = await client.get(url, headers=headers)
        assert good.status_code == 200
        assert good.content == TINY_WEBP
        if signed:
            assert (await client.get(url.replace("/A/", "/B/"))).status_code == 403
            assert (await client.get(url.replace("1278.webp", "1301.webp"))).status_code == 403
            assert (await client.get(url + "&v=tampered")).status_code == 403
            expired = int(time.time()) - 1
            sig = generate_media_signature(path, expired, "")
            assert (await client.get(f"{path}?exp={expired}&sig={sig}")).status_code == 403
            assert (await client.get(path)).status_code == 403
            for exp in ("invalid", ""):
                assert (await client.get(f"{path}?exp={exp}&sig={'0' * 64}")).status_code == 403
        # Existing outside files must still be inaccessible under a layer URL.
        (v3_character_pack.portrait_dir / "outside.webp").write_bytes(b"PRIVATE")
        for tail in ("B/1278.webp", "A/outside.webp", "A/1278.jpg", "A/bad name.png", "A/1278.PNG",
                     "A%2fB/1278.webp", "A/..%2foutside.webp", "A/%2e%2e%5coutside.webp",
                     "A/%252e%252e%252foutside.webp", "A%252fB/1278.webp", "A.B/1278.webp", "A/one..png"):
            target = f"{base}/{tail}"
            bad = await client.get(sign_media_url(target) if signed else target, headers=headers)
            assert bad.status_code in (400, 404), (target, bad.status_code)
            assert b"PRIVATE" not in bad.content


@pytest.mark.asyncio
@pytest.mark.parametrize("signed", [True, False])
async def test_layer_route_rejects_resolved_file_outside_canvas(setup_v3_character_db, v3_character_pack, monkeypatch, signed):
    target = v3_character_pack.portrait_dir / "layers" / "A" / "1278.webp"
    outside = v3_character_pack.portrait_dir / "layers" / "B" / "1278.webp"
    outside.parent.mkdir()
    outside.write_bytes(b"PRIVATE")
    original_resolve = Path.resolve

    def resolve(path, *args, **kwargs):
        return outside if path == target else original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    profile = setup_v3_character_db
    path = (f"/api/media/portrait/{profile.id}/layers/A/1278.webp" if signed else
            f"/api/characters/{profile.id}/portrait/layers/A/1278.webp")
    async with _portrait_client() as client:
        result = await client.get(sign_media_url(path) if signed else path)
    assert result.status_code == 404
    assert b"PRIVATE" not in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("signed", [True, False])
async def test_manifest_layer_and_legacy_urls_load(setup_v3_character_db, v3_character_pack, monkeypatch, signed):
    write_legacy_pack(v3_character_pack.portrait_dir)
    if not signed:
        monkeypatch.setattr(characters_router, "get_media_signing_key", lambda: None)
    profile = setup_v3_character_db
    async with _portrait_client() as client:
        payload = (await client.get(f"/api/characters/{profile.id}/portrait")).json()
        assert payload["version"] == 3
        assert payload["sprites"] == {}
        layer_url = payload["layers"]["A/1278"]["file"]
        legacy_url = payload["legacy"]["sprites"]["uniform"]["01"]["file"]
        prefix = f"/api/media/portrait/{profile.id}/" if signed else f"/api/characters/{profile.id}/portrait/"
        assert layer_url.startswith(prefix + "layers/A/1278.webp?")
        assert "v=" in layer_url and "v=" in legacy_url
        info = (v3_character_pack.portrait_dir / "layers" / "A" / "1278.webp").stat()
        assert f"v={info.st_mtime_ns:x}-{info.st_size:x}" in layer_url
        assert ("sig=" in layer_url) is signed
        assert ("sig=" in legacy_url) is signed
        assert (await client.get(layer_url)).content == TINY_WEBP
        assert (await client.get(legacy_url)).content == TINY_PNG


def _v3_look(pose, outfit, default_face, faces, body=("A/1278",), **extra):
    return {
        "pose": pose,
        "outfit": outfit,
        "crop": {"left": 540, "top": 865, "width": 792, "height": 1623},
        "faceRect": {"x": 175, "y": 0, "width": 362, "height": 325},
        "headAnchor": {"x": 356, "y": 2},
        "body": list(body),
        "defaultFace": default_face,
        "faces": faces,
        **extra,
    }


def _v3_layer(fid, x, y, width, height, z, opacity=1):
    return {
        "canvas": "A",
        "file": f"layers/A/{fid}.webp",
        "rect": {"x": x, "y": y, "width": width, "height": height},
        "z": z,
        "opacity": opacity,
    }


def make_valid_v3(tmp_path: Path) -> tuple[Path, dict]:
    portrait_dir = tmp_path / "portrait"
    portrait_dir.mkdir(parents=True, exist_ok=True)
    layers_dir = portrait_dir / "layers" / "A"
    layers_dir.mkdir(parents=True, exist_ok=True)

    for fname in (
        "1278.webp", "1301.webp", "1490.webp", "1511.webp", "1402.webp",
        "1512.webp", "1531.webp", "1533.webp", "1600.webp",
    ):
        (layers_dir / fname).write_bytes(TINY_WEBP)

    data = {
        "version": 3,
        "defaultOutfit": "uniform",
        "defaultPose": "a",
        "canvases": {"A": {"width": 1875, "height": 2656}},
        "outfits": {
            "uniform": {"name": "校服", "icon": "🎒"},
            "casual": {"name": "便服", "icon": "👗"},
        },
        "poses": {
            "a": {"name": "站姿1", "canvas": "A"},
            "b": {"name": "站姿2", "canvas": "A"},
        },
        "faces": {
            "01": {"label": "平常", "jp": "1通常１", "emotion": "gentle", "weights": {"gentle": 3}},
            "02": {"label": "微笑", "jp": "2笑顔", "emotion": "happy", "weights": {"happy": 3}},
            "14": {"label": "闭眼", "jp": "14目閉じ", "emotion": "gentle", "weights": {"gentle": 3}},
            "16": {"label": "半闭", "jp": "16半目", "emotion": "gentle", "weights": {"gentle": 3}},
            "20": {"label": "惊讶", "jp": "20驚き", "emotion": "surprised", "weights": {"surprised": 3}},
        },
        "looks": {
            "a/uniform": _v3_look(
                "a", "uniform", "01",
                {
                    "01": {
                        "layers": ["A/1511", "A/1402"],
                        "eyesClosed": False,
                        "blink": {"half": "16", "closed": "14"},
                        "mouth": {"closed": "01", "open": "02"},
                        "combinedFrames": {"half:open": "16", "closed:open": "14"},
                    },
                    "02": {"layers": ["A/1512", "A/1402"], "eyesClosed": False},
                    "14": {"layers": ["A/1531", "A/1402"], "eyesClosed": True},
                    "16": {"layers": ["A/1533", "A/1402"], "eyesClosed": False},
                },
                body=("A/1278", "A/1301"),
                blush=["A/1490"],
                fx={"sweat": ["A/1600"]},
            ),
            "b/uniform": _v3_look("b", "uniform", "20", {"20": {"layers": ["A/1511"], "eyesClosed": False}}),
            "a/casual": _v3_look("a", "casual", "01", {"01": {"layers": ["A/1511"], "eyesClosed": False}}),
        },
        "layers": {
            "A/1278": _v3_layer("1278", 600, 900, 700, 1500, 0),
            "A/1301": _v3_layer("1301", 600, 900, 700, 1500, 1),
            "A/1490": _v3_layer("1490", 650, 950, 200, 100, 20, 0.8),
            "A/1511": _v3_layer("1511", 650, 950, 300, 200, 10),
            "A/1402": _v3_layer("1402", 650, 900, 320, 220, 15),
            "A/1512": _v3_layer("1512", 650, 950, 300, 200, 10),
            "A/1531": _v3_layer("1531", 650, 950, 300, 200, 10),
            "A/1533": _v3_layer("1533", 650, 950, 300, 200, 10),
            "A/1600": _v3_layer("1600", 650, 920, 80, 80, 25),
        },
    }
    return portrait_dir, data


# ===========================================================================
# 1. Validation Rules
# ===========================================================================


def _v3_set(path, value):
    def apply(data):
        target = data
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
    return apply


def _mismatch_look_key(data):
    data["looks"]["mismatched/uniform"] = data["looks"].pop("a/uniform")


def _look_layer_other_canvas(data):
    data["canvases"]["B"] = {"width": 1000, "height": 1000}
    data["layers"]["B/1"] = {"canvas": "B", "file": "layers/B/1.webp", "rect": {"x": 0, "y": 0, "width": 100, "height": 100}, "z": 0, "opacity": 1}
    data["looks"]["a/uniform"]["body"].append("B/1")


_V3_REJECTS = [
    pytest.param(_v3_set(("version",), 2), "version must be 3", id="test_version_must_be_3"),
    pytest.param(_v3_set(("canvases", "A", "width"), -100), "width and height must be positive integers", id="test_canvas_dimensions_must_be_positive_ints"),
    pytest.param(_v3_set(("poses", "a", "canvas"), "UNKNOWN"), "unknown canvas", id="test_pose_references_unknown_canvas"),
    pytest.param(_v3_set(("layers", "A/1278", "rect", "x"), 2000), "lies outside canvas", id="test_layer_rect_must_lie_inside_canvas"),
    pytest.param(_v3_set(("layers", "A/1278", "file"), "layers/A/1278.jpg"), "must end in .webp or .png", id="test_layer_file_must_end_in_webp_or_png"),
    pytest.param(_v3_set(("layers", "A/1278", "file"), "../secret.webp"), "is not a safe relative path", id="test_layer_file_rejects_path_traversal"),
    pytest.param(_v3_set(("layers", "A/1278", "file"), r"layers\A\1278.webp"), "is not a safe relative path", id="test_layer_file_rejects_backslash"),
    pytest.param(_v3_set(("looks", "a/uniform", "crop", "width"), 2500), "crop lies outside canvas", id="test_crop_must_lie_inside_canvas"),
    pytest.param(_v3_set(("looks", "a/uniform", "faceRect", "width"), 1000), "faceRect lies outside crop", id="test_face_rect_must_lie_inside_crop"),
    pytest.param(_v3_set(("looks", "a/uniform", "headAnchor", "x"), 900), "headAnchor lies outside crop", id="test_head_anchor_must_lie_inside_crop"),
    pytest.param(_mismatch_look_key, "does not match pose/outfit", id="test_look_key_must_match_pose_and_outfit"),
    pytest.param(_look_layer_other_canvas, "does not match pose canvas", id="test_look_layer_must_match_pose_canvas"),
    pytest.param(_v3_set(("defaultPose",), "nonexistent"), "not found in poses", id="test_default_look_must_exist"),
    pytest.param(_v3_set(("looks", "a/uniform", "defaultFace"), "99"), "defaultFace '99' not in look faces", id="test_look_default_face_must_be_in_faces"),
    pytest.param(_v3_set(("outfits", "unused"), {"name": "未用"}), "outfit 'unused' is not used by any look", id="test_every_outfit_must_be_used"),
    pytest.param(_v3_set(("poses", "unused"), {"name": "未用", "canvas": "A"}), "pose 'unused' is not used by any look", id="test_every_pose_must_be_used"),
    pytest.param(_v3_set(("looks", "a/uniform", "faces", "14", "blink"), {"closed": "14"}), "has blink but eyesClosed is true", id="test_blink_requires_eyes_closed_false"),
    pytest.param(_v3_set(("looks", "a/uniform", "faces", "01", "blink", "closed"), "02"), "closed partner '02' must have eyesClosed: true", id="test_blink_closed_partner_must_have_eyes_closed_true"),
    pytest.param(_v3_set(("looks", "a/uniform", "faces", "01", "blink", "half"), "99"), "partner '99' not in look faces", id="test_blink_partner_must_be_in_look_faces"),
    pytest.param(_v3_set(("looks", "a/uniform", "faces", "01", "mouth", "open"), "99"), "mouth open partner '99' not in look faces", id="test_mouth_partner_must_be_in_look_faces"),
    pytest.param(_v3_set(("looks", "a/uniform", "faces", "01", "combinedFrames"), {"bad_key": "16"}), "combinedFrames key 'bad_key' malformed", id="test_combined_frames_key_must_be_valid"),
    pytest.param(_v3_set(("looks", "a/uniform", "faces", "01", "combinedFrames"), {"half:open": "99"}), "target '99' not in look faces", id="test_combined_frames_target_must_be_in_look_faces"),
]


class TestV3Validation:
    def test_valid_manifest_passes(self, tmp_path):
        root, data = make_valid_v3(tmp_path)
        valid, reason = _validate_v3(root, data)
        assert valid is True
        assert reason == ""

    @pytest.mark.parametrize("mutate,fragment", _V3_REJECTS)
    def test_v3_validation_rejects(self, tmp_path, mutate, fragment):
        root, data = make_valid_v3(tmp_path)
        mutate(data)
        valid, reason = _validate_v3(root, data)
        assert valid is False
        assert fragment in reason


# ===========================================================================
# 2. Precedence and Fallback
# ===========================================================================


class TestPrecedenceAndFallback:

    def test_invalid_v3_falls_back_to_v2(self, tmp_path, caplog):
        root, v3_data = make_valid_v3(tmp_path)
        v3_data["version"] = 999  # Invalid!
        (root / "layers.json").write_text(json.dumps(v3_data), encoding="utf-8")

        # Write valid v2
        (root / "uniform").mkdir(parents=True, exist_ok=True)
        (root / "uniform" / "01.png").write_bytes(TINY_PNG)
        v2_data = {
            "version": 2,
            "default_costume": "uniform",
            "costumes": {
                "uniform": {
                    "id": "uniform",
                    "name": "校服",
                    "sprites": {"01": {"file": "01.png", "width": 1, "height": 1}},
                }
            },
            "faces": {"01": {"label": "平常", "primary": "gentle"}},
            "expression_sets": {"gentle": [{"id": "01", "strength": 3}]},
        }
        (root / "expressions.json").write_text(json.dumps(v2_data), encoding="utf-8")

        with caplog.at_level(logging.WARNING):
            loaded = load_portrait_manifest(root)
        assert loaded is not None
        assert "01" in loaded["sprites"]["uniform"]
        assert "layers" not in loaded
        assert "Invalid layers.json" in caplog.text


# ===========================================================================
# 3. Normalized Payload Shape
# ===========================================================================


class TestNormalizedPayloadShape:
    def test_normalized_v3_keeps_v2_keys(self, tmp_path):
        root, data = make_valid_v3(tmp_path)
        normalized = _normalize_v3(root, data)

        assert normalized["enabled"] is True
        assert normalized["version"] == 3
        assert normalized["default_costume"] == "uniform"
        assert normalized["defaultOutfit"] == "uniform"
        assert normalized["default_pose"] == "a"
        assert normalized["defaultPose"] == "a"

        # Costumes list with geometry
        assert isinstance(normalized["costumes"], list)
        assert len(normalized["costumes"]) == 2
        c0 = next(c for c in normalized["costumes"] if c["id"] == "uniform")
        assert c0["name"] == "校服"
        assert c0["crop"] == {"left": 540, "top": 865, "width": 792, "height": 1623}
        assert c0["faceRect"] == {"x": 175, "y": 0, "width": 362, "height": 325}
        assert c0["headAnchor"] == {"x": 356, "y": 2}

        # Faces metadata
        assert "faces" in normalized
        assert "01" in normalized["faces"]
        f01 = normalized["faces"]["01"]
        assert f01["label"] == "平常"
        assert f01["primary"] == "gentle"
        assert f01["weights"] == {"gentle": 3}

        # Expression sets per chat emotion
        assert "expression_sets" in normalized
        assert "gentle" in normalized["expression_sets"]
        assert any(item["id"] == "01" for item in normalized["expression_sets"]["gentle"])

        # Layered v3 data present
        assert "canvases" in normalized
        assert "poses" in normalized
        assert "looks" in normalized
        assert "layers" in normalized
        assert "outfits" in normalized


# ===========================================================================
# 4. Signed Layer URLs and Path Safety
# ===========================================================================


@pytest.fixture
def v3_character_pack(tmp_path, monkeypatch):
    root, data = make_valid_v3(tmp_path)
    pkg_dir = tmp_path / "characters" / "V3Heroine"
    pkg_dir.mkdir(parents=True)
    manifest = {"id": "v3heroine", "name": "V3Heroine"}
    (pkg_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (pkg_dir / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")

    import shutil
    shutil.copytree(root, pkg_dir / "portrait")
    (pkg_dir / "portrait" / "layers.json").write_text(json.dumps(data), encoding="utf-8")

    pkg_obj = SimpleNamespace(folder=pkg_dir, manifest=SimpleNamespace(id="v3heroine", name="V3Heroine"))
    monkeypatch.setattr(
        characters_router,
        "get_character_manager",
        lambda: SimpleNamespace(
            get_character=lambda name: pkg_obj if name in ("V3Heroine", "v3heroine") else None,
            discover_characters=lambda: [pkg_obj],
            sync_with_db=lambda conn: 1,
        ),
    )
    return SimpleNamespace(pkg_dir=pkg_dir, portrait_dir=pkg_dir / "portrait", pkg_obj=pkg_obj)


@pytest.fixture
async def setup_v3_character_db(isolate_test_database, v3_character_pack):
    async with get_db(isolate_test_database) as db_conn:
        profile = await crud.create_voice_profile(
            db_conn,
            VoiceProfileCreate(
                name="V3Heroine",
                gpt_weights_path="v3.ckpt",
                sovits_weights_path="v3.pth",
                ref_audio_path="v3.wav",
                prompt_text="こんにちは",
                prompt_lang="ja",
                text_lang="ja",
            ),
        )
    return profile


class TestSignedLayerUrlsAndPathSafety:
    @pytest.mark.asyncio
    async def test_manifest_rewrites_signed_layer_urls(self, setup_v3_character_db):
        profile = setup_v3_character_db
        async with _portrait_client() as client:
            resp = await client.get(f"/api/characters/{profile.id}/portrait")
            assert resp.status_code == 200
            data = resp.json()
            assert data["enabled"] is True
            assert data["version"] == 3

            layer = data["layers"]["A/1278"]
            assert layer["file"].startswith(f"/api/media/portrait/{profile.id}/layers/A/1278.webp?")
            assert "sig=" in layer["file"]
            assert "exp=" in layer["file"]

            # Load the image through the signed URL
            img_resp = await client.get(layer["file"])
            assert img_resp.status_code == 200
            assert img_resp.content == TINY_WEBP
            assert "max-age" in img_resp.headers.get("Cache-Control", "")


    @pytest.mark.asyncio
    async def test_path_traversal_on_layer_endpoint_rejected(self, setup_v3_character_db):
        profile = setup_v3_character_db
        async with _portrait_client() as client:
            base = f"/api/media/portrait/{profile.id}"
            exp = compute_bucketed_expiry()

            for target in (
                f"{base}/layers/../../secret.txt",
                f"{base}/layers/..%2F..%2Fsecret.txt",
                f"{base}/layers/A/../../../secret.txt",
                f"{base}/layers/A/secret.txt",
            ):
                sig = generate_media_signature(target, exp, v="")
                url = f"{target}?exp={exp}&sig={sig}"
                resp = await client.get(url)
                assert resp.status_code in (400, 404)
                assert b"TOP_SECRET" not in resp.content


# ===========================================================================
# 5. Acting Menu for v3 Packs
# ===========================================================================


@pytest.fixture
def frame_only_pack(tmp_path):
    root, data = make_valid_v3(tmp_path)
    for fid in ("02", "14", "16"):
        data["looks"]["a/uniform"]["faces"][fid]["frameOnly"] = True
    return root, data


class TestFrameOnly:
    @pytest.mark.parametrize("with_metadata", [True, False])
    def test_load_preserves_partners_but_excludes_metadata_and_pools(self, frame_only_pack, with_metadata):
        root, data = frame_only_pack
        if not with_metadata:
            for fid in ("02", "14", "16"):
                del data["faces"][fid]
        assert _validate_v3(root, data) == (True, "")
        (root / "layers.json").write_text(json.dumps(data), encoding="utf-8")
        payload = load_portrait_manifest(root)
        assert payload["version"] == 3
        assert set(payload["faces"]) == {"01", "20"}
        assert all(entry["id"] not in {"02", "14", "16"}
                   for pool in payload["expression_sets"].values() for entry in pool)
        assert payload["looks"]["a/uniform"] == data["looks"]["a/uniform"]

    @pytest.mark.parametrize("normalized", [True, False])
    def test_menu_and_sanitize_exclude_partner_ids_and_labels(self, frame_only_pack, normalized):
        root, data = frame_only_pack
        # Exercise the menu with metadata still present, as well as the loader's payload.
        payload = _normalize_v3(root, data) if normalized else data
        menu = build_acting_menu(payload, "uniform")
        assert menu["look_faces"]["a"] == ["平常"]
        for fid in ("02", "14", "16"):
            label = data["faces"][fid]["label"]
            assert label not in menu["faces"]
            assert label not in menu["face_ids"]
            assert all(fid not in ids for ids in menu["face_ids"].values())
            for requested in (fid, label):
                assert sanitize_act({"pose": "a", "face": requested}, menu,
                                    line_index=0, character="fixture") == {"pose": "a"}

    @pytest.mark.parametrize("value", [None, 0, 1, "true", [], {}])
    def test_flag_must_be_boolean(self, frame_only_pack, value):
        root, data = frame_only_pack
        data["looks"]["a/uniform"]["faces"]["14"]["frameOnly"] = value
        valid, reason = _validate_v3(root, data)
        assert not valid
        assert "frameOnly must be a boolean" in reason

    def test_default_must_be_selectable(self, frame_only_pack):
        root, data = frame_only_pack
        data["looks"]["a/uniform"]["defaultFace"] = "14"
        valid, reason = _validate_v3(root, data)
        assert not valid
        assert "defaultFace '14' must not be frameOnly" in reason

    @pytest.mark.parametrize("field", ["blink", "mouth", "combinedFrames", None, "self", "extra"])
    def test_unreferenced_frames_warn_without_rejecting(self, frame_only_pack, caplog, field):
        root, data = frame_only_pack
        look = data["looks"]["a/uniform"]
        look["faces"]["orphan"] = {"layers": ["A/1531"], "eyesClosed": True, "frameOnly": True}
        if field == "blink":
            look["faces"]["01"]["blink"]["closed"] = "orphan"
        elif field == "mouth":
            look["faces"]["01"]["mouth"]["open"] = "orphan"
        elif field == "combinedFrames":
            look["faces"]["01"]["combinedFrames"]["closed:open"] = "orphan"
        elif field == "self":
            look["faces"]["orphan"]["mouth"] = {"closed": "orphan", "open": "orphan"}
        elif field == "extra":
            look["faces"]["01"]["blink"]["extra"] = {"unreviewed": "orphan"}
        with caplog.at_level(logging.WARNING):
            assert _validate_v3(root, data) == (True, "")
        assert ("frameOnly face 'orphan' is not referenced" in caplog.text) == (field in (None, "self", "extra"))

    def test_flag_is_scoped_to_look_and_false_keeps_expression(self, frame_only_pack):
        root, data = frame_only_pack
        other = data["looks"]["b/uniform"]
        other["faces"]["14"] = {"layers": ["A/1531"], "eyesClosed": True, "frameOnly": False}
        assert _validate_v3(root, data) == (True, "")
        payload = _normalize_v3(root, data)
        assert "14" in payload["faces"]
        assert any(e["id"] == "14" for e in payload["expression_sets"]["gentle"])
        menu = build_acting_menu(payload, "uniform")
        assert "闭眼" not in menu["look_faces"]["a"]
        assert "闭眼" in menu["look_faces"]["b"]
        assert sanitize_act({"pose": "b", "face": "闭眼"}, menu,
                            line_index=0, character="fixture") == {"pose": "b", "face": "闭眼"}


class TestActingMenuV3:
    def test_acting_menu_poses_and_faces_for_outfit(self, tmp_path):
        root, data = make_valid_v3(tmp_path)
        normalized = _normalize_v3(root, data)

        # 1. Outfit 'uniform' has looks for poses 'a' and 'b'
        menu_uniform = build_acting_menu(normalized, "uniform")
        assert menu_uniform["outfit"] == "uniform"
        assert menu_uniform["poses"] == ["a", "b"]
        # Default look for uniform is 'a/uniform'
        assert menu_uniform["faces"] == []  # No label is available in both looks.
        assert menu_uniform["blush"] is True

        # 2. Outfit 'casual' has look only for pose 'a'
        menu_casual = build_acting_menu(normalized, "casual")
        assert menu_casual["outfit"] == "casual"
        assert menu_casual["poses"] == ["a"]
        assert menu_casual["faces"] == ["平常"]
        assert menu_casual["blush"] is False

    def test_sanitize_act_validates_pose_first_then_face_against_look(self, tmp_path):
        root, data = make_valid_v3(tmp_path)
        normalized = _normalize_v3(root, data)
        menu = build_acting_menu(normalized, "uniform")

        # Pose 'b' has face '惊讶', which is NOT in pose 'a'
        act_b = {"pose": "b", "face": "惊讶"}
        clean_b = sanitize_act(act_b, menu, line_index=0, character="测试")
        assert clean_b == {"pose": "b", "face": "惊讶"}

        # Pose 'a' does NOT have face '惊讶'
        act_a_bad_face = {"pose": "a", "face": "惊讶"}
        clean_a = sanitize_act(act_a_bad_face, menu, line_index=1, character="测试")
        assert clean_a == {"pose": "a"}  # '惊讶' dropped for pose 'a'

        # Invalid pose dropped, effective look falls back to current_pose / default_pose
        act_bad_pose = {"pose": "c", "face": "平常"}
        clean_bad = sanitize_act(act_bad_pose, menu, line_index=2, character="测试", current_pose="a")
        assert clean_bad == {"face": "平常"}  # pose 'c' dropped, face '平常' valid for pose 'a'

        # Invalid pose dropped, face from pose 'b' evaluated against pose 'a' is dropped
        act_bad_both = {"pose": "c", "face": "惊讶"}
        clean_bad_both = sanitize_act(act_bad_both, menu, line_index=3, character="测试", current_pose="a")
        assert clean_bad_both == {}

    def test_v1_and_v2_acting_menu_poses_stays_empty(self):
        v2_payload = {
            "version": 2,
            "default_costume": "uniform",
            "costumes": [{"id": "uniform"}],
            "sprites": {"uniform": {"01": {"file": "01.png"}}},
            "faces": {"01": {"label": "平常"}},
        }
        menu = build_acting_menu(v2_payload)
        assert menu["poses"] == []
        assert sanitize_act({"pose": "a", "face": "平常"}, menu, line_index=0, character="测试") == {"face": "平常"}


class TestMissingLayerFiles:
    """A layer file missing on disk drops what needs it, as whole-image packs drop a missing sprite."""

    @staticmethod
    def _write(root, data):
        (root / "layers.json").write_text(json.dumps(data), encoding="utf-8")

    def test_face_with_missing_layer_is_dropped_and_another_face_serves_its_emotion(self, tmp_path, caplog):
        root, data = make_valid_v3(tmp_path)
        data["faces"]["03"] = {"label": "开心", "emotion": "happy", "weights": {"happy": 2}}
        data["looks"]["a/uniform"]["faces"]["03"] = {"layers": ["A/1511", "A/1490"], "eyesClosed": False}
        self._write(root, data)
        (root / "layers" / "A" / "1512.webp").unlink()  # face 02 (微笑), also 01's mouth.open partner

        with caplog.at_level(logging.WARNING):
            payload = load_portrait_manifest(root)

        assert payload["version"] == 3
        faces = payload["looks"]["a/uniform"]["faces"]
        assert "02" not in faces
        assert "mouth" not in faces["01"]  # 01 stays, without lip sync
        assert faces["01"]["blink"] == {"half": "16", "closed": "14"}
        assert "02" not in payload["faces"]
        assert [e["id"] for e in payload["expression_sets"]["happy"]] == ["03"]
        menu = build_acting_menu(payload, "uniform")
        assert "微笑" not in menu["look_faces"]["a"]
        assert "开心" in menu["look_faces"]["a"]
        assert "layers/A/1512.webp" in caplog.text

    def test_missing_blink_partner_keeps_base_face_without_blink(self, tmp_path):
        root, data = make_valid_v3(tmp_path)
        self._write(root, data)
        (root / "layers" / "A" / "1531.webp").unlink()  # face 14, 01's blink.closed partner

        payload = load_portrait_manifest(root)

        look = payload["looks"]["a/uniform"]
        assert "14" not in look["faces"]
        assert look["defaultFace"] == "01"
        assert "blink" not in look["faces"]["01"]
        assert look["faces"]["01"]["combinedFrames"] == {"half:open": "16"}
        assert look["faces"]["01"]["mouth"] == {"closed": "01", "open": "02"}
        assert "01" in payload["faces"] and "14" not in payload["faces"]
        # The input manifest is not changed.
        assert "14" in data["looks"]["a/uniform"]["faces"]

    def test_missing_body_layer_drops_the_look(self, tmp_path):
        root, data = make_valid_v3(tmp_path)
        self._write(root, data)
        (root / "layers" / "A" / "1301.webp").unlink()  # body of a/uniform only

        payload = load_portrait_manifest(root)

        assert set(payload["looks"]) == {"b/uniform", "a/casual"}
        assert payload["defaultOutfit"] == "uniform"
        assert payload["defaultPose"] == "b"
        assert payload["default_pose"] == "b"
        assert "02" not in payload["faces"]
        menu = build_acting_menu(payload, "uniform")
        assert menu["poses"] == ["b"]
        assert menu["faces"] == ["惊讶"]

    @pytest.mark.parametrize("with_legacy", [True, False])
    def test_nothing_drawable_falls_back_to_whole_image_manifest(self, tmp_path, with_legacy):
        root, data = make_valid_v3(tmp_path)
        self._write(root, data)
        if with_legacy:
            write_legacy_pack(root)
        (root / "layers" / "A" / "1278.webp").unlink()  # body of every look

        payload = load_portrait_manifest(root)

        if with_legacy:
            assert "looks" not in payload
            assert "01" in payload["sprites"]["uniform"]
        else:
            assert payload is None

    def test_layer_deleted_after_first_load_is_picked_up_by_next_load(self, tmp_path, monkeypatch):
        from galgame2voice.services.chat_pipelines import context_builder

        root, data = make_valid_v3(tmp_path)
        data["looks"]["a/casual"]["faces"]["02"] = {"layers": ["A/1512"], "eyesClosed": False}
        self._write(root, data)
        package = SimpleNamespace(folder=root.parent)
        manager = SimpleNamespace(get_character=lambda name: package)
        monkeypatch.setattr(context_builder, "get_character_manager", lambda: manager)
        monkeypatch.setattr(context_builder, "_ACTING_MENU_CACHE", {})

        assert "02" in load_portrait_manifest(root)["looks"]["a/casual"]["faces"]
        assert "微笑" in context_builder._build_acting_menu("角色", "casual")["faces"]

        (root / "layers" / "A" / "1512.webp").unlink()

        assert "02" not in load_portrait_manifest(root)["looks"]["a/casual"]["faces"]
        assert "微笑" not in context_builder._build_acting_menu("角色", "casual")["faces"]

    def test_acting_menu_cache_hits_when_unchanged_and_invalidates_directly_on_layer_change(
        self, tmp_path, monkeypatch
    ):
        from galgame2voice.services.chat_pipelines import context_builder

        root, data = make_valid_v3(tmp_path)
        data["looks"]["a/casual"]["faces"]["02"] = {"layers": ["A/1512"], "eyesClosed": False}
        self._write(root, data)
        package = SimpleNamespace(folder=root.parent)
        manager = SimpleNamespace(get_character=lambda name: package)
        monkeypatch.setattr(context_builder, "get_character_manager", lambda: manager)
        monkeypatch.setattr(context_builder, "_ACTING_MENU_CACHE", {})

        load_calls = 0
        real_load = context_builder.load_portrait_manifest

        def counting_load(folder):
            nonlocal load_calls
            load_calls += 1
            return real_load(folder)

        monkeypatch.setattr(context_builder, "load_portrait_manifest", counting_load)

        first = context_builder._build_acting_menu("角色", "casual")
        second = context_builder._build_acting_menu("角色", "casual")
        assert "微笑" in first["faces"]
        assert second == first
        assert load_calls == 1

        # Deleting a layer invalidates the cache on the next turn without any intermediate manifest load.
        layer_file = root / "layers" / "A" / "1512.webp"
        layer_file.unlink()
        after_delete = context_builder._build_acting_menu("角色", "casual")
        assert "微笑" not in after_delete["faces"]
        assert load_calls == 2

        # Restoring the layer file restores the face on the next turn.
        layer_file.write_bytes(TINY_WEBP)
        after_restore = context_builder._build_acting_menu("角色", "casual")
        assert "微笑" in after_restore["faces"]
        assert after_restore == first


def test_v3_load_portrait_manifest_resolves_root_once_outside_layer_loop(tmp_path, monkeypatch):
    root, data = make_valid_v3(tmp_path)
    canvas_b_dir = root / "layers" / "B"
    canvas_b_dir.mkdir(parents=True, exist_ok=True)
    data["canvases"]["B"] = {"width": 1875, "height": 2656}
    data["poses"]["b"]["canvas"] = "B"

    for idx, fid in enumerate(("1601", "1602", "1603", "1604"), start=30):
        (root / "layers" / "A" / f"{fid}.webp").write_bytes(TINY_WEBP)
        data["layers"][f"A/{fid}"] = _v3_layer(fid, 650, 950, 100, 100, idx)

    for idx, fid in enumerate(("2001", "2002", "2003")):
        (canvas_b_dir / f"{fid}.webp").write_bytes(TINY_WEBP)
        data["layers"][f"B/{fid}"] = {
            "canvas": "B",
            "file": f"layers/B/{fid}.webp",
            "rect": {"x": 600, "y": 900, "width": 300, "height": 400},
            "z": idx,
            "opacity": 1,
        }

    data["looks"]["b/uniform"] = _v3_look(
        "b",
        "uniform",
        "20",
        {"20": {"layers": ["B/2002", "B/2003"], "eyesClosed": False}},
        body=("B/2001",),
    )
    (root / "layers.json").write_text(json.dumps(data), encoding="utf-8")

    num_layers = len(data["layers"])
    num_canvases = len(data["canvases"])
    assert num_layers == 16
    assert num_canvases == 2

    resolve_calls = 0
    original_resolve = Path.resolve

    def counting_resolve(self, *args, **kwargs):
        nonlocal resolve_calls
        resolve_calls += 1
        return original_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counting_resolve)
    loaded = load_portrait_manifest(root)

    assert loaded is not None
    assert loaded["version"] == 3
    assert len(loaded["layers"]) == num_layers
    assert num_layers <= resolve_calls <= num_layers + num_canvases + 1


def test_v2_load_portrait_manifest_resolves_root_once_outside_sprite_loop(tmp_path, monkeypatch):
    root = tmp_path / "portrait_v2"
    (root / "uniform").mkdir(parents=True)
    (root / "casual").mkdir(parents=True)

    uniform_sprites = {}
    casual_sprites = {}
    faces = {}
    for idx in range(1, 9):
        fid = f"{idx:02d}"
        fname = f"{fid}.png"
        (root / "uniform" / fname).write_bytes(TINY_PNG)
        uniform_sprites[fid] = {"file": fname, "width": 1, "height": 1}
        faces[fid] = {"label": f"表情{fid}", "primary": "gentle"}
    for idx in range(9, 15):
        fid = f"{idx:02d}"
        fname = f"{fid}.png"
        (root / "casual" / fname).write_bytes(TINY_PNG)
        casual_sprites[fid] = {"file": fname, "width": 1, "height": 1}
        faces[fid] = {"label": f"表情{fid}", "primary": "gentle"}

    v2_data = {
        "version": 2,
        "default_costume": "uniform",
        "costumes": {
            "uniform": {"name": "校服", "sprites": uniform_sprites},
            "casual": {"name": "便服", "sprites": casual_sprites},
        },
        "faces": faces,
        "expression_sets": {"gentle": [{"id": "01", "strength": 3}]},
    }
    (root / "expressions.json").write_text(json.dumps(v2_data), encoding="utf-8")

    num_sprites = len(uniform_sprites) + len(casual_sprites)
    assert num_sprites == 14

    resolve_calls = 0
    original_resolve = Path.resolve

    def counting_resolve(self, *args, **kwargs):
        nonlocal resolve_calls
        resolve_calls += 1
        return original_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counting_resolve)
    loaded = load_portrait_manifest(root)

    assert loaded is not None
    assert num_sprites <= resolve_calls <= num_sprites + 1

