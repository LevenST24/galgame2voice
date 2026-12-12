"""Declarative Pydantic v2 schemas for portrait manifests (v2 geometry and v3 layered packs)."""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, field_validator, model_validator

CANVAS_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")
LAYER_FILE_NAME_RE = re.compile(r"[A-Za-z0-9._-]+\.(webp|png)")

VALID_EMOTIONS = frozenset({
    "gentle", "normal", "happy", "shy", "blush", "surprised",
    "tsundere", "cool", "sleepy", "sad", "thinking", "angry",
})

_COMBINED_EYE_PHASES = frozenset({"half", "closed"})
_COMBINED_MOUTH_PHASES = frozenset({"half", "open"})
_REQUIRED_V3_OBJECTS = frozenset({"canvases", "outfits", "poses", "faces", "looks", "layers"})


def _reject_none(value: Any) -> Any:
    if value is None:
        raise ValueError("must not be null")
    return value


FiniteNumber = Annotated[int | float, Field(allow_inf_nan=False)]
PositiveFiniteNumber = Annotated[int | float, Field(gt=0, allow_inf_nan=False)]
NonNegFiniteNumber = Annotated[int | float, Field(ge=0, allow_inf_nan=False)]
UnitFloat = Annotated[int | float, Field(ge=0, le=1, allow_inf_nan=False)]
PositiveInt = Annotated[int, Field(gt=0)]
NonNegInt = Annotated[int, Field(ge=0)]
NonEmptyStr = Annotated[str, Field(min_length=1)]


class _StrictGeometryModel(BaseModel):
    """Strict geometry model for v2 metadata that returns only canonical coordinate keys."""

    model_config = ConfigDict(strict=True, extra="ignore")


class FaceRectSpec(_StrictGeometryModel):
    """Whole-image portrait face rectangle metadata."""

    x: NonNegFiniteNumber
    y: NonNegFiniteNumber
    width: PositiveFiniteNumber
    height: PositiveFiniteNumber


class HeadAnchorSpec(_StrictGeometryModel):
    """Whole-image portrait head anchor point metadata."""

    x: FiniteNumber
    y: FiniteNumber


class CropRectSpec(_StrictGeometryModel):
    """Whole-image portrait crop rectangle metadata."""

    left: FiniteNumber
    top: FiniteNumber
    width: FiniteNumber
    height: FiniteNumber


class _StrictManifestModel(BaseModel):
    """Strict v3 manifest model that rejects type coercion while preserving forward-compatible extra keys."""

    model_config = ConfigDict(strict=True, extra="allow")


class CanvasSpec(_StrictManifestModel):
    """Dimensions of a shared v3 portrait canvas."""

    width: PositiveInt
    height: PositiveInt


class OutfitSpec(_StrictManifestModel):
    """Display metadata for a v3 portrait outfit."""

    name: NonEmptyStr
    icon: Annotated[str | None, BeforeValidator(_reject_none)] = None


class PoseSpec(_StrictManifestModel):
    """Pose metadata tied to a declared canvas."""

    name: NonEmptyStr
    canvas: str


class FaceMetaSpec(_StrictManifestModel):
    """Top-level expression metadata for selectable v3 faces."""

    label: NonEmptyStr
    emotion: str
    weights: Annotated[dict[str, FiniteNumber] | None, BeforeValidator(_reject_none)] = None

    @field_validator("emotion")
    @classmethod
    def _validate_emotion(cls, value: str) -> str:
        if value not in VALID_EMOTIONS:
            raise ValueError(f"has invalid emotion '{value}'")
        return value

    @field_validator("weights")
    @classmethod
    def _validate_weights(cls, value: dict[str, int | float] | None) -> dict[str, int | float] | None:
        for emotion in value or ():
            if emotion not in VALID_EMOTIONS:
                raise ValueError(f"weights entry '{emotion}' is invalid")
        return value


class IntRect(_StrictManifestModel):
    """Integer rectangle used for layer placement and look faceRect."""

    x: NonNegInt
    y: NonNegInt
    width: PositiveInt
    height: PositiveInt

    def fits_within(self, max_w: int, max_h: int) -> bool:
        return self.x + self.width <= max_w and self.y + self.height <= max_h


