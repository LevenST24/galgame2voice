"""Redeem a G2V1 code: list packages, Range-resume a download, then import it."""

from __future__ import annotations

import asyncio
import base64
from collections import namedtuple
from contextlib import suppress
import hashlib
import ipaddress
import json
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
from galgame2voice.utils.http_client import create_async_client
from galgame2voice.utils.logger import describe_storage_error, sanitize_error_detail

logger = logging.getLogger("galgame2voice.services.package_redeem")
_B64_RE, _PKG_RE = re.compile(r"^[A-Za-z0-9_-]+$"), re.compile(r"^[a-z0-9_-]{1,64}$")
_SHA_RE, _RANGE_RE = re.compile(r"^[0-9a-fA-F]{64}$"), re.compile(r"^bytes (\d+)-(\d+)/(\d+|\*)$")
_STRIP_RE = re.compile(r"[\s\u200b\u200c\u200d\u2060\ufeff]+")
_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_BAD_CODE_DETAIL = "兑换码不完整或有误。请把收到的整段兑换码原样粘贴进来（以 G2V1. 开头）。"
ParsedCode = namedtuple("ParsedCode", ("server_url", "code_secret"))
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


class RedeemCodeError(ValueError):
    pass


def _loopback(host: str) -> bool:
    text = (host or "").strip().lower()
    if text == "localhost":
        return True
    with suppress(ValueError):
        addr = ipaddress.ip_address(text)
        mapped = addr.ipv4_mapped if isinstance(addr, ipaddress.IPv6Address) else None
        return bool((mapped or addr).is_loopback)
    return False


def _b64d(seg: str, err: str) -> bytes:
    if not seg or len(seg) % 4 == 1 or not _B64_RE.fullmatch(seg):
        raise RedeemCodeError(err)
    raw = base64.urlsafe_b64decode((seg + "=" * ((4 - len(seg) % 4) % 4)).encode("ascii"))
    if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != seg:
        raise RedeemCodeError(err)
    return raw


def _norm_url(url: str) -> str:
    s = url.strip() if isinstance(url, str) else ""
    with suppress(ValueError):
        parsed = urlsplit(s)
        _ = parsed.port
        spaced = any(ch.isspace() for ch in s)
        scheme_ok = parsed.scheme in ("http", "https") and bool(parsed.hostname)
        if s and not spaced and scheme_ok and not parsed.query and not parsed.fragment:
            return s.rstrip("/")
    raise RedeemCodeError("服务器地址必须为合法的 http(s) 根地址")


