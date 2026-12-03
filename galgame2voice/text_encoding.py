"""Decode text files that a Windows editor may have saved in another encoding."""

import codecs


def detect_text_encoding(raw: bytes) -> str | None:
    """The encoding a Windows editor most likely saved these bytes in, or None.

    PowerShell 5.1's `>` and Notepad's "Unicode" write UTF-16 with a BOM, and
    Notepad on Chinese Windows may save as ANSI (GBK).
    """
    candidates = ("utf-16",) if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else ()
    for encoding in (*candidates, "utf-8-sig", "gb18030"):
        try:
            raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        return encoding
    return None


def decode_text(raw: bytes) -> str:
    """Decode with detect_text_encoding; raises UnicodeDecodeError when nothing fits."""
    encoding = detect_text_encoding(raw)
    if encoding is None:
        raise UnicodeDecodeError("utf-8", raw, 0, len(raw), "not UTF-8, UTF-16 or GB18030")
    return raw.decode(encoding)
