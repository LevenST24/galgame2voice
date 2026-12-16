"""Redeem a G2V1 code: list packages, Range-resume a download, then import it."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import hashlib
import logging
from pathlib import Path
import re
import secrets
import shutil
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
import httpx

from galgame2voice.config import get_settings
from galgame2voice.services.character_package_import import (
    MAX_IMPORT_BYTES,
    SIZE_LIMIT_EXCEEDED_DETAIL,
    discard_temp_file,
    import_character_archive_file,
    sweep_import_leftovers,
)
from galgame2voice.services.package_redeem_protocol import (
    ParsedCode,
    RedeemCodeError,
    _RestartDownload as _RestartDownload,
    _b64d as _b64d,
    _client,
    _dist_error,
    _drop_part,
    _loopback as _loopback,
    _net_error,
    _norm_url as _norm_url,
    _owner,
    _remember,
    _resume_total as _resume_total,
    _save_package,
    _saved_record,
    _sha256_file,
    _sidecar as _sidecar,
    parse_redeem_code,
)

logger = logging.getLogger("galgame2voice.services.package_redeem")
_PKG_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_BAD_CODE_DETAIL = "兑换码不完整或有误。请把收到的整段兑换码原样粘贴进来（以 G2V1. 开头）。"
_PROGRESS: dict[str, Any] = {"phase": "idle", "done": 0, "total": 0, "name": ""}
# A checked zip kept after its download count was spent, with the code that fetched it
# and the package dict (display name included). Another code must not see or reuse it.
_KEPT: dict[str, tuple[ParsedCode, dict[str, Any]]] = {}
# Package metadata for a partial download kept after the network dropped. The next
# attempt resumes it with a Range request, which the server does not count as a download.
_PARTIAL: dict[str, tuple[ParsedCode, dict[str, Any]]] = {}
_LOCK: asyncio.Lock | None = None
_LOCK_LOOP: asyncio.AbstractEventLoop | None = None
_ACTIVE_ID: str | None = None



def get_redeem_progress() -> dict[str, Any]:
    return dict(_PROGRESS)


def _lock() -> asyncio.Lock:
    global _LOCK, _LOCK_LOOP
    loop = asyncio.get_running_loop()
    if _LOCK is None or _LOCK_LOOP is not loop:
        _LOCK, _LOCK_LOOP = asyncio.Lock(), loop
    return _LOCK




async def _packages(parsed: ParsedCode) -> list[dict[str, Any]]:
    host = urlsplit(parsed.server_url).hostname or ""
    try:
        async with _client(host, httpx.Timeout(30.0, connect=10.0)) as client:
            resp = await client.post(f"{parsed.server_url}/v1/redeem", json={"code_secret": parsed.code_secret})
    except httpx.HTTPError as exc:
        raise _net_error(exc, parsed, host) from exc
    if resp.status_code != 200:
        raise _dist_error(resp.status_code, resp.content)
    try:
        raw = resp.json()["packages"]
        if not isinstance(raw, list):
            raise ValueError
        found = []
        for item in raw:
            pkg_id, digest = item["id"], item["sha256"]
            id_ok = isinstance(pkg_id, str) and bool(_PKG_RE.fullmatch(pkg_id))
            sha_ok = isinstance(digest, str) and bool(_SHA_RE.fullmatch(digest))
            if not (id_ok and sha_ok):
                raise ValueError
            name = str(item.get("name") or pkg_id)
            size = max(0, int(item.get("size") or 0))
            rem = max(0, int(item.get("remaining") or 0))
            found.append({"id": pkg_id, "name": name, "size": size, "sha256": digest.lower(), "remaining": rem})
    except Exception as exc:
        raise HTTPException(502, "分发服务器返回的数据格式无效") from exc
    logger.info("Redeem list host=%s packages=%d", host, len(found))
    return found



def _restore(root: Path, parsed: ParsedCode, *, skip_active: bool = False) -> None:
    """Load this code's records that an earlier run of the program left next to its files."""
    with suppress(OSError):
        for part in root.glob("dl-*.zip.part"):
            pid = part.name.removeprefix("dl-").removesuffix(".zip.part")
            if (
                (skip_active and pid == _ACTIVE_ID)
                or pid in _PARTIAL
                or pid in _KEPT
                or (saved := _saved_record(part)) is None
                or saved[0] != _owner(parsed)
            ):
                continue
            with suppress(OSError, ValueError, KeyError, TypeError):
                table = _PARTIAL if part.stat().st_size < int(saved[1]["size"]) else _KEPT
                table[pid] = (parsed, saved[1])


