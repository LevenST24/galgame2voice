"""Unit tests for galgame2voice.schemas.portrait_manifest."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from galgame2voice.schemas.portrait_manifest import (
    CropRectSpec,
    FaceMetaSpec,
    FaceRectSpec,
    HeadAnchorSpec,
    IntAnchor,
    IntCropRect,
    IntRect,
    LayerSpec,
    LookFaceSpec,
    PortraitManifestV3,
    format_v3_validation_error,
)


def _valid_manifest_data() -> dict[str, Any]:
    return {
        "version": 3,
        "defaultOutfit": "casual",
        "defaultPose": "stand",
        "canvases": {
            "main": {"width": 1000, "height": 1200},
        },
        "outfits": {
            "casual": {"name": "Casual", "icon": "shirt"},
        },
        "poses": {
            "stand": {"name": "Standing", "canvas": "main"},
        },
        "faces": {
            "smile": {"label": "Smile", "emotion": "happy", "weights": {"happy": 1.0}},
        },
        "layers": {
            "body_casual": {
                "canvas": "main",
                "rect": {"x": 0, "y": 0, "width": 1000, "height": 1200},
                "z": 0,
                "opacity": 1.0,
                "file": "layers/main/body_casual.webp",
            },
            "face_smile": {
                "canvas": "main",
                "rect": {"x": 300, "y": 100, "width": 200, "height": 200},
                "z": 10,
                "opacity": 1,
                "file": "layers/main/face_smile.png",
            },
            "face_blink": {
                "canvas": "main",
                "rect": {"x": 300, "y": 100, "width": 200, "height": 200},
                "z": 10,
                "opacity": 1.0,
                "file": "layers/main/face_blink.webp",
            },
        },
        "looks": {
            "stand/casual": {
                "pose": "stand",
                "outfit": "casual",
                "crop": {"left": 100, "top": 50, "width": 800, "height": 1000},
                "faceRect": {"x": 200, "y": 50, "width": 200, "height": 200},
                "headAnchor": {"x": 300, "y": 150},
                "body": ["body_casual"],
                "defaultFace": "smile",
                "faces": {
                    "smile": {
                        "layers": ["face_smile"],
                        "eyesClosed": False,
                        "blink": {"closed": "blink_closed"},
                    },
                    "blink_closed": {
                        "layers": ["face_blink"],
                        "eyesClosed": True,
                        "frameOnly": True,
                    },
                },
            },
        },
    }


def test_geometry_models_strict_and_ignore_extra() -> None:
    face = FaceRectSpec.model_validate({"x": 0, "y": 0.5, "width": 10, "height": 20.5, "extra": 1})
    assert face.model_dump() == {"x": 0, "y": 0.5, "width": 10, "height": 20.5}

    anchor = HeadAnchorSpec.model_validate({"x": -5, "y": 12.5, "unused": "ok"})
    assert anchor.model_dump() == {"x": -5, "y": 12.5}

    crop = CropRectSpec.model_validate({"left": -1, "top": 0, "width": 100, "height": 200})
    assert crop.left == -1

    with pytest.raises(ValidationError):
        FaceRectSpec.model_validate({"x": 0, "y": 0, "width": 0, "height": 10})
    with pytest.raises(ValidationError):
        FaceRectSpec.model_validate({"x": -1, "y": 0, "width": 10, "height": 10})
    with pytest.raises(ValidationError):
        HeadAnchorSpec.model_validate({"x": float("nan"), "y": 0})
    with pytest.raises(ValidationError):
        CropRectSpec.model_validate({"left": "0", "top": 0, "width": 10, "height": 10})


def test_int_geometry_fits_within_boundaries() -> None:
    rect = IntRect(x=10, y=20, width=90, height=80)
    assert rect.fits_within(100, 100) is True
    assert rect.fits_within(99, 100) is False
    assert rect.fits_within(100, 99) is False

    crop = IntCropRect(left=0, top=0, width=50, height=50)
    assert crop.fits_within(50, 50) is True
    assert crop.fits_within(49, 50) is False

    anchor = IntAnchor(x=50, y=50)
    assert anchor.fits_within(50, 50) is True
    assert anchor.fits_within(49, 50) is False


def test_face_meta_spec_emotion_and_weights() -> None:
    meta = FaceMetaSpec.model_validate({"label": "Happy", "emotion": "happy", "weights": {"happy": 0.8}})
    assert meta.emotion == "happy"

    with pytest.raises(ValidationError):
        FaceMetaSpec.model_validate({"label": "Bad", "emotion": "ecstatic"})
    with pytest.raises(ValidationError):
        FaceMetaSpec.model_validate({"label": "Bad", "emotion": "happy", "weights": {"unknown": 1.0}})
    with pytest.raises(ValidationError):
        FaceMetaSpec.model_validate({"label": "Bad", "emotion": "happy", "weights": None})


@pytest.mark.parametrize(
    "bad_file",
    [
        "layers\\main\\a.png",
        "/layers/main/a.png",
        "C:layers/main/a.png",
        "layers/../a.png",
        "layers/main/a.jpg",
    ],
)
def test_layer_spec_rejects_unsafe_or_unsupported_files(bad_file: str) -> None:
    with pytest.raises(ValidationError):
        LayerSpec.model_validate({
            "canvas": "main",
            "rect": {"x": 0, "y": 0, "width": 10, "height": 10},
            "z": 0,
            "opacity": 0.5,
            "file": bad_file,
        })


def test_look_face_spec_combined_frames_and_blink_rules() -> None:
    ok = LookFaceSpec.model_validate({
        "layers": ["f1"],
        "eyesClosed": False,
        "combinedFrames": {"half:open": "f_ho", "closed:half": "f_ch"},
    })
    assert ok.combinedFrames == {"half:open": "f_ho", "closed:half": "f_ch"}

    with pytest.raises(ValidationError):
        LookFaceSpec.model_validate({
            "layers": ["f1"],
            "eyesClosed": False,
            "combinedFrames": {"badkey": "f2"},
        })
    with pytest.raises(ValidationError):
        LookFaceSpec.model_validate({
            "layers": ["f1"],
            "eyesClosed": False,
            "combinedFrames": {"open:open": "f2"},
        })
    with pytest.raises(ValidationError):
        LookFaceSpec.model_validate({
            "layers": ["f1"],
            "eyesClosed": True,
            "blink": {"closed": "f2"},
        })


def test_manifest_v3_valid_and_unused_frame_only_detection() -> None:
    data = _valid_manifest_data()
    data["layers"]["face_orphan"] = {
        "canvas": "main",
        "rect": {"x": 300, "y": 100, "width": 200, "height": 200},
        "z": 10,
        "opacity": 1.0,
        "file": "layers/main/face_orphan.webp",
    }
    data["looks"]["stand/casual"]["faces"]["orphan_frame"] = {
        "layers": ["face_orphan"],
        "eyesClosed": True,
        "frameOnly": True,
    }

    manifest = PortraitManifestV3.model_validate(data)
    assert manifest.find_unused_frame_only_faces() == [("stand/casual", "orphan_frame")]


@pytest.mark.parametrize(
    ("mutator", "expected_substr"),
    [
        (lambda d: d.__setitem__("version", 2), "version must be 3"),
        (lambda d: d.__setitem__("version", True), "version must be 3"),
        (lambda d: d["canvases"].__setitem__("bad canvas!", {"width": 10, "height": 10}), "canvas 'bad canvas!'"),
        (lambda d: d.__setitem__("defaultOutfit", "missing"), "defaultOutfit 'missing'"),
        (lambda d: d.__setitem__("defaultPose", "missing"), "defaultPose 'missing'"),
        (lambda d: d["poses"]["stand"].__setitem__("canvas", "nope"), "unknown canvas 'nope'"),
        (lambda d: d["layers"]["body_casual"].__setitem__("canvas", "nope"), "unknown canvas 'nope'"),
        (
            lambda d: d["layers"]["body_casual"]["rect"].__setitem__("width", 1001),
            "rect lies outside canvas 'main'",
        ),
        (
            lambda d: d["layers"]["body_casual"].__setitem__("file", "layers/other/body_casual.webp"),
            "file must match layers/main/<name>.webp or .png",
        ),
        (
            lambda d: d["looks"]["stand/casual"]["faceRect"].__setitem__("x", 700),
            "faceRect lies outside crop",
        ),
        (
            lambda d: d["looks"]["stand/casual"]["headAnchor"].__setitem__("y", 1001),
            "headAnchor lies outside crop",
        ),
        (
            lambda d: d["looks"]["stand/casual"].__setitem__("defaultFace", "blink_closed"),
            "must not be frameOnly",
        ),
        (
            lambda d: d["looks"]["stand/casual"]["faces"]["blink_closed"].__setitem__("eyesClosed", False),
            "must have eyesClosed: true",
        ),
        (
            lambda d: d["looks"]["stand/casual"].__setitem__("body", ["missing_layer"]),
            "unknown layer 'missing_layer'",
        ),
        (
            lambda d: d["outfits"].__setitem__("unused_outfit", {"name": "Unused"}),
            "outfit 'unused_outfit' is not used by any look",
        ),
    ],
)
def test_manifest_v3_cross_ref_failures(mutator: Any, expected_substr: str) -> None:
    data = _valid_manifest_data()
    mutator(data)
    with pytest.raises(ValidationError) as exc_info:
        PortraitManifestV3.model_validate(data)
    assert expected_substr in format_v3_validation_error(exc_info.value)


def test_format_v3_validation_error_known_shapes() -> None:
    data = _valid_manifest_data()
    data["canvases"] = {}
    with pytest.raises(ValidationError) as exc_info:
        PortraitManifestV3.model_validate(data)
    assert format_v3_validation_error(exc_info.value) == "'canvases' must be a non-empty object"

    data = _valid_manifest_data()
    data["canvases"]["main"]["width"] = 0
    with pytest.raises(ValidationError) as exc_info:
        PortraitManifestV3.model_validate(data)
    assert format_v3_validation_error(exc_info.value) == "canvas 'main' width and height must be positive integers"

    data = _valid_manifest_data()
    data["looks"]["stand/casual"]["faces"]["smile"]["eyesClosed"] = "no"
    with pytest.raises(ValidationError) as exc_info:
        PortraitManifestV3.model_validate(data)
    assert format_v3_validation_error(exc_info.value) == "look 'stand/casual' face 'smile' eyesClosed must be a boolean"
