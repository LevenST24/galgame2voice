"""How the player wants particular words read aloud in Japanese, on top of the built-in readings."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

MAX_READINGS = 50
MAX_WRITTEN_CHARS = 20
MAX_READING_CHARS = 40

_KANJI = "一-龥々"
_RE_KATAKANA = re.compile(r"[ァ-ヴー]+(?:・[ァ-ヴー]+)*")
_RE_GLOSS = r"(?:[（(《][ぁ-んァ-ヶー・]+[）)》])?"
# A one-kanji name (栞, 葵) is also part of longer words, so it only counts next to these.
_TITLES = "先輩|後輩|先生|姉|兄|君|様|殿|嬢|達|自身|本人"

# リョウタ is read ryo-u-ta before some words and ryoota before others; リョータ is always ryoota.
_RE_LONG_O = re.compile("(?<=[オコソトノホモヨロヲゴゾドボポョォ])ウ")

_VOWELS = "aiueo"
_ROMAJI: dict[str, str] = {"-": "ー", "n'": "ン"}


def _add_row(consonant: str, kana: str) -> None:
    for vowel, char in zip(_VOWELS, kana.split(), strict=True):
        if char != "_":
            _ROMAJI[consonant + vowel] = char


for _consonant, _kana in {
    "": "ア イ ウ エ オ", "k": "カ キ ク ケ コ", "s": "サ シ ス セ ソ", "t": "タ チ ツ テ ト",
    "n": "ナ ニ ヌ ネ ノ", "h": "ハ ヒ フ ヘ ホ", "m": "マ ミ ム メ モ", "y": "ヤ _ ユ イェ ヨ",
    "r": "ラ リ ル レ ロ", "l": "ラ リ ル レ ロ", "w": "ワ ウィ _ ウェ ヲ", "g": "ガ ギ グ ゲ ゴ",
    "z": "ザ ジ ズ ゼ ゾ", "d": "ダ ヂ ヅ デ ド", "b": "バ ビ ブ ベ ボ", "p": "パ ピ プ ペ ポ",
    "f": "ファ フィ フ フェ フォ", "j": "ジャ ジ ジュ ジェ ジョ", "v": "ヴァ ヴィ ヴ ヴェ ヴォ",
    "sh": "シャ シ シュ シェ ショ", "ch": "チャ チ チュ チェ チョ", "ts": "ツァ ツィ ツ ツェ ツォ",
}.items():
    _add_row(_consonant, _kana)
for _consonant, _base in {
    "ky": "キ", "gy": "ギ", "sy": "シ", "zy": "ジ", "jy": "ジ", "ty": "チ", "cy": "チ", "ny": "ニ",
    "hy": "ヒ", "by": "ビ", "py": "ピ", "my": "ミ", "ry": "リ", "ly": "リ",
}.items():
    _add_row(_consonant, f"{_base}ャ _ {_base}ュ {_base}ェ {_base}ョ")


def _romaji_to_katakana(text: str) -> str | None:
    """Reads Hepburn or Kunrei romaji; None when a part is not Japanese romaji (pinyin such as xiao)."""
    out: list[str] = []
    i = 0
    while i < len(text):
        # shinnosuke, konnichiwa: the first n is ン and the second starts the next kana.
        if text[i] == "n" and text[i + 1:i + 2] not in {*_VOWELS, "y", "'"}:
            out.append("ン")
            i += 1
            continue
        if text[i] == "m" and text[i + 1:i + 2] in {"b", "p", "m"}:
            out.append("ン")
            i += 1
            continue
        if text[i] not in _VOWELS and (text[i] == text[i + 1:i + 2] or text[i:i + 3] == "tch"):
            out.append("ッ")
            i += 1
            continue
        for size in (3, 2, 1):
            kana = _ROMAJI.get(text[i:i + size]) if i + size <= len(text) else None
            if kana:
                out.append(kana)
                i += size
                break
        else:
            return None
    return "".join(out)


def reading_to_katakana(reading: str) -> str | None:
    """Turns kana or romaji into katakana; None when it is neither.

    Katakana on purpose: the engine's front end takes a hiragana name apart (はお at the end of a
    sentence is read わお, のは is read のわ), while a katakana run stays one word.
    """
    text = unicodedata.normalize("NFKC", reading).strip()
    text = re.sub(r"[\s・]+", "・", text)
    if re.search(r"[A-Za-z]", text):
        text = unicodedata.normalize("NFD", text.lower()).replace("’", "'")
        # ō, ô: the vowel is held.
        text = re.sub("[\u0304\u0302]", "-", text)
        parts = [_romaji_to_katakana(part) for part in text.split("・") if part]
        if not parts or None in parts:
            return None
        text = "・".join(part for part in parts if part)
    else:
        text = "".join(chr(ord(ch) + 0x60) if "ぁ" <= ch <= "ゖ" else ch for ch in text)
    return text if _RE_KATAKANA.fullmatch(text) and text[0] not in "ーンッ" else None


def clean_readings(items: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    """Validates (written, reading) pairs for saving. Raises ValueError with a message for the player."""
    cleaned: dict[str, str] = {}
    for raw_written, raw_reading in items:
        written = unicodedata.normalize("NFC", raw_written).strip()
        if not written and not raw_reading.strip():
            continue
        if not written:
            raise ValueError(f"读音「{raw_reading.strip()}」前面还没填要改的词。")
        if len(written) > MAX_WRITTEN_CHARS or len(raw_reading) > MAX_READING_CHARS:
            raise ValueError(f"「{written[:MAX_WRITTEN_CHARS]}」太长了：词最多 {MAX_WRITTEN_CHARS} 字，读音最多 {MAX_READING_CHARS} 字。")
        if not any(ch.isalnum() for ch in written):
            raise ValueError(f"「{written}」不是能念出来的词。")
        if len(written) == 1 and not re.fullmatch(f"[{_KANJI}]", written):
            raise ValueError(f"「{written}」只有一个字母或假名，会改到很多别的词，请写完整的词。")
        if not raw_reading.strip():
            raise ValueError(f"「{written}」还没填读音。")
        reading = reading_to_katakana(raw_reading)
        if not reading:
            raise ValueError(f"「{written}」的读音看不懂，请用假名或日语罗马音，例如 こさめ 或 kosame。")
        if written in cleaned and cleaned[written] != reading:
            raise ValueError(f"「{written}」写了两个不同的读音，请只留一个。")
        cleaned[written] = reading
    if len(cleaned) > MAX_READINGS:
        raise ValueError(f"最多保存 {MAX_READINGS} 个词。")
    return list(cleaned.items())


def _pattern_for(written: str) -> str:
    word = re.escape(written)
    if re.fullmatch(f"[{_KANJI}]", written):
        return f"(?<![{_KANJI}]){word}(?=$|[^{_KANJI}]|{_TITLES})"
    if re.fullmatch(r"[A-Za-z0-9' .-]+", written):
        return f"(?<![A-Za-z0-9]){word}(?![A-Za-z0-9])"
    if re.fullmatch(r"[ァ-ヶー・]+", written):
        return f"(?<![ァ-ヶー]){word}(?![ァ-ヶー])"
    return word


class _Readings:
    pattern: re.Pattern[str] | None = None
    by_word: dict[str, str] = {}
    saved: tuple[tuple[str, str], ...] = ()


_active = _Readings()


def set_custom_readings(readings: Iterable[tuple[str, str]]) -> None:
    """Replaces the readings used for every line voiced from now on."""
    _active.saved = tuple(readings)
    by_word = {written.casefold(): _RE_LONG_O.sub("ー", reading) for written, reading in _active.saved}
    # The longest word first, so 白雪乃愛 wins over 乃愛.
    words = sorted(by_word, key=len, reverse=True)
    _active.by_word = by_word
    _active.pattern = (
        re.compile(f"({'|'.join(_pattern_for(word) for word in words)}){_RE_GLOSS}", re.IGNORECASE) if words else None
    )


def custom_readings() -> tuple[tuple[str, str], ...]:
    """The player's words and their katakana, in the order they were saved."""
    return _active.saved


def apply_custom_readings(text: str) -> str:
    """Writes the player's words as they should sound. A reading the model put after one is dropped."""
    pattern, by_word = _active.pattern, _active.by_word
    if pattern is None:
        return text
    return pattern.sub(lambda match: by_word.get(match.group(1).casefold(), match.group(1)), text)
