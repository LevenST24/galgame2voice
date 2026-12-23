"""
Spells out number notation that the voice engine's Japanese front end misreads.

The engine splits Japanese text at every symbol that is not a letter, digit or
kana and reads each piece on its own. 1,000円 then becomes 1 and 000円, 10:30
becomes 10 and 30, 1.5 becomes 1 and 5, and a half-width % or a ℃ is dropped.
"""

from __future__ import annotations

import re

_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")
# 1,000 / 10,000,000: a comma before each group of exactly three digits.
_RE_THOUSANDS_COMMA = re.compile(r"(?<=\d)[,，](?=\d{3}(?!\d))")
# Same kana set as japanese_phonetics.has_kana, which decides that a line is voiced in Chinese.
_RE_KANA = re.compile(r"[\u3041-\u3096\u30a1-\u30fa\uff66-\uff6f\uff71-\uff9d]")
# 10:30, 9:05 -> 10時30分, 9時5分. Not 1:2:3 or a longer run of digits.
_RE_CLOCK_TIME = re.compile(r"(?<![\d:：])(\d{1,2})[:：](\d{2})(?![\d:：])")
# 1.5倍 / １．５倍 -> 1点5倍. Not 3.2.15 or other dotted numbers.
_RE_DECIMAL = re.compile(r"(?<![\d.．])(\d+)[.．](\d+)(?![\d.．])")
_RE_PERCENT = re.compile(r"(?<=\d)[ \t]*[%％]")
_DEGREE_UNIT = r"(?:℃|°[CcＣｃ](?![A-Za-z])|°)"
# -3℃ and -3度 alike: the engine drops the hyphen and reads 3度. Not 3度目 (the third time).
_MINUS_DEGREE_UNIT = rf"(?:{_DEGREE_UNIT}|度(?!目))"
_RE_MINUS_DEGREES = re.compile(
    rf"(?<!\d)[-−－](?=\d+(?:点\d+)?(?:[ \t]*[〜～~][ \t]*[-−－]?\d+(?:点\d+)?)?[ \t]*{_MINUS_DEGREE_UNIT})"
)
_RE_DEGREES = re.compile(rf"(?<=\d)[ \t]*{_DEGREE_UNIT}")
# 3〜5人 -> 3から5人, 10時～12時 -> 10時から12時, 3キロ〜5キロ -> 3キロから5キロ, 1か月〜2か月 -> 1か月から2か月,
# 第1話〜第3話 -> 第1話から第3話; the wave dash between numbers is read as nothing, and after a
# counter it would otherwise be read as a drawn-out vowel (3キロー5キロ, 1時間ー2時間).
# か counts only before a counter kanji (か月, か国, か所): in 3時か〜5時 it is a particle.
_RE_NUMBER_RANGE = re.compile(
    r"(?<=\d)(パーセント|(?:[々ァ-ヺー㐀-䶿一-鿿つ]|か(?=[々㐀-䶿一-鿿])){0,4})"
    r"[ \t]*[〜～~][ \t]*(?=(?:マイナス|第)?\d)"
)


# 160cm, 3kg: the engine hands Latin letters to its English reader, which spells them out.
_UNITS = {
    "km": "キロ", "kg": "キロ", "cm": "センチ", "mm": "ミリ", "m": "メートル", "g": "グラム", "ml": "ミリリットル",
}
_RE_UNIT = re.compile(r"(?<=\d)[ \t]*(km|kg|cm|mm|ml|m|g)(?![A-Za-z0-9/²³]|[（(]?(?:メートル|グラム|キロ|センチ|ミリ))", re.IGNORECASE)


def _unit(match: re.Match[str]) -> str:
    # A lone capital is a name, not a unit: 4G, 3M.
    return match.group(0) if match.group(1) in {"M", "G"} else _UNITS[match.group(1).lower()]


def _clock_time(match: re.Match[str]) -> str:
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 24 or minute > 59:
        return match.group(0)
    return f"{hour}時" if minute == 0 else f"{hour}時{minute}分"


def spell_out_japanese_numbers(text: str) -> str:
    """1,000円 -> 1000円, 10:30 -> 10時30分, 1.5 -> 1点5, 3〜5 -> 3から5, 50% -> 50パーセント, -5℃ -> マイナス5度."""
    if not text or not any(ch.isdigit() for ch in text):
        return text
    text = text.translate(_FULLWIDTH_DIGITS)
    text = _RE_THOUSANDS_COMMA.sub("", text)
    if not _RE_KANA.search(text):
        # A line with no kana is voiced in Chinese, whose own text normalizer reads 90%, -3℃
        # and 10:30; パーセント or マイナス would reach it as sounds it cannot read.
        return text
    text = _RE_CLOCK_TIME.sub(_clock_time, text)
    text = _RE_DECIMAL.sub(r"\1点\2", text)
    text = _RE_PERCENT.sub("パーセント", text)
    text = _RE_UNIT.sub(_unit, text)
    text = _RE_MINUS_DEGREES.sub("マイナス", text)
    text = _RE_DEGREES.sub("度", text)
    return _RE_NUMBER_RANGE.sub(r"\1から", text)