class IntCropRect(_StrictManifestModel):
    """Integer crop window inside a canvas."""

    left: NonNegInt
    top: NonNegInt
    width: PositiveInt
    height: PositiveInt

    def fits_within(self, max_w: int, max_h: int) -> bool:
        return self.left + self.width <= max_w and self.top + self.height <= max_h


class IntAnchor(_StrictManifestModel):
    """Non-negative integer anchor point inside a crop window."""

    x: NonNegInt
    y: NonNegInt

    def fits_within(self, max_w: int, max_h: int) -> bool:
        return self.x <= max_w and self.y <= max_h


class StageOffset(_StrictManifestModel):
    """Finite 2D offset for stage placement."""

    x: FiniteNumber
    y: FiniteNumber


class StageSpec(_StrictManifestModel):
    """Optional stage scale and offset override for a look."""

    scale: PositiveFiniteNumber
    offset: StageOffset


class LayerSpec(_StrictManifestModel):
    """Single composited image layer on a canvas."""

    canvas: str
    rect: IntRect
    z: int
    opacity: UnitFloat
    file: NonEmptyStr

    @field_validator("file")
    @classmethod
    def _validate_safe_file(cls, value: str) -> str:
        if "\\" in value or value.startswith("/") or ":" in value or ".." in value.split("/"):
            raise ValueError(f"file '{value}' is not a safe relative path")
        if not value.lower().endswith((".webp", ".png")):
            raise ValueError(f"file '{value}' must end in .webp or .png")
        return value


class BlinkSpec(_StrictManifestModel):
    """Blink partner face references for an open-eyed face."""

    closed: str
    half: Annotated[str | None, BeforeValidator(_reject_none)] = None


class MouthSpec(_StrictManifestModel):
    """Lip-sync partner face references."""

    closed: str
    open: str
    half: Annotated[str | None, BeforeValidator(_reject_none)] = None


