"""Streaming export ticket routes for /api/characters/{id}/export-ticket and /api/media/characters/{id}/export."""

import base64
import hashlib
import hmac
import json
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import StreamingResponse

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.security.media_urls import get_media_signing_key
from galgame2voice.services.character_package_export import (
    EXPORT_READ_CHUNK_BYTES,
    CharacterExportNotFoundError,
    CharacterExportTooLargeError,
    CharacterExportUnsafePackError,
    build_content_disposition,
    export_character_package,
)
from galgame2voice.utils.logger import sanitize_error_detail

router = APIRouter(tags=["characters"])
media_router = APIRouter(tags=["media"])

_EXPORT_TICKET_TTL_SECONDS = 300


def _sign_export_ticket(character_id: int, include_assets: bool, ttl_seconds: int = _EXPORT_TICKET_TTL_SECONDS) -> str:
    """Creates an HMAC-SHA256 signed export ticket bound to character_id and include_assets."""
    payload = {
        "cid": character_id,
        "assets": bool(include_assets),
        "exp": int(time.time()) + ttl_seconds,
    }
    payload_b64 = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).decode("ascii").rstrip("=")
    key = get_media_signing_key()
    sig = hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{payload_b64}.{sig}"


def _verify_export_ticket(ticket: str, character_id: int) -> bool:
    """Verifies an export ticket and returns include_assets, or raises 403 if invalid/expired."""
    if not ticket or "." not in ticket:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid export ticket")
    payload_b64, sig = ticket.split(".", 1)
    key = get_media_signing_key()
    expected_sig = hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid export ticket signature")
    try:
        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Malformed export ticket") from exc

    if int(payload.get("exp", 0)) < int(time.time()):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Export ticket expired")
    if int(payload.get("cid", -1)) != character_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Export ticket character mismatch")
    return bool(payload.get("assets", True))


def _stream_and_close_archive(fileobj: Any) -> Any:
    """Streams chunks from an open temporary archive handle and always closes it."""
    try:
        while True:
            chunk = fileobj.read(EXPORT_READ_CHUNK_BYTES)
            if not chunk:
                break
            yield chunk
    finally:
        fileobj.close()


@router.post(
    "/{character_id}/export-ticket",
    summary="Create Character Export Ticket",
    description="Issues a short-lived signed ticket URL for streaming character package download.",
)
async def create_character_export_ticket(
    character_id: int,
    include_assets: bool = Query(
        default=True,
        description="Include character assets (portraits, voice refs, weights). Set false for metadata-only export.",
    ),
) -> dict[str, str]:
    async with get_db() as conn:
        prof = await crud.get_voice_profile(conn, character_id)
        if not prof:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Character with ID {character_id} not found",
            )
    ticket = _sign_export_ticket(character_id, include_assets=include_assets)
    return {
        "ticket": ticket,
        "url": f"/api/media/characters/{character_id}/export?ticket={ticket}",
    }


@media_router.get(
    "/characters/{character_id}/export",
    response_class=StreamingResponse,
    summary="Download Character Package via Export Ticket",
    description="Streams a character's .zip package archive using a short-lived signed export ticket.",
)
async def download_character_export_with_ticket(
    character_id: int,
    ticket: str = Query(..., min_length=1, description="Signed export ticket"),
) -> StreamingResponse:
    include_assets = _verify_export_ticket(ticket, character_id)
    try:
        exported = await export_character_package(character_id, include_assets=include_assets)
    except CharacterExportNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except CharacterExportUnsafePackError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except CharacterExportTooLargeError as exc:
        raise HTTPException(
            status_code=getattr(status, "HTTP_413_CONTENT_TOO_LARGE", 413),
            detail=str(exc),
        ) from exc
    except Exception as exc:
        safe_err = sanitize_error_detail(exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"导出角色包失败: {safe_err}",
        ) from exc

    headers = {
        "Content-Disposition": build_content_disposition(
            exported.download_filename,
            exported.ascii_filename,
        ),
        "Content-Length": str(exported.size_bytes),
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    return StreamingResponse(
        _stream_and_close_archive(exported.fileobj),
        media_type="application/zip",
        headers=headers,
    )