async def redeem_list(code: str) -> dict[str, Any]:
    try:
        parsed = parse_redeem_code(code)
    except RedeemCodeError as exc:
        logger.warning("Redeem code rejected: %s", exc)
        raise HTTPException(400, _BAD_CODE_DETAIL) from exc
    d, by_id = get_settings().data_dir / "character_import", {p["id"]: p for p in await _packages(parsed)}
    def _merge() -> list[dict[str, Any]]:
        _restore(d, parsed, skip_active=True)
        for pid, (owner, m) in list(_PARTIAL.items()):
            with suppress(OSError):
                if owner == parsed and (p := d / f"dl-{pid}.zip.part").is_file() and 0 < p.stat().st_size < m["size"]:
                    if (item := by_id.setdefault(pid, {**m, "remaining": 0}))["sha256"] == m["sha256"]:
                        item["resumable"] = True
        # 次数用完后服务器不再返回该包；这张码本地还有对得上的压缩包时，列表里仍要留原来的名字。
        for pid, (owner, m) in list(_KEPT.items()):
            if pid in by_id or owner != parsed:
                continue
            with suppress(OSError):
                kept = d / f"dl-{pid}.zip.part"
                expect = str(m["sha256"]).lower()
                if kept.is_file() and _sha256_file(kept) == expect:
                    by_id[pid] = {**m, "remaining": 0}
        return list(by_id.values())
    return {"packages": await asyncio.to_thread(_merge)}




def _prepare_local(root: Path, part: Path, package_id: str, listed: dict[str, Any] | None, parsed: ParsedCode) -> tuple:
    hasher, size, present = hashlib.sha256(), 0, part.is_file()
    if present:
        # file_digest 要 3.11，程序仍支持 3.10。
        with part.open("rb") as handle:
            while chunk := handle.read(65536):
                hasher.update(chunk)
                size += len(chunk)
    digest = hasher.hexdigest() if present else ""
    # 次数用完后分发列表不再包含该包，只能对照这张兑换码第一次校验通过时记下的 sha256。
    kept = entry[1] if (entry := _KEPT.get(package_id)) and entry[0] == parsed else None
    if listed is None and kept is not None and digest and digest == str(kept["sha256"]).lower():
        return "reuse", {**kept, "remaining": 0}, None
    if listed is not None and digest and digest == str(listed["sha256"]).lower():
        return "reuse", listed, None
    # A download the network dropped resumes from its partial file, even once the list no
    # longer shows the package because that download used its last count.
    partial = entry[1] if (entry := _PARTIAL.get(package_id)) and entry[0] == parsed else None
    meta = listed if listed is not None else partial
    if (
        present and partial is not None and meta is not None
        and partial["sha256"] == meta["sha256"] and 0 < size < int(meta["size"])
    ):
        return "resume", meta, (hasher, size)
    if partial is not None:
        _PARTIAL.pop(package_id, None)
    if listed is None:
        return "missing", None, None
    if root.is_dir():
        for stale in root.glob("dl-*.zip.part"):
            stale_id = stale.name.removeprefix("dl-").removesuffix(".zip.part")
            # 这次对不上的是当前包。别的包已校验过或还能续传，留着文件和记录。
            if stale_id != package_id and (stale_id in _KEPT or stale_id in _PARTIAL or _saved_record(stale)):
                continue
            _KEPT.pop(stale_id, None)
            _PARTIAL.pop(stale_id, None)
            _drop_part(stale)
    return "download", listed, None