def parse_redeem_code(text: str) -> ParsedCode:
    s = _STRIP_RE.sub("", text) if isinstance(text, str) else ""
    parts = s.split(".")
    if len(parts) != 3 or parts[0] != "G2V1":
        raise RedeemCodeError("兑换码格式无效，应为 G2V1.<地址>.<密钥>")
    try:
        url = _norm_url(_b64d(parts[1], "兑换码地址段编码无效").decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise RedeemCodeError("兑换码地址段不是有效的 UTF-8 文本") from exc
    parsed_url = urlsplit(url)
    if parsed_url.scheme != "https" and not _loopback(parsed_url.hostname or ""):
        raise RedeemCodeError("分发服务器必须使用 https://（仅本机回环地址允许 http://）")
    if len(_b64d(parts[2], "兑换码密钥段编码无效")) != 32:
        raise RedeemCodeError("兑换码密钥长度必须为 32 字节")
    return ParsedCode(url, parts[2])


def get_redeem_progress() -> dict[str, Any]:
    return dict(_PROGRESS)


def _lock() -> asyncio.Lock:
    global _LOCK, _LOCK_LOOP
    loop = asyncio.get_running_loop()
    if _LOCK is None or _LOCK_LOOP is not loop:
        _LOCK, _LOCK_LOOP = asyncio.Lock(), loop
    return _LOCK


def _client(host: str, timeout: httpx.Timeout) -> httpx.AsyncClient:
    return create_async_client(timeout=timeout, follow_redirects=False, trust_env=not _loopback(host))


def _dist_error(status: int, raw: bytes) -> HTTPException:
    message = ""
    with suppress(Exception):
        data = json.loads(raw.decode("utf-8"))
        message = data["error"].strip() if isinstance(data, dict) and isinstance(data.get("error"), str) else ""
    localized = message if _CJK_RE.search(message) else ""
    if status in (401, 403, 429):
        return HTTPException(400, localized or "兑换码无效或已过期")
    if status == 413:
        return HTTPException(413, localized or SIZE_LIMIT_EXCEEDED_DETAIL)
    return HTTPException(502, localized or f"分发服务器暂时不可用（HTTP {status}），请稍后重试。")


def _net_error(exc: BaseException, parsed: ParsedCode, host: str) -> HTTPException:
    raw = sanitize_error_detail(exc) or type(exc).__name__
    safe = raw.replace(parsed.code_secret, "***").replace(parsed.server_url, host)
    logger.warning("Redeem distribution request failed (%s): %s", host, safe)
    if isinstance(exc, httpx.TimeoutException):
        return HTTPException(502, "连接分发服务器超时，请检查网络或代理设置后重试。")
    if isinstance(exc, httpx.ConnectError):
        return HTTPException(502, "无法连接分发服务器，请检查网络连接或确认兑换码无误后重试。")
    return HTTPException(502, "与分发服务器的连接中断，请检查网络后重试。")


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


def _sidecar(part: Path) -> Path:
    return part.with_name(part.name + ".json")


def _owner(parsed: ParsedCode) -> str:
    return hashlib.sha256(f"{parsed.server_url}\0{parsed.code_secret}".encode()).hexdigest()


def _remember(table: dict, parsed: ParsedCode, pkg: dict[str, Any], part: Path) -> None:
    # 记录也写到磁盘上（只存兑换码的哈希），关掉程序再打开后照样能续传或复用。
    table[str(pkg["id"])] = (parsed, dict(pkg))
    with suppress(OSError):
        _sidecar(part).write_text(json.dumps({"owner": _owner(parsed), "pkg": dict(pkg)}), encoding="utf-8")


def _drop_part(part: Path) -> None:
    discard_temp_file(part)
    discard_temp_file(_sidecar(part))


def _saved_record(part: Path) -> tuple[str, dict[str, Any]] | None:
    with suppress(OSError, ValueError, KeyError, TypeError):
        data = json.loads(_sidecar(part).read_text(encoding="utf-8"))
        if isinstance(data["owner"], str) and isinstance(data["pkg"], dict):
            return data["owner"], data["pkg"]
    return None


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


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest()


def _resume_total(header: str, got: int, expect: int) -> int:
    match = _RANGE_RE.fullmatch((header or "").strip())
    start, end = (int(match[1]), int(match[2])) if match else (-1, -1)
    total = (int(match[3]) if match[3] != "*" else expect) if match else 0
    if not match or start != got or end < got or (total and (end != total - 1 or (expect and total != expect))):
        raise HTTPException(502, "断点续传校验失败，请重试")
    return total or expect


class _RestartDownload(Exception):
    """The server refused to resume a partial file kept from an earlier attempt."""


async def _save_package(
    parsed: ParsedCode, host: str, pkg: dict[str, Any], part: Path, resume: tuple[Any, int] | None = None
) -> None:
    url, expect = f"{parsed.server_url}/v1/packages/{pkg['id']}", int(pkg["size"])
    digest, got = resume if resume is not None else (hashlib.sha256(), 0)
    # A partial file from an earlier attempt: the server already counted its download.
    kept, resumes = resume is not None, 0
    _PARTIAL.pop(str(pkg["id"]), None)
    handle = None
    try:
        handle = await asyncio.to_thread(part.open, "ab" if kept else "wb")
        async with _client(host, httpx.Timeout(15.0, read=60.0, write=30.0, pool=15.0)) as client:
            while True:
                headers = {"Authorization": f"Bearer {parsed.code_secret}"}
                if got:
                    headers["Range"] = f"bytes={got}-"
                try:
                    async with client.stream("GET", url, headers=headers) as resp:
                        ranged = "Range" in headers
                        if kept and resp.status_code in (200, 403, 416):
                            # Too late to resume (or nothing counted yet): start over, as a fresh download would.
                            raise _RestartDownload
                        if ranged and (resp.status_code == 429 or resp.status_code >= 500):
                            err = _dist_error(resp.status_code, await resp.aread())
                            await asyncio.to_thread(_remember, _PARTIAL, parsed, pkg, part)
                            raise err
                        if (not ranged and resp.status_code != 200) or (ranged and resp.status_code in (401, 403, 429)):
                            raise _dist_error(resp.status_code, await resp.aread())
                        if ranged and resp.status_code != 206:
                            raise HTTPException(502, "断点续传校验失败，请重试")
                        kept = False
                        length = (resp.headers.get("content-length") or "").strip()
                        total = (
                            _resume_total(resp.headers.get("content-range") or "", got, expect)
                            if ranged
                            else (expect or (int(length) if length.isdigit() else 0))
                        )
                        async for chunk in resp.aiter_bytes(65536):
                            if got + len(chunk) > MAX_IMPORT_BYTES:
                                raise HTTPException(413, SIZE_LIMIT_EXCEEDED_DETAIL)
                            if chunk:
                                await asyncio.to_thread(handle.write, chunk)
                                digest.update(chunk)
                                got += len(chunk)
                                _PROGRESS.update(phase="download", done=got, total=total, name=str(pkg["name"]))
                        if expect and got < expect:
                            raise httpx.RemoteProtocolError("short")
                        break
                except _RestartDownload:
                    logger.info("Redeem partial not resumable host=%s package_id=%s", host, pkg["id"])
                    await asyncio.to_thread(handle.close)
                    handle = await asyncio.to_thread(part.open, "wb")
                    digest, got, kept, resumes = hashlib.sha256(), 0, False, 0
                    _PROGRESS.update(phase="download", done=0, total=expect, name=str(pkg["name"]))
                except httpx.HTTPError as exc:
                    if not (got and resumes < 3):
                        if got:
                            # The server counted this download; keep the bytes so retrying resumes them.
                            await asyncio.to_thread(_remember, _PARTIAL, parsed, pkg, part)
                        raise _net_error(exc, parsed, host) from exc
                    resumes += 1
                    logger.warning("Redeem resume=%d host=%s package_id=%s", resumes, host, pkg["id"])
        await asyncio.to_thread(handle.close)
    except OSError as exc:
        _PARTIAL.pop(str(pkg["id"]), None)
        if handle is not None:
            with suppress(OSError):
                await asyncio.to_thread(handle.close)
        await asyncio.to_thread(_drop_part, part)
        if storage_msg := describe_storage_error(exc):
            raise HTTPException(507, storage_msg) from exc
        raise
    finally:
        if handle is not None and not handle.closed:
            with suppress(OSError):
                await asyncio.to_thread(handle.close)
    if digest.hexdigest() != pkg["sha256"]:
        raise HTTPException(502, "下载的文件校验失败，请重试")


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
                await _save_package(parsed, host, pkg, part, resume)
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
