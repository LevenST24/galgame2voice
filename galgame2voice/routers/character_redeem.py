"""Character package redeem routes for /api/characters/redeem/*."""

from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from galgame2voice.services.package_redeem import get_redeem_progress, redeem_download, redeem_list

router = APIRouter(tags=["characters"])


class RedeemCodeRequest(BaseModel):
    code: str = Field(default="", max_length=2048)
    package_id: str = Field(default="", max_length=128)
    overwrite: bool = False
    same_name: Literal["", "replace", "keep_both"] = ""


@router.post("/redeem/list")
async def list_redeem_packages(req: RedeemCodeRequest) -> dict[str, Any]:
    return await redeem_list(req.code)


@router.post("/redeem/download", response_model=None)
async def download_redeem_package(request: Request, req: RedeemCodeRequest) -> Any:
    return await redeem_download(
        request,
        code=req.code,
        package_id=req.package_id,
        overwrite=req.overwrite,
        same_name=req.same_name,
    )


@router.get("/redeem/progress")
async def get_redeem_download_progress() -> dict[str, Any]:
    return get_redeem_progress()
