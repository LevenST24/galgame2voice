"""Unit tests for the pure-stdlib streaming multipart/form-data parser."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from pathlib import Path

from fastapi import HTTPException
import pytest
from starlette.datastructures import Headers

from galgame2voice.services import multipart_upload
from galgame2voice.services.multipart_upload import parse_multipart_upload

_BOUNDARY = "TESTBOUND"


class _FakeRequest:
    def __init__(
        self,
        chunks: Sequence[bytes],
        *,
        content_type: str = f"multipart/form-data; boundary={_BOUNDARY}",
        content_length: int | None = None,
    ) -> None:
        raw_headers: dict[str, str] = {"content-type": content_type}
        if content_length is not None:
            raw_headers["content-length"] = str(content_length)
        self.headers = Headers(raw_headers)
        self._chunks = list(chunks)

    async def stream(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


def _build_field_part(name: str, value: bytes, *, eol: bytes = b"\r\n", boundary: str = _BOUNDARY) -> bytes:
    b = boundary.encode("ascii")
    return (
        b"--"
        + b
        + eol
        + f'Content-Disposition: form-data; name="{name}"'.encode()
        + eol
        + eol
        + value
        + eol
    )


def _build_file_part(
    name: str,
    filename: str,
    data: bytes,
    *,
    content_type: str = "application/octet-stream",
    eol: bytes = b"\r\n",
    boundary: str = _BOUNDARY,
    extra_headers: Sequence[bytes] = (),
) -> bytes:
    b = boundary.encode("ascii")
    header_lines = [
        f'Content-Disposition: form-data; name="{name}"; filename="{filename}"'.encode(),
        f"Content-Type: {content_type}".encode(),
        *extra_headers,
    ]
    return b"--" + b + eol + eol.join(header_lines) + eol + eol + data + eol


def _build_end(*, eol: bytes = b"\r\n", boundary: str = _BOUNDARY) -> bytes:
    return b"--" + boundary.encode("ascii") + b"--" + eol


def _split_chunks(data: bytes, size: int) -> list[bytes]:
    return [data[i : i + size] for i in range(0, len(data), size)]


def _dir_entries(path: Path) -> list[str]:
    if not path.exists():
        return []
    return sorted(p.name for p in path.iterdir())


@pytest.mark.asyncio
async def test_normal_crlf_request(tmp_path: Path) -> None:
    dest = tmp_path / "up"
    body = (
        _build_field_part("name", "星野 凛".encode("utf-8"), eol=b"\r\n")
        + _build_field_part("note", "你好\r\n世界".encode("utf-8"), eol=b"\r\n")
        + _build_file_part("portrait", "hero.png", b"\x89PNG\r\n\x1a\nDATA", content_type="image/png", eol=b"\r\n")
        + _build_end(eol=b"\r\n")
    )
    payload = await parse_multipart_upload(_FakeRequest([body]), dest)
    assert payload.fields == {"name": "星野 凛", "note": "你好\r\n世界"}
    assert list(payload.files) == ["portrait"]
    part = payload.files["portrait"]
    assert part.filename == "hero.png"
    assert part.content_type == "image/png"
    assert part.size_bytes == len(b"\x89PNG\r\n\x1a\nDATA")
    assert part.path.read_bytes() == b"\x89PNG\r\n\x1a\nDATA"


@pytest.mark.asyncio
async def test_normal_lf_request(tmp_path: Path) -> None:
    dest = tmp_path / "up"
    body = (
        _build_field_part("name", "水月 遥".encode("utf-8"), eol=b"\n")
        + _build_file_part("audio", "clip.wav", b"RIFF\nWAVE\nDATA", content_type="audio/wav", eol=b"\n")
        + _build_end(eol=b"\n")
    )
    payload = await parse_multipart_upload(_FakeRequest([body]), dest)
    assert payload.fields == {"name": "水月 遥"}
    part = payload.files["audio"]
    assert part.filename == "clip.wav"
    assert part.path.read_bytes() == b"RIFF\nWAVE\nDATA"


@pytest.mark.asyncio
async def test_boundary_split_across_chunks(tmp_path: Path) -> None:
    dest = tmp_path / "up"
    file_bytes = b"0123456789\r\n--TESTBOUNDx\r\nabcdef"
    body = (
        _build_field_part("a", b"hello", eol=b"\r\n")
        + _build_file_part("f", "split.bin", file_bytes, eol=b"\r\n")
        + _build_end(eol=b"\r\n")
    )
    # 3-byte chunks split every delimiter, header separator, and closing boundary.
    payload = await parse_multipart_upload(_FakeRequest(_split_chunks(body, 3)), dest)
    assert payload.fields == {"a": "hello"}
    assert payload.files["f"].path.read_bytes() == file_bytes


@pytest.mark.asyncio
async def test_missing_closing_boundary_422_and_cleanup(tmp_path: Path) -> None:
    dest = tmp_path / "up"
    body = _build_file_part("f", "partial.bin", b"some bytes", eol=b"\r\n")
    with pytest.raises(HTTPException) as exc_info:
        await parse_multipart_upload(_FakeRequest([body]), dest)
    assert exc_info.value.status_code == 422
    assert _dir_entries(dest) == []


@pytest.mark.asyncio
async def test_empty_file_part(tmp_path: Path) -> None:
    dest = tmp_path / "up"
    body = _build_file_part("empty", "empty.wav", b"", eol=b"\r\n") + _build_end(eol=b"\r\n")
    payload = await parse_multipart_upload(_FakeRequest([body]), dest)
    part = payload.files["empty"]
    assert part.size_bytes == 0
    assert part.path.read_bytes() == b""


@pytest.mark.asyncio
async def test_large_file_and_total_size_limit_413(tmp_path: Path) -> None:
    # Multi-MiB file within limit streams cleanly.
    dest_ok = tmp_path / "ok"
    large_data = b"A" * (2 * 1024 * 1024 + 137)
    body_ok = _build_file_part("big", "big.bin", large_data, eol=b"\r\n") + _build_end(eol=b"\r\n")
    payload = await parse_multipart_upload(
        _FakeRequest(_split_chunks(body_ok, 64 * 1024), content_length=len(body_ok)),
        dest_ok,
        max_total_bytes=4 * 1024 * 1024,
    )
    assert payload.files["big"].size_bytes == len(large_data)
    assert payload.files["big"].path.read_bytes() == large_data

    # Content-Length exceeding max_total_bytes fails fast with 413.
    dest_cl = tmp_path / "cl"
    with pytest.raises(HTTPException) as exc_cl:
        await parse_multipart_upload(
            _FakeRequest([], content_length=2048),
            dest_cl,
            max_total_bytes=1024,
        )
    assert exc_cl.value.status_code == 413
    assert _dir_entries(dest_cl) == []

    # Streaming past max_total_bytes without Content-Length returns 413 and cleans temp files.
    dest_stream = tmp_path / "stream"
    over_body = _build_file_part("big", "big.bin", b"B" * 2048, eol=b"\r\n") + _build_end(eol=b"\r\n")
    with pytest.raises(HTTPException) as exc_stream:
        await parse_multipart_upload(
            _FakeRequest(_split_chunks(over_body, 512)),
            dest_stream,
            max_total_bytes=1024,
        )
    assert exc_stream.value.status_code == 413
    assert _dir_entries(dest_stream) == []

    # Text field exceeding max_text_bytes returns 422 and cleans temp files.
    dest_text = tmp_path / "text"
    big_text_body = (
        _build_file_part("f", "ok.bin", b"123", eol=b"\r\n")
        + _build_field_part("desc", b"x" * 200, eol=b"\r\n")
        + _build_end(eol=b"\r\n")
    )
    with pytest.raises(HTTPException) as exc_text:
        await parse_multipart_upload(_FakeRequest([big_text_body]), dest_text, max_text_bytes=100)
    assert exc_text.value.status_code == 422
    assert _dir_entries(dest_text) == []


@pytest.mark.asyncio
async def test_crlf_request_ignores_lf_boundary_inside_file_body(tmp_path: Path) -> None:
    """Bug 2: in a CRLF request, embedded \\n--BOUNDARY\\r\\n inside a file must not split the part."""
    dest = tmp_path / "up"
    file_data = b"head\n--TESTBOUND\r\nmiddle"
    prefix = (
        b"--TESTBOUND\r\n"
        b'Content-Disposition: form-data; name="file"; filename="tricky.bin"\r\n'
        b"Content-Type: application/octet-stream\r\n"
        b"\r\n"
    )
    chunk1 = prefix + file_data
    chunk2 = b"\r\n--TESTBOUND--\r\n"
    payload = await parse_multipart_upload(_FakeRequest([chunk1, chunk2]), dest)
    assert payload.files["file"].path.read_bytes() == file_data


@pytest.mark.asyncio
async def test_oversized_part_header_422_single_and_two_chunks(tmp_path: Path) -> None:
    """Bug 3: part headers larger than 64 KiB must be rejected whether arriving in one chunk or two."""
    dest_one = tmp_path / "one"
    big_header = b"X-Pad: " + (b"a" * 70_000)
    body = _build_file_part("f", "ok.bin", b"123", extra_headers=[big_header]) + _build_end()
    with pytest.raises(HTTPException) as exc_one:
        await parse_multipart_upload(_FakeRequest([body]), dest_one)
    assert exc_one.value.status_code == 422
    assert _dir_entries(dest_one) == []

    dest_two = tmp_path / "two"
    c1 = b"--TESTBOUND\r\nContent-Disposition: form-data; name=\"f\"; filename=\"ok.bin\"\r\nX-Pad: " + (b"a" * 40_000)
    c2 = (b"a" * 35_000) + b"\r\n\r\n123\r\n--TESTBOUND--\r\n"
    with pytest.raises(HTTPException) as exc_two:
        await parse_multipart_upload(_FakeRequest([c1, c2]), dest_two)
    assert exc_two.value.status_code == 422
    assert _dir_entries(dest_two) == []


@pytest.mark.asyncio
async def test_max_parts_exceeded_422_cleans_temp_dir(tmp_path: Path) -> None:
    """Bug 4a: exceeding max_parts (explicit or default) returns 422 and removes all temp files."""
    dest_explicit = tmp_path / "explicit"
    body_explicit = b"".join(_build_file_part(f"f{i}", f"f{i}.bin", b"x") for i in range(4)) + _build_end()
    with pytest.raises(HTTPException) as exc_explicit:
        await parse_multipart_upload(_FakeRequest([body_explicit]), dest_explicit, max_parts=3)
    assert exc_explicit.value.status_code == 422
    assert _dir_entries(dest_explicit) == []

    dest_default = tmp_path / "default"
    body_default = b"".join(_build_file_part(f"f{i}", f"f{i}.bin", b"x") for i in range(300)) + _build_end()
    with pytest.raises(HTTPException) as exc_default:
        await parse_multipart_upload(_FakeRequest([body_default]), dest_default)
    assert exc_default.value.status_code == 422
    assert _dir_entries(dest_default) == []


@pytest.mark.asyncio
async def test_duplicate_field_names_422_cleans_temp_dir(tmp_path: Path) -> None:
    """Bug 4b: duplicate text, duplicate file, or colliding text+file field names return 422 and clean up."""
    # Duplicate text field after a file part was already written
    dest_text = tmp_path / "dup_text"
    body_text = (
        _build_file_part("portrait", "a.png", b"pngbytes")
        + _build_field_part("name", b"first")
        + _build_field_part("name", b"second")
        + _build_end()
    )
    with pytest.raises(HTTPException) as exc_text:
        await parse_multipart_upload(_FakeRequest([body_text]), dest_text)
    assert exc_text.value.status_code == 422
    assert _dir_entries(dest_text) == []

    # Duplicate file field
    dest_file = tmp_path / "dup_file"
    body_file = (
        _build_file_part("portrait", "a.png", b"first")
        + _build_file_part("portrait", "b.png", b"second")
        + _build_end()
    )
    with pytest.raises(HTTPException) as exc_file:
        await parse_multipart_upload(_FakeRequest([body_file]), dest_file)
    assert exc_file.value.status_code == 422
    assert _dir_entries(dest_file) == []

    # Text field and file field with the same name
    dest_mixed = tmp_path / "dup_mixed"
    body_mixed = (
        _build_field_part("item", b"text")
        + _build_file_part("item", "item.bin", b"bytes")
        + _build_end()
    )
    with pytest.raises(HTTPException) as exc_mixed:
        await parse_multipart_upload(_FakeRequest([body_mixed]), dest_mixed)
    assert exc_mixed.value.status_code == 422
    assert _dir_entries(dest_mixed) == []


@pytest.mark.asyncio
async def test_boundary_trailing_lwsp_first_part(tmp_path: Path) -> None:
    """Fix 1: RFC 2046 transport-padding (spaces/tabs) on the first boundary must not drop the part."""
    raw = (
        b'--TESTBOUND \t\r\nContent-Disposition: form-data; name="a"\r\n\r\n1\r\n'
        b"--TESTBOUND--\r\n"
    )
    payload = await parse_multipart_upload(_FakeRequest([raw]), tmp_path / "up")
    assert payload.fields == {"a": "1"}


@pytest.mark.asyncio
async def test_boundary_trailing_lwsp_middle_part(tmp_path: Path) -> None:
    """Fix 1: RFC 2046 transport-padding on a middle boundary must not merge the next part into the previous body."""
    raw = (
        b'--TESTBOUND\r\nContent-Disposition: form-data; name="a"\r\n\r\n1\r\n'
        b'--TESTBOUND   \r\nContent-Disposition: form-data; name="b"\r\n\r\n2\r\n'
        b"--TESTBOUND--\r\n"
    )
    payload = await parse_multipart_upload(_FakeRequest([raw]), tmp_path / "up")
    assert payload.fields == {"a": "1", "b": "2"}


@pytest.mark.asyncio
async def test_boundary_trailing_lwsp_split_across_chunks(tmp_path: Path) -> None:
    """Fix 1: LWSP padding split across chunk boundaries and false-positive non-EOL suffix."""
    # First boundary padding split across chunks, middle boundary after file part split across chunks,
    # and embedded \r\n--TESTBOUND  abc staying inside the file body.
    file_bytes = b"before\r\n--TESTBOUND  abc\r\nafter"
    chunks_first = [
        b"--TESTBOUND ",
        b"\t ",
        b'\r\nContent-Disposition: form-data; name="f"; filename="p.bin"\r\n\r\n',
        b"before\r\n--TESTBOUND ",
        b" abc\r\nafter",
        b"\r\n--TESTBOUND \t",
        b" \r\n",
        b'Content-Disposition: form-data; name="b"\r\n\r\n2\r\n',
        b"--TESTBOUND  --",
    ]
    payload = await parse_multipart_upload(_FakeRequest(chunks_first), tmp_path / "split")
    assert payload.fields == {"b": "2"}
    assert payload.files["f"].path.read_bytes() == file_bytes

    # Also test 1-byte chunks for full split coverage
    raw_all = b"".join(chunks_first)
    payload_1b = await parse_multipart_upload(_FakeRequest(_split_chunks(raw_all, 1)), tmp_path / "split1b")
    assert payload_1b.fields == {"b": "2"}
    assert payload_1b.files["f"].path.read_bytes() == file_bytes


@pytest.mark.asyncio
async def test_boundary_trailing_lwsp_lf_request(tmp_path: Path) -> None:
    """Fix 1: LF-delimited request with trailing spaces/tabs after first and middle boundaries."""
    raw = (
        b'--TESTBOUND \t \nContent-Disposition: form-data; name="a"\n\n1\n'
        b'--TESTBOUND\t  \nContent-Disposition: form-data; name="b"\n\n2\n'
        b"--TESTBOUND--\n"
    )
    payload = await parse_multipart_upload(_FakeRequest([raw]), tmp_path / "lf")
    assert payload.fields == {"a": "1", "b": "2"}


@pytest.mark.asyncio
async def test_long_blank_run_after_boundary_is_part_content(tmp_path: Path) -> None:
    """A long run of blanks after a boundary look-alike stays in the file and is never buffered whole."""
    blanks = b" " * (256 * 1024)
    file_bytes = b"head\r\n--TESTBOUND" + blanks + b"\r\ntail"
    body = _build_file_part("f", "a.bin", file_bytes) + _build_field_part("b", b"2") + _build_end()

    longest_buffer = 0
    original = multipart_upload._scan_boundary_suffix

    def spy(buf: bytearray, after: int, *, expected_eol: bytes | None) -> tuple[str, int, bytes]:
        nonlocal longest_buffer
        longest_buffer = max(longest_buffer, len(buf))
        return original(buf, after, expected_eol=expected_eol)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(multipart_upload, "_scan_boundary_suffix", spy)
        payload = await parse_multipart_upload(_FakeRequest(_split_chunks(body, 4096)), tmp_path / "up")

    assert payload.files["f"].path.read_bytes() == file_bytes
    assert payload.fields == {"b": "2"}
    assert longest_buffer < 16 * 1024


@pytest.mark.asyncio
async def test_headerless_part_422_and_cleanup(tmp_path: Path) -> None:
    """Fix 2: a boundary followed immediately by an empty line (no headers) returns 422 and clears temp files."""
    expected_detail = "请求表单缺少字段说明，无法解析"

    # Headerless part followed by a normal part
    dest1 = tmp_path / "hl1"
    raw1 = (
        b"--TESTBOUND\r\n\r\nxxx\r\n"
        b'--TESTBOUND\r\nContent-Disposition: form-data; name="a"\r\n\r\n1\r\n'
        b"--TESTBOUND--\r\n"
    )
    with pytest.raises(HTTPException) as exc1:
        await parse_multipart_upload(_FakeRequest([raw1]), dest1)
    assert exc1.value.status_code == 422
    assert expected_detail in str(exc1.value.detail)
    assert _dir_entries(dest1) == []

    # File part written before headerless part -> temp file must be cleaned up
    dest2 = tmp_path / "hl2"
    raw2 = (
        _build_file_part("f", "a.bin", b"payload-data")
        + b"--TESTBOUND\r\n\r\nxxx\r\n"
        + _build_field_part("a", b"1")
        + _build_end()
    )
    with pytest.raises(HTTPException) as exc2:
        await parse_multipart_upload(_FakeRequest([raw2]), dest2)
    assert exc2.value.status_code == 422
    assert expected_detail in str(exc2.value.detail)
    assert _dir_entries(dest2) == []

    # Empty line CRLF split across chunks
    dest3 = tmp_path / "hl3"
    chunks3 = [
        _build_file_part("f", "a.bin", b"payload-data"),
        b"--TESTBOUND\r\n\r",
        b'\nxxx\r\n--TESTBOUND\r\nContent-Disposition: form-data; name="a"\r\n\r\n1\r\n--TESTBOUND--\r\n',
    ]
    with pytest.raises(HTTPException) as exc3:
        await parse_multipart_upload(_FakeRequest(chunks3), dest3)
    assert exc3.value.status_code == 422
    assert expected_detail in str(exc3.value.detail)
    assert _dir_entries(dest3) == []

    # LF variant
    dest4 = tmp_path / "hl4"
    raw4 = (
        b"--TESTBOUND\n\nxxx\n"
        b'--TESTBOUND\nContent-Disposition: form-data; name="a"\n\n1\n'
        b"--TESTBOUND--\n"
    )
    with pytest.raises(HTTPException) as exc4:
        await parse_multipart_upload(_FakeRequest([raw4]), dest4)
    assert exc4.value.status_code == 422
    assert expected_detail in str(exc4.value.detail)
    assert _dir_entries(dest4) == []
