"""
Marks the voice engine has no sound for, said the way a character means them.

The engine's vocabulary has no wave dash, so おはよ〜 reached it as an unknown
token and could come out as a glitch. After a word it is a drawn-out vowel, ー.
"""

from __future__ import annotations

import re

_WAVE_DASH = "〜～~"
# おはよ〜 / もう～ / 好き~~: the vowel is drawn out.
_RE_DRAWN_OUT = re.compile(rf"(?<=[ぁ-ゖァ-ヺー々〇一-鿿])[{_WAVE_DASH}]+")
_RE_WAVE_DASH = re.compile(rf"[{_WAVE_DASH}]+")
_RE_VOCAL = re.compile(r"[0-9A-Za-zぁ-ゖァ-ヺー々〇一-鿿]")


def read_wave_dash(text: str) -> str:
    """おはよ〜 -> おはよー; any other wave dash becomes a pause between two words, or nothing."""
    if not any(ch in text for ch in _WAVE_DASH):
        return text
    text = _RE_DRAWN_OUT.sub("ー", text)

    def _rest(m: re.Match[str]) -> str:
        before, after = text[:m.start()], text[m.end():]
        if before and after and _RE_VOCAL.match(before[-1]) and _RE_VOCAL.match(after[0]):
            return "、"
        return ""

    return _RE_WAVE_DASH.sub(_rest, text)