async def redeem_download(
    request: Request, *, code: str, package_id: str, overwrite: bool = False, same_name: str = ""
) -> Any:
    try:
        parsed = parse_redeem_code(code)
    except RedeemCodeError as exc:
        logger.warning("Redeem code rejected: %s", exc)
        raise HTTPException(400, _BAD_CODE_DETAIL) from exc
    if not _PKG_RE.fullmatch(package_id or ""):
        raise HTTPException(400, "角色包 ID 格式无效")
    lock = _lock()
    if lock.locked():
        raise HTTPException(409, "已有角色包正在下载")
    async with lock:
        global _ACTIVE_ID
        host = urlsplit(parsed.server_url).hostname or ""
        root = get_settings().data_dir / "character_import"
        part = root / f"dl-{package_id}.zip.part"
        keep = True
        _ACTIVE_ID = package_id
        try:
            await asyncio.to_thread(_restore, root, parsed)
            listed = next((item for item in await _packages(parsed) if item["id"] == package_id), None)
            await asyncio.to_thread(root.mkdir, parents=True, exist_ok=True)
            await asyncio.to_thread(sweep_import_leftovers, root.parent)
            action, pkg, resume = await asyncio.to_thread(_prepare_local, root, part, package_id, listed, parsed)
            if pkg is None:
                raise HTTPException(400, "该角色包不存在、无权下载或下载次数已用完")
            if int(pkg["size"]) > MAX_IMPORT_BYTES:
                raise HTTPException(413, SIZE_LIMIT_EXCEEDED_DETAIL)
            if action in ("download", "resume"):
                keep = False
                done = resume[1] if resume is not None else 0
                _PROGRESS.update(phase="download", done=done, total=int(pkg["size"]), name=str(pkg["name"]))
                await _save_package(parsed, host, pkg, part, resume, partial_table=_PARTIAL, progress=_PROGRESS)
            await asyncio.to_thread(_remember, _KEPT, parsed, pkg, part)
            keep = True
            logger.info("Redeem %s host=%s package_id=%s", action, host, package_id)
            _PROGRESS.update(phase="import", done=int(pkg["size"]), total=int(pkg["size"]), name=str(pkg["name"]))
            # 导入会删掉传入的路径。硬链接（不支持时复制）被删后，已校验的压缩包还在，确认覆盖不用再下载。
            def _pick_link() -> Path:
                default = root / f"dl-{package_id}.zip.import"
                if discard_temp_file(default):
                    return default
                return root / f"dl-{package_id}-{secrets.token_hex(4)}.zip.import"

            link = await asyncio.to_thread(_pick_link)

            def _link_download() -> None:
                try:
                    link.hardlink_to(part)
                except OSError:
                    shutil.copyfile(part, link)

            try:
                await asyncio.to_thread(_link_download)
                result = await import_character_archive_file(
                    request, link, filename=f"{package_id}.zip", overwrite=overwrite, same_name=same_name
                )
            except HTTPException as exc:
                # 400 是压缩包本身坏了。422（例如角色名冲突）仍是校验过的文件，确认覆盖不用再下。
                if exc.status_code == 400:
                    keep = False
                raise
            finally:
                await asyncio.to_thread(discard_temp_file, link)
            if getattr(result, "status_code", 200) in (200, 400):
                keep = False
            return result
        finally:
            if not keep:
                _KEPT.pop(package_id, None)
                if package_id not in _PARTIAL:
                    await asyncio.to_thread(_drop_part, part)
            _ACTIVE_ID = None
            _PROGRESS.update(phase="idle", done=0, total=0, name="")
