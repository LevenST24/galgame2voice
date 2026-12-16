"""Primitive, geometry, and layer Pydantic v2 schemas for portrait manifests."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator

VALID_EMOTIONS = frozenset({
    "gentle", "normal", "happy", "shy", "blush", "surprised",
    "tsundere", "cool", "sleepy", "sad", "thinking", "angry",
})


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
