"""Unit and stress tests for SSE framing and keepalive formatting."""

import json

import pytest

from galgame2voice.utils.sse import format_sse_frame


def test_format_sse_frame_keepalive_variants() -> None:
    """Keepalive events and comment dicts format as SSE comment frames."""
    assert format_sse_frame({"event": ":keep-alive"}) == ": keep-alive\n\n"
    assert format_sse_frame({"comment": ": ping\n\n"}) == ": ping\n\n"
    assert format_sse_frame({"event": ":keep-alive", "comment": ": custom\n\n"}) == ": custom\n\n"
    assert format_sse_frame(": raw-keepalive\n\n") == ": raw-keepalive\n\n"


def test_format_sse_frame_defaults_and_structure() -> None:
    """Standard event dicts default to event=message and data={}."""
    frame = format_sse_frame({})
    assert frame == "event: message\ndata: {}\n\n"

    frame = format_sse_frame({"event": "token", "data": {"text": "hello"}})
    assert frame.startswith("event: token\ndata: ")
    assert frame.endswith("\n\n")
    payload = json.loads(frame.split("data: ", 1)[1].rstrip("\n"))
    assert payload == {"text": "hello"}


@pytest.mark.parametrize(
    "text",
    [
        "line1\nline2\nline3",
        "crlf\r\nnext\r\nend",
        "tabs\tand\rreturns",
        'quotes "double" and \\backslashes\\',
        "null\x00byte",
        "日本語と中文と한국어と🎭✨",
        "data: injected\nevent: fake\n\n",
    ],
)
def test_format_sse_frame_special_characters_and_newlines(text: str) -> None:
    """Newlines and special characters are JSON-escaped so the frame stays intact."""
    frame = format_sse_frame({"event": "chunk", "data": {"text": text}})
    assert frame.endswith("\n\n")
    lines = frame[:-2].split("\n")
    assert len(lines) == 2
    assert lines[0] == "event: chunk"
    assert lines[1].startswith("data: ")
    decoded = json.loads(lines[1][len("data: ") :])
    assert decoded["text"] == text


def test_format_sse_frame_large_payload_stress() -> None:
    """Large payloads format cleanly and round-trip without truncation."""
    large_text = "あいうえお\n" * 20_000
    large_list = [{"idx": i, "chunk": f"seg-{i}"} for i in range(1_000)]
    frame = format_sse_frame({"event": "bulk", "data": {"text": large_text, "items": large_list}})

    assert frame.startswith("event: bulk\ndata: ")
    assert frame.endswith("\n\n")
    lines = frame[:-2].split("\n")
    assert len(lines) == 2
    decoded = json.loads(lines[1][len("data: ") :])
    assert decoded["text"] == large_text
    assert len(decoded["items"]) == 1_000


def test_format_sse_frame_interleaved_keepalive_stress() -> None:
    """Interleaving hundreds of keepalive and data frames preserves framing invariants."""
    frames: list[str] = []
    for i in range(500):
        if i % 5 == 0:
            frames.append(format_sse_frame({"event": ":keep-alive"}))
        else:
            frames.append(format_sse_frame({"event": "delta", "data": {"seq": i}}))

    assert len(frames) == 500
    for i, frame in enumerate(frames):
        assert frame.endswith("\n\n")
        if i % 5 == 0:
            assert frame == ": keep-alive\n\n"
        else:
            assert frame.startswith("event: delta\ndata: ")
            payload = json.loads(frame[:-2].split("\n")[1][len("data: ") :])
            assert payload["seq"] == i
