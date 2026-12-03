"""
Marks the voice engine has no sound for, said the way a character means them.

The engine's vocabulary has no wave dash and no quote marks, so おはよ〜 and
「おはよう」 reached it with unknown tokens that could come out as a glitch.
After a word a wave dash is a drawn-out vowel, ー. Quote marks are not said.
The middle dot ・ is not in it either: ・・・ is a trailing-off pause, …, and the
dot inside a name (アリス・マーガトロイド) is a short break, 、.
"""

from __future__ import annotations

import re

_WAVE_DASH = "〜～~"
# おはよ〜 / もう～ / 好き~~: the vowel is drawn out.
_RE_DRAWN_OUT = re.compile(rf"(?<=[ぁ-ゖァ-ヺー々〇㐀-䶿一-鿿])[{_WAVE_DASH}]+")
_RE_WAVE_DASH = re.compile(rf"[{_WAVE_DASH}]+")
_RE_VOCAL = re.compile(r"[0-9A-Za-z０-９Ａ-Ｚａ-ｚぁ-ゖァ-ヺー々〇㐀-䶿一-鿿]")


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


# 「」『』 and the Western quotes around a quoted word. A lone apostrophe stays: it is part of English words.
_RE_CURLY_APOSTROPHE = re.compile(r"(?<=[A-Za-z])’(?=[A-Za-z])")
_RE_QUOTE_MARK = re.compile(r'[「」『』〝〟〞“”‘’"＂]')


def drop_quote_marks(text: str) -> str:
    """「おはよう」って言ったでしょ！ -> おはようって言ったでしょ！"""
    text = _RE_CURLY_APOSTROPHE.sub("'", text)
    return _RE_QUOTE_MARK.sub("", text)


_RE_DOT_RUN = re.compile(r"・{2,}")
_RE_MIDDLE_DOT = re.compile(r"・")


def read_middle_dots(text: str) -> str:
    """えっと・・・ -> えっと…; アリス・マーガトロイド -> アリス、マーガトロイド."""
    if "・" not in text:
        return text
    text = _RE_DOT_RUN.sub("…", text)

    def _single(m: re.Match[str]) -> str:
        before, after = text[:m.start()], text[m.end():]
        if before and after and _RE_VOCAL.match(before[-1]) and _RE_VOCAL.match(after[0]):
            return "、"
        return ""

    return _RE_MIDDLE_DOT.sub(_single, text)
