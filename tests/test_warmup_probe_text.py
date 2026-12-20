"""Guard rails for the voice engine warm-up probe text."""

from galgame2voice.services.voice_manager import WARMUP_PROBE_TEXT


def _is_kanji(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff"


def _is_kana(ch: str) -> bool:
    return ("\u3040" <= ch <= "\u309f") or ("\u30a0" <= ch <= "\u30ff")


def test_warmup_probe_text_has_kanji_and_kana_within_length_limit():
    assert len(WARMUP_PROBE_TEXT) <= 12
    assert any(_is_kanji(ch) for ch in WARMUP_PROBE_TEXT), (
        f"WARMUP_PROBE_TEXT={WARMUP_PROBE_TEXT!r} must include kanji (U+4E00-U+9FFF) "
        "to trigger the engine's LangSegmenter lazy loading during warm-up"
    )
    assert any(_is_kana(ch) for ch in WARMUP_PROBE_TEXT), (
        f"WARMUP_PROBE_TEXT={WARMUP_PROBE_TEXT!r} must include kana"
    )
