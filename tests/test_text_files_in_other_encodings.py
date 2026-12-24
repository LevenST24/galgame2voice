"""Persona and settings files saved by a Chinese Windows editor still open as readable text."""
import pytest

from galgame2voice.text_encoding import decode_text


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "gb18030", "utf-16"])
def test_a_text_file_saved_in_a_windows_encoding_is_readable(encoding):
    assert decode_text("你是夏目。\n说话温柔。".encode(encoding)) == "你是夏目。\n说话温柔。"


def test_bytes_that_are_no_text_are_refused():
    with pytest.raises(UnicodeDecodeError):
        decode_text(b"\xff\xff\xff\xff")