class LookFaceSpec(_StrictManifestModel):
    """Per-look face entry with layer stack and optional animation partners."""

    layers: Annotated[list[str], Field(min_length=1)]
    eyesClosed: bool
    frameOnly: bool = False
    blush: Annotated[list[str] | None, BeforeValidator(_reject_none)] = None
    blink: Annotated[BlinkSpec | None, BeforeValidator(_reject_none)] = None
    mouth: Annotated[MouthSpec | None, BeforeValidator(_reject_none)] = None
    combinedFrames: Annotated[dict[str, str] | None, BeforeValidator(_reject_none)] = None

    @field_validator("combinedFrames")
    @classmethod
    def _validate_combined_keys(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        for key in value or ():
            parts = key.split(":")
            if len(parts) != 2:
                raise ValueError(f"combinedFrames key '{key}' malformed")
            if parts[0] not in _COMBINED_EYE_PHASES or parts[1] not in _COMBINED_MOUTH_PHASES:
                raise ValueError(f"combinedFrames key '{key}' has invalid phases")
        return value

    @model_validator(mode="after")
    def _validate_blink_requires_open_eyes(self) -> LookFaceSpec:
        if self.blink is not None and self.eyesClosed:
            raise ValueError("has blink but eyesClosed is true")
        return self


def _validate_blink_partners(face_id: str, blink: BlinkSpec, faces: dict[str, LookFaceSpec]) -> None:
    if blink.closed not in faces:
        raise ValueError(f"face '{face_id}' blink closed partner '{blink.closed}' not in look faces")
    if not faces[blink.closed].eyesClosed:
        raise ValueError(f"face '{face_id}' blink closed partner '{blink.closed}' must have eyesClosed: true")
    if blink.half is not None and blink.half not in faces:
        raise ValueError(f"face '{face_id}' blink half partner '{blink.half}' not in look faces")


def _validate_mouth_partners(face_id: str, mouth: MouthSpec, faces: dict[str, LookFaceSpec]) -> None:
    if mouth.closed not in faces:
        raise ValueError(f"face '{face_id}' mouth closed partner '{mouth.closed}' not in look faces")
    if mouth.open not in faces:
        raise ValueError(f"face '{face_id}' mouth open partner '{mouth.open}' not in look faces")
    if mouth.half is not None and mouth.half not in faces:
        raise ValueError(f"face '{face_id}' mouth half partner '{mouth.half}' not in look faces")


def _validate_combined_targets(face_id: str, combined: dict[str, str], faces: dict[str, LookFaceSpec]) -> None:
    for target in combined.values():
        if target not in faces:
            raise ValueError(f"face '{face_id}' combinedFrames target '{target}' not in look faces")


class LookSpec(_StrictManifestModel):
    """A pose/outfit combination defining geometry, body/fx layers, and selectable faces."""

    pose: str
    outfit: str
    crop: IntCropRect
    faceRect: IntRect
    headAnchor: IntAnchor
    stage: Annotated[StageSpec | None, BeforeValidator(_reject_none)] = None
    body: Annotated[list[str], Field(min_length=1)]
    blush: Annotated[list[str] | None, BeforeValidator(_reject_none)] = None
    fx: Annotated[dict[str, list[str]] | None, BeforeValidator(_reject_none)] = None
    defaultFace: str
    faces: Annotated[dict[str, LookFaceSpec], Field(min_length=1)]

    @model_validator(mode="after")
    def _validate_look_internals(self) -> LookSpec:
        if not self.faceRect.fits_within(self.crop.width, self.crop.height):
            raise ValueError("faceRect lies outside crop")
        if not self.headAnchor.fits_within(self.crop.width, self.crop.height):
            raise ValueError("headAnchor lies outside crop")
        if self.defaultFace not in self.faces:
            raise ValueError(f"defaultFace '{self.defaultFace}' not in look faces")
        if self.faces[self.defaultFace].frameOnly:
            raise ValueError(f"defaultFace '{self.defaultFace}' must not be frameOnly")
        for face_id, entry in self.faces.items():
            if entry.blink is not None:
                _validate_blink_partners(face_id, entry.blink, self.faces)
            if entry.mouth is not None:
                _validate_mouth_partners(face_id, entry.mouth, self.faces)
            if entry.combinedFrames is not None:
                _validate_combined_targets(face_id, entry.combinedFrames, self.faces)
        return self

    def referenced_frame_ids(self) -> set[str]:
        """Returns face IDs referenced as animation partners by another face in this look."""
        referenced: set[str] = set()
        for source_id, entry in self.faces.items():
            targets: list[str] = []
            if entry.blink is not None:
                targets.append(entry.blink.closed)
                if entry.blink.half is not None:
                    targets.append(entry.blink.half)
            if entry.mouth is not None:
                targets.extend((entry.mouth.closed, entry.mouth.open))
                if entry.mouth.half is not None:
                    targets.append(entry.mouth.half)
            if entry.combinedFrames is not None:
                targets.extend(entry.combinedFrames.values())
            referenced.update(target for target in targets if target != source_id)
        return referenced


def _check_layer_ids_for_canvas(
    look_key: str,
    context_name: str,
    layer_ids: list[str],
    expected_canvas: str,
    layers: dict[str, LayerSpec],
) -> None:
    for lid in layer_ids:
        layer = layers.get(lid)
        if layer is None:
            raise ValueError(f"look '{look_key}' {context_name} references unknown layer '{lid}'")
        if layer.canvas != expected_canvas:
            raise ValueError(
                f"look '{look_key}' {context_name} layer '{lid}' canvas "
                f"'{layer.canvas}' does not match pose canvas '{expected_canvas}'"
            )


def _validate_single_look_refs(
    look_key: str,
    look: LookSpec,
    manifest: PortraitManifestV3,
) -> None:
    if look.pose not in manifest.poses:
        raise ValueError(f"look '{look_key}' references unknown pose '{look.pose}'")
    if look.outfit not in manifest.outfits:
        raise ValueError(f"look '{look_key}' references unknown outfit '{look.outfit}'")
    if look_key != f"{look.pose}/{look.outfit}":
        raise ValueError(f"look key '{look_key}' does not match pose/outfit '{look.pose}/{look.outfit}'")

    canvas_id = manifest.poses[look.pose].canvas
    canvas = manifest.canvases[canvas_id]
    if not look.crop.fits_within(canvas.width, canvas.height):
        raise ValueError(f"look '{look_key}' crop lies outside canvas '{canvas_id}'")

    _check_layer_ids_for_canvas(look_key, "body", look.body, canvas_id, manifest.layers)
    if look.blush is not None:
        _check_layer_ids_for_canvas(look_key, "blush", look.blush, canvas_id, manifest.layers)
    if look.fx is not None:
        for fx_name, fx_layers in look.fx.items():
            _check_layer_ids_for_canvas(look_key, f"fx '{fx_name}'", fx_layers, canvas_id, manifest.layers)
    for face_id, entry in look.faces.items():
        if not entry.frameOnly and face_id not in manifest.faces:
            raise ValueError(f"look '{look_key}' face '{face_id}' not found in top-level faces")
        _check_layer_ids_for_canvas(look_key, f"face '{face_id}'", entry.layers, canvas_id, manifest.layers)
        if entry.blush is not None:
            _check_layer_ids_for_canvas(look_key, f"face '{face_id}' blush", entry.blush, canvas_id, manifest.layers)


class PortraitManifestV3(_StrictManifestModel):
    """Validated schema for v3 layered portrait layers.json manifests."""

    version: Literal[3]
    defaultOutfit: NonEmptyStr
    defaultPose: NonEmptyStr
    canvases: Annotated[dict[str, CanvasSpec], Field(min_length=1)]
    outfits: Annotated[dict[str, OutfitSpec], Field(min_length=1)]
    poses: Annotated[dict[str, PoseSpec], Field(min_length=1)]
    faces: Annotated[dict[str, FaceMetaSpec], Field(min_length=1)]
    looks: Annotated[dict[str, LookSpec], Field(min_length=1)]
    layers: Annotated[dict[str, LayerSpec], Field(min_length=1)]

    @field_validator("version", mode="before")
    @classmethod
    def _validate_version(cls, value: Any) -> int:
        if value != 3 or isinstance(value, bool):
            raise ValueError(f"version must be 3, got {value!r}")
        return 3

    @field_validator("canvases")
    @classmethod
    def _validate_canvas_ids(cls, value: dict[str, CanvasSpec]) -> dict[str, CanvasSpec]:
        for cid in value:
            if not CANVAS_ID_RE.fullmatch(cid):
                raise ValueError(f"canvas '{cid}' must match ^[A-Za-z0-9_-]{{1,32}}$")
        return value

    @model_validator(mode="after")
    def _validate_cross_references(self) -> PortraitManifestV3:
        self._validate_defaults_and_poses()
        self._validate_layers_against_canvases()
        used_outfits, used_poses = self._validate_looks_cross_refs()
        self._validate_default_look_and_coverage(used_outfits, used_poses)
        return self

    def _validate_defaults_and_poses(self) -> None:
        if self.defaultOutfit not in self.outfits:
            raise ValueError(f"defaultOutfit '{self.defaultOutfit}' not found in outfits")
        if self.defaultPose not in self.poses:
            raise ValueError(f"defaultPose '{self.defaultPose}' not found in poses")
        for pid, pose in self.poses.items():
            if pose.canvas not in self.canvases:
                raise ValueError(f"pose '{pid}' references unknown canvas '{pose.canvas}'")

    def _validate_layers_against_canvases(self) -> None:
        for lid, layer in self.layers.items():
            canvas = self.canvases.get(layer.canvas)
            if canvas is None:
                raise ValueError(f"layer '{lid}' references unknown canvas '{layer.canvas}'")
            if not layer.rect.fits_within(canvas.width, canvas.height):
                raise ValueError(f"layer '{lid}' rect lies outside canvas '{layer.canvas}'")
            name = layer.file.rsplit("/", 1)[-1]
            if (
                layer.file != f"layers/{layer.canvas}/{name}"
                or not LAYER_FILE_NAME_RE.fullmatch(name)
                or ".." in name
            ):
                raise ValueError(f"layer '{lid}' file must match layers/{layer.canvas}/<name>.webp or .png")

    def _validate_looks_cross_refs(self) -> tuple[set[str], set[str]]:
        used_outfits: set[str] = set()
        used_poses: set[str] = set()
        for look_key, look in self.looks.items():
            _validate_single_look_refs(look_key, look, self)
            used_outfits.add(look.outfit)
            used_poses.add(look.pose)
        return used_outfits, used_poses

    def _validate_default_look_and_coverage(self, used_outfits: set[str], used_poses: set[str]) -> None:
        default_look_key = f"{self.defaultPose}/{self.defaultOutfit}"
        if default_look_key not in self.looks:
            raise ValueError(f"default look '{default_look_key}' does not exist in looks")
        for oid in self.outfits:
            if oid not in used_outfits:
                raise ValueError(f"outfit '{oid}' is not used by any look")
        for pid in self.poses:
            if pid not in used_poses:
                raise ValueError(f"pose '{pid}' is not used by any look")

    def find_unused_frame_only_faces(self) -> list[tuple[str, str]]:
        """Finds frameOnly faces not referenced by any other face within the same look."""
        unused: list[tuple[str, str]] = []
        for look_key, look in self.looks.items():
            referenced = look.referenced_frame_ids()
            unused.extend(
                (look_key, fid)
                for fid, entry in look.faces.items()
                if entry.frameOnly and fid not in referenced
            )
        return unused


def _loc_context_prefix(loc: tuple[str | int, ...]) -> str:
    if len(loc) >= 2 and loc[0] == "looks":
        prefix = f"look '{loc[1]}' "
        if len(loc) >= 4 and loc[2] == "faces":
            return f"{prefix}face '{loc[3]}' "
        return prefix
    if len(loc) >= 2 and loc[0] in ("layers", "faces", "poses", "outfits", "canvases"):
        singular = loc[0][:-2] if loc[0] == "canvases" else loc[0][:-1]
        return f"{singular} '{loc[1]}' "
    return ""


def _format_known_field_error(loc: tuple[str | int, ...], err_type: str) -> str | None:
    if loc == ("version",):
        return "version must be 3, got None"
    if len(loc) == 1 and loc[0] in _REQUIRED_V3_OBJECTS:
        return f"'{loc[0]}' must be a non-empty object"
    if len(loc) == 3 and loc[0] == "canvases" and loc[2] in ("width", "height"):
        return f"canvas '{loc[1]}' width and height must be positive integers"
    if err_type == "bool_type" and loc:
        return f"{_loc_context_prefix(loc)}{loc[-1]} must be a boolean"
    return None


def format_v3_validation_error(exc: ValidationError) -> str:
    """Formats the first Pydantic validation error into a concise portrait manifest diagnostic."""
    err = exc.errors()[0]
    loc = tuple(err.get("loc", ()))
    err_type = err.get("type", "")

    if err_type == "value_error":
        raw_err = (err.get("ctx") or {}).get("error")
        msg = str(raw_err) if raw_err is not None else str(err.get("msg", ""))
        prefix = _loc_context_prefix(loc)
        return f"{prefix}{msg}" if prefix and not msg.startswith(prefix.strip()) else msg

    known = _format_known_field_error(loc, err_type)
    if known is not None:
        return known

    loc_str = ".".join(str(part) for part in loc)
    return f"{loc_str}: {err.get('msg', 'invalid value')}" if loc_str else str(err.get("msg", "invalid value"))


__all__ = [
    "CANVAS_ID_RE",
    "LAYER_FILE_NAME_RE",
    "VALID_EMOTIONS",
    "BlinkSpec",
    "CanvasSpec",
    "CropRectSpec",
    "FaceMetaSpec",
    "FaceRectSpec",
    "HeadAnchorSpec",
    "IntAnchor",
    "IntCropRect",
    "IntRect",
    "LayerSpec",
    "LookFaceSpec",
    "LookSpec",
    "MouthSpec",
    "OutfitSpec",
    "PortraitManifestV3",
    "PoseSpec",
    "StageOffset",
    "StageSpec",
    "format_v3_validation_error",
]
