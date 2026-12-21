"""Pure-stdlib streaming multipart/form-data parser for file upload endpoints.

Avoids requiring ``python-multipart`` while bounding memory usage by streaming
uploaded file parts directly to disk inside a caller-managed temp directory.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from email.parser import BytesHeaderParser
from email.policy import HTTP as HTTP_POLICY
from pathlib import Path
from typing import BinaryIO
from urllib.parse import unquote

from fastapi import HTTPException, Request

_DEFAULT_MAX_TOTAL_BYTES = 128 * 1024 * 1024  # 128 MiB
_DEFAULT_MAX_TEXT_BYTES = 256 * 1024  # 256 KiB
_DEFAULT_MAX_PARTS = 256
_HEADER_MAX_BYTES = 64 * 1024
_MAX_BOUNDARY_PADDING = 1024
_HEADER_PARSER = BytesHeaderParser(policy=HTTP_POLICY)


def _size_limit_exceeded_detail(max_total_bytes: int) -> str:
    """Formats a 413 message matching character_archive_extract.SIZE_LIMIT_EXCEEDED_DETAIL phrasing."""
    if max_total_bytes >= 1024 * 1024 and max_total_bytes % (1024 * 1024) == 0:
        limit_text = f"{max_total_bytes // (1024 * 1024)} MiB"
    elif max_total_bytes >= 1024 and max_total_bytes % 1024 == 0:
        limit_text = f"{max_total_bytes // 1024} KiB"
    else:
        limit_text = f"{max_total_bytes} 字节"
    return f"上传内容过大（上限 {limit_text}），请精简后重试。"


@dataclass(frozen=True)
class UploadedPart:
    """Single uploaded file part saved to disk under the staging directory."""

    field_name: str
    filename: str
    content_type: str
    path: Path
    size_bytes: int


@dataclass
class MultipartPayload:
    """Parsed multipart/form-data fields and file parts."""

    fields: dict[str, str] = field(default_factory=dict)
    files: dict[str, UploadedPart] = field(default_factory=dict)
    file_list: list[UploadedPart] = field(default_factory=list)


def _extract_boundary(content_type: str) -> bytes:
    raw = (content_type or "").strip()
    if not raw:
        raise HTTPException(422, "请求格式必须是 multipart/form-data")
    msg = _HEADER_PARSER.parsebytes(f"Content-Type: {raw}\r\n\r\n".encode("latin-1", errors="replace"))
    if msg.get_content_type().lower() != "multipart/form-data":
        raise HTTPException(422, "请求格式必须是 multipart/form-data")
    boundary = msg.get_boundary()
    if not boundary or not boundary.strip():
        raise HTTPException(422, "请求格式必须是 multipart/form-data（缺少 boundary）")
    return boundary.encode("latin-1", errors="replace")


def _parse_part_headers(header_bytes: bytes) -> tuple[str, str | None, str]:
    msg = _HEADER_PARSER.parsebytes(header_bytes + b"\r\n\r\n")
    raw_disp = msg.get("Content-Disposition")
    if not raw_disp:
        return "", None, ""
    name = msg.get_param("name", header="Content-Disposition")
    filename = msg.get_param("filename", header="Content-Disposition")
    field_name = _decode_param_value(name)
    file_name = _decode_param_value(filename) if filename is not None else None
    part_ct = msg.get_content_type() or "application/octet-stream"
    return field_name, file_name, part_ct


def _decode_param_value(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, tuple) and len(value) == 3:
        charset, _lang, raw_val = value
        enc = charset or "utf-8"
        if isinstance(raw_val, bytes):
            return raw_val.decode(enc, errors="replace")
        return unquote(str(raw_val), encoding=enc, errors="replace")
    return str(value)


class _PartSink:
    """Streams one part body either into a temp file or a bounded text buffer."""

    def __init__(
        self,
        *,
        field_name: str,
        filename: str | None,
        content_type: str,
        dest_dir: Path,
        part_index: int,
        max_text_bytes: int,
        created_files: list[Path],
    ) -> None:
        self.field_name = field_name
        self.filename = filename
        self.content_type = content_type
        self.max_text_bytes = max_text_bytes
        self.size_bytes = 0
        self._buf = bytearray()
        self._fh: BinaryIO | None = None
        self.path: Path | None = None
        if filename is not None and field_name:
            self.path = dest_dir / f"part_{part_index:04d}.bin"
            self._fh = self.path.open("wb")
            created_files.append(self.path)

    def write(self, data: bytes) -> None:
        if not data:
            return
        self.size_bytes += len(data)
        if self._fh is not None:
            self._fh.write(data)
            return
        if not self.field_name:
            return
        if self.size_bytes > self.max_text_bytes:
            raise HTTPException(422, f"文本字段「{self.field_name or 'unknown'}」内容过长")
        self._buf.extend(data)

    def finish(self, payload: MultipartPayload) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None
            if self.path is not None and self.field_name:
                part = UploadedPart(
                    field_name=self.field_name,
                    filename=self.filename or "",
                    content_type=self.content_type,
                    path=self.path,
                    size_bytes=self.size_bytes,
                )
                payload.files[self.field_name] = part
                payload.file_list.append(part)
        elif self.field_name:
            try:
                text = self._buf.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise HTTPException(422, f"文本字段「{self.field_name}」不是有效的 UTF-8 编码") from exc
            payload.fields[self.field_name] = text

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


def _cleanup_created_files(sink: object, created_files: list[Path]) -> None:
    if isinstance(sink, _PartSink):
        sink.close()
    for path in created_files:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _scan_boundary_suffix(
    buf: bytearray,
    after: int,
    *,
    expected_eol: bytes | None,
) -> tuple[str, int, bytes]:
    """Scans optional RFC 2046 transport-padding (SP/HTAB) after a boundary token.

    Returns ``(status, consume_end, detected_eol)`` where ``status`` is one of
    ``"need_more"``, ``"end"``, ``"next"``, or ``"mismatch"``.
    """
    pos = after
    buf_len = len(buf)
    while pos < buf_len and buf[pos] in (0x20, 0x09):
        pos += 1
        if pos - after > _MAX_BOUNDARY_PADDING:
            # Too long for a delimiter line. Waiting for its end would keep the whole run in memory
            # and rescan it for every chunk, so treat it as ordinary part content.
            return ("mismatch", pos, b"")
    if pos >= buf_len:
        return ("need_more", pos, b"")
    first = buf[pos]
    if first == 0x2D:  # b"-"
        if buf_len < pos + 2:
            return ("need_more", pos, b"")
        if buf[pos : pos + 2] == b"--":
            return ("end", pos + 2, b"")
        return ("mismatch", pos, b"")
    if expected_eol is None:
        if first == 0x0D:  # b"\r"
            if buf_len < pos + 2:
                return ("need_more", pos, b"")
            if buf[pos : pos + 2] == b"\r\n":
                return ("next", pos + 2, b"\r\n")
            return ("mismatch", pos, b"")
        if first == 0x0A:  # b"\n"
            return ("next", pos + 1, b"\n")
        return ("mismatch", pos, b"")
    if expected_eol == b"\r\n":
        if first == 0x0D:
            if buf_len < pos + 2:
                return ("need_more", pos, b"")
            if buf[pos : pos + 2] == b"\r\n":
                return ("next", pos + 2, b"\r\n")
        return ("mismatch", pos, b"")
    if expected_eol == b"\n":
        if first == 0x0A:
            return ("next", pos + 1, b"\n")
        return ("mismatch", pos, b"")
    return ("mismatch", pos, b"")


def _feed_multipart_bytes(
    state: dict[str, object],
    chunk: bytes,
    *,
    boundary_bytes: bytes,
    dest_dir: Path,
    payload: MultipartPayload,
    max_text_bytes: int,
    max_parts: int,
) -> None:
    """State-machine consumer for streamed multipart/form-data bytes."""
    buf: bytearray = state["buf"]  # type: ignore[assignment]
    buf.extend(chunk)
    delim = b"--" + boundary_bytes

    while True:
        mode = state["mode"]
        if mode == "preamble":
            idx = buf.find(delim)
            if idx == -1:
                keep = len(delim) + 2
                if len(buf) > keep:
                    del buf[:-keep]
                return
            after = idx + len(delim)
            status, consume_end, detected_eol = _scan_boundary_suffix(buf, after, expected_eol=None)
            if status == "need_more":
                if idx > 0:
                    del buf[:idx]
                return
            if status == "end":
                state["mode"] = "done"
                buf.clear()
                return
            if status == "next":
                state["line_ending"] = detected_eol
                del buf[:consume_end]
                state["mode"] = "headers"
                continue
            del buf[:consume_end]
            continue

        line_ending: bytes = state["line_ending"]  # type: ignore[assignment]

        if mode == "headers":
            if len(buf) < len(line_ending):
                return
            if buf.startswith(line_ending):
                raise HTTPException(422, "请求表单缺少字段说明，无法解析")
            header_sep = line_ending + line_ending
            sep_len = len(header_sep)
            end_idx = buf.find(header_sep)
            if end_idx == -1:
                if len(buf) > _HEADER_MAX_BYTES + sep_len:
                    raise HTTPException(422, "请求表单头过大，无法解析")
                return
            if end_idx > _HEADER_MAX_BYTES:
                raise HTTPException(422, "请求表单头过大，无法解析")
            header_bytes = bytes(buf[:end_idx])
            del buf[: end_idx + sep_len]
            field_name, filename, part_ct = _parse_part_headers(header_bytes)
            part_index = int(state["part_index"]) + 1  # type: ignore[arg-type]
            if part_index > max_parts:
                raise HTTPException(422, f"表单字段数量过多（超过 {max_parts} 个上限），无法解析")
            seen_fields: set[str] = state["seen_fields"]  # type: ignore[assignment]
            if field_name:
                if field_name in seen_fields:
                    raise HTTPException(422, f"表单字段「{field_name}」重复提交，无法解析")
                seen_fields.add(field_name)
            state["part_index"] = part_index
            created_files: list[Path] = state["created_files"]  # type: ignore[assignment]
            state["sink"] = _PartSink(
                field_name=field_name,
                filename=filename,
                content_type=part_ct,
                dest_dir=dest_dir,
                part_index=part_index,
                max_text_bytes=max_text_bytes,
                created_files=created_files,
            )
            state["mode"] = "body"
            continue

        if mode == "body":
            sink: _PartSink = state["sink"]  # type: ignore[assignment]
            body_delim = line_ending + delim
            idx = buf.find(body_delim)
            if idx == -1:
                keep = len(body_delim) + 2
                if len(buf) > keep:
                    sink.write(bytes(buf[:-keep]))
                    del buf[:-keep]
                return
            after = idx + len(body_delim)
            status, consume_end, _ = _scan_boundary_suffix(buf, after, expected_eol=line_ending)
            if status == "need_more":
                if idx > 0:
                    sink.write(bytes(buf[:idx]))
                    del buf[:idx]
                return
            if status == "end":
                sink.write(bytes(buf[:idx]))
                sink.finish(payload)
                state["sink"] = None
                state["mode"] = "done"
                buf.clear()
                return
            if status == "next":
                sink.write(bytes(buf[:idx]))
                sink.finish(payload)
                state["sink"] = None
                del buf[:consume_end]
                state["mode"] = "headers"
                continue
            # False positive boundary prefix inside binary payload.
            sink.write(bytes(buf[:consume_end]))
            del buf[:consume_end]
            continue

        return


async def parse_multipart_upload(
    request: Request,
    dest_dir: Path,
    *,
    max_total_bytes: int = _DEFAULT_MAX_TOTAL_BYTES,
    max_text_bytes: int = _DEFAULT_MAX_TEXT_BYTES,
    max_parts: int = _DEFAULT_MAX_PARTS,
) -> MultipartPayload:
    """Streams a multipart/form-data request into ``dest_dir`` using Python stdlib only."""
    if max_parts < 1:
        raise ValueError("max_parts must be >= 1")
    boundary_bytes = _extract_boundary(request.headers.get("content-type", ""))
    raw_cl = (request.headers.get("content-length") or "").strip()
    if raw_cl.isdigit() and int(raw_cl) > max_total_bytes:
        raise HTTPException(413, _size_limit_exceeded_detail(max_total_bytes))

    await asyncio.to_thread(dest_dir.mkdir, parents=True, exist_ok=True)
    payload = MultipartPayload()
    created_files: list[Path] = []
    state: dict[str, object] = {
        "mode": "preamble",
        "buf": bytearray(),
        "line_ending": b"\r\n",
        "part_index": 0,
        "seen_fields": set(),
        "created_files": created_files,
        "sink": None,
    }
    total_bytes = 0
    completed = False
    try:
        async for chunk in request.stream():
            total_bytes += len(chunk)
            if total_bytes > max_total_bytes:
                raise HTTPException(413, _size_limit_exceeded_detail(max_total_bytes))
            if chunk:
                await asyncio.to_thread(
                    _feed_multipart_bytes,
                    state,
                    chunk,
                    boundary_bytes=boundary_bytes,
                    dest_dir=dest_dir,
                    payload=payload,
                    max_text_bytes=max_text_bytes,
                    max_parts=max_parts,
                )
            if state["mode"] == "done":
                break
        if state["mode"] != "done":
            raise HTTPException(422, "上传数据不完整，未能找到表单结束边界")
        completed = True
        return payload
    finally:
        if completed:
            sink = state.get("sink")
            if isinstance(sink, _PartSink):
                sink.close()
        else:
            await asyncio.to_thread(_cleanup_created_files, state.get("sink"), created_files)


__all__ = ["MultipartPayload", "UploadedPart", "parse_multipart_upload"]
