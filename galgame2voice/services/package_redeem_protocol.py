"""Redeem code parsing, error mapping, and file/range helpers."""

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
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException
import httpx

from galgame2voice.services.character_package_import import (
    MAX_IMPORT_BYTES,
    SIZE_LIMIT_EXCEEDED_DETAIL,
    discard_temp_file,
)
from galgame2voice.utils.http_client import create_async_client
from galgame2voice.utils.logger import describe_storage_error, sanitize_error_detail

logger = logging.getLogger("galgame2voice.services.package_redeem")
_B64_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_RANGE_RE = re.compile(r"^bytes (\d+)-(\d+)/(\d+|\*)$")
_STRIP_RE = re.compile(r"[\s\u200b\u200c\u200d\u2060\ufeff]+")
_CJK_RE = re.compile(r"[\u3400-\u9fff]")
ParsedCode = namedtuple("ParsedCode", ("server_url", "code_secret"))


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


def _client(host: str, timeout: httpx.Timeout) -> httpx.AsyncClient:
    return create_async_client(timeout=timeout, follow_redirects=False, trust_env=not _loopback(host))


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


class _RestartDownload(Exception):
    """The server refused to resume a partial file kept from an earlier attempt."""


async def _save_package(
    parsed: ParsedCode,
    host: str,
    pkg: dict[str, Any],
    part: Path,
    resume: tuple[Any, int] | None = None,
    *,
    partial_table: dict[str, Any],
    progress: dict[str, Any],
) -> None:
    url, expect = f"{parsed.server_url}/v1/packages/{pkg['id']}", int(pkg["size"])
    digest, got = resume if resume is not None else (hashlib.sha256(), 0)
    # A partial file from an earlier attempt: the server already counted its download.
    kept, resumes = resume is not None, 0
    partial_table.pop(str(pkg["id"]), None)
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
                            await asyncio.to_thread(_remember, partial_table, parsed, pkg, part)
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
                                progress.update(phase="download", done=got, total=total, name=str(pkg["name"]))
                        if expect and got < expect:
                            raise httpx.RemoteProtocolError("short")
                        break
                except _RestartDownload:
                    logger.info("Redeem partial not resumable host=%s package_id=%s", host, pkg["id"])
                    await asyncio.to_thread(handle.close)
                    handle = await asyncio.to_thread(part.open, "wb")
                    digest, got, kept, resumes = hashlib.sha256(), 0, False, 0
                    progress.update(phase="download", done=0, total=expect, name=str(pkg["name"]))
                except httpx.HTTPError as exc:
                    if not (got and resumes < 3):
                        if got:
                            # The server counted this download; keep the bytes so retrying resumes them.
                            await asyncio.to_thread(_remember, partial_table, parsed, pkg, part)
                        raise _net_error(exc, parsed, host) from exc
                    resumes += 1
                    logger.warning("Redeem resume=%d host=%s package_id=%s", resumes, host, pkg["id"])
        await asyncio.to_thread(handle.close)
    except OSError as exc:
        partial_table.pop(str(pkg["id"]), None)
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
