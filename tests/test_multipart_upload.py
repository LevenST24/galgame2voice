"""The streaming upload form parser: parts arrive whole however the network cuts them, and bad forms leave no files."""

from __future__ import annotations

from pathlib import Path

from fastapi import HTTPException
import pytest
from starlette.datastructures import Headers

from galgame2voice.services.multipart_upload import parse_multipart_upload

FORM = "multipart/form-data; boundary=BOUND"
# Lines inside a file that only look like the end of the part.
TRICKY = b"0123\r\n--BOUNDx\r\nab\n--BOUND\r\ncd\r\n--BOUND  x\r\nef\r\n--BOUND" + b" " * 1100 + b"\r\n-"


async def _parse(tmp_path: Path, body: bytes, *, chunk: int = 0, content_type: str = FORM, length: int = 0, **limits):
    class Request:
        headers = Headers({"content-type": content_type, **({"content-length": str(length)} if length else {})})

        async def stream(self):
            for start in range(0, len(body), chunk or len(body) or 1):
                yield body[start:start + (chunk or len(body))]

    return await parse_multipart_upload(Request(), tmp_path / "up", **limits)


def _part(name: str, data: bytes, filename: str | None = None, *, eol: bytes = b"\r\n", padding: bytes = b"") -> bytes:
    disposition = f'Content-Disposition: form-data; name="{name}"' + (f'; filename="{filename}"' if filename else "")
    kind = [b"Content-Type: image/png"] if filename else []
    return b"--BOUND" + padding + eol + eol.join([disposition.encode(), *kind, b"", data]) + eol


END = b"--BOUND--\r\n"


@pytest.mark.parametrize("chunk", [0, 1, 3])
@pytest.mark.parametrize("padding", [b"", b" \t"])
async def test_fields_and_files_arrive_whole_however_the_body_is_cut(tmp_path, chunk, padding):
    body = _part("name", "星野 凛\r\n第二行".encode(), padding=padding) + _part("clip", TRICKY, "声.wav", padding=padding)
    body += _part("empty", b"", "empty.wav", padding=padding) + b"--BOUND" + padding + b"--"
    payload = await _parse(tmp_path, body, chunk=chunk)
    assert payload.fields == {"name": "星野 凛\r\n第二行"}
    clip, empty = payload.files["clip"], payload.files["empty"]
    assert (clip.filename, clip.content_type, clip.size_bytes) == ("声.wav", "image/png", len(TRICKY))
    assert clip.path.read_bytes() == TRICKY and empty.path.read_bytes() == b""


@pytest.mark.parametrize("chunk", [0, 1])
async def test_forms_with_plain_newlines_are_read_too(tmp_path, chunk):
    body = _part("a", b"1", eol=b"\n", padding=b" \t ") + _part("f", b"x\r\ny\nz", "f.bin", eol=b"\n") + b"--BOUND--\n"
    payload = await _parse(tmp_path, b"preamble\n" * 5 + body, chunk=chunk)
    assert payload.fields == {"a": "1"} and payload.files["f"].path.read_bytes() == b"x\r\ny\nz"


FILE = _part("f", b"B" * 2048, "f.bin")


@pytest.mark.parametrize(("status", "expected", "body", "options"), [
    (422, "", FILE, {}),  # cut off before the closing line
    (422, "", _part("f", b"x", "a")[:20], {}),
    (413, "上限 1 KiB", FILE + END, {"max_total_bytes": 1024, "chunk": 512}),
    (413, "上限 1 MiB", b"", {"max_total_bytes": 1024 * 1024, "length": 1024 * 1024 + 1}),
    (422, "「desc」内容过长", FILE + _part("desc", b"x" * 200) + END, {"max_text_bytes": 100}),
    (422, "数量过多", FILE + _part("a", b"1") + _part("b", b"2") + END, {"max_parts": 2}),
    (422, "重复", FILE + _part("a", b"1") + _part("a", b"2") + END, {}),
    (422, "重复", FILE + _part("f", b"text") + END, {}),
    (422, "缺少字段说明", FILE + b"--BOUND\r\n\r\nxxx\r\n" + END, {}),
    (422, "不是有效的 UTF-8", FILE + _part("a", b"\xff\xfe") + END, {}),
    (422, "", FILE + b"--BOUND\r\nX-Pad: " + b"a" * 70_000 + b"\r\n\r\n1\r\n" + END, {"chunk": 40_000}),
    (422, "请求格式必须是", FILE + END, {"content_type": "application/json"}),
    (422, "缺少 boundary", FILE + END, {"content_type": "multipart/form-data"}),
])
async def test_a_bad_form_is_refused_and_leaves_no_files(tmp_path, status, expected, body, options):
    with pytest.raises(HTTPException) as caught:
        await _parse(tmp_path, body, **options)
    assert caught.value.status_code == status and expected in caught.value.detail, caught.value.detail
    assert not (tmp_path / "up").exists() or list((tmp_path / "up").iterdir()) == []
