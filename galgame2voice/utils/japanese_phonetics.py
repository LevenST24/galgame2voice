"""
Japanese phonetics and character name normalizer for galgame2voice TTS synthesis.
Corrects MeCab / OpenJTalk mispronunciations of Galgame proper nouns (names, places, vocatives),
and parses inline Japanese furigana brackets before sending text to GPT-SoVITS.
"""

import re

from .stage_direction_emotion import (
    _ASCII_STAGE_CUE_PATTERNS,  # noqa: F401
    _CLAUSE_START_KEYWORDS,  # noqa: F401
    _JA_NEGATION_SUFFIXES,  # noqa: F401
    _JA_PROHIBITIVE_VERBS,  # noqa: F401
    _KEYWORD_EXCLUDED_PREFIXES,  # noqa: F401
    _KEYWORD_EXCLUDED_SUFFIXES,  # noqa: F401
    _NOT_BETSUNI,  # noqa: F401
    _RE_EN_TAG_NEGATION,  # noqa: F401
    _RE_JA_PROHIBITIVE,  # noqa: F401
    _RE_NEGATED_TAIL,  # noqa: F401
    _STANDALONE_KEYWORDS,  # noqa: F401
    compile_ascii_emotion_pattern,  # noqa: F401
    has_affirmed_keyword,  # noqa: F401
    infer_stage_cue_emotion,  # noqa: F401
    is_negated_tag,  # noqa: F401
)
from .japanese_tts_readings import (
    _INLINE_READING,  # noqa: F401
    _OKURIGANA_PARTICLES,  # noqa: F401
    _RE_UNSPOKEN_DECORATION,  # noqa: F401
    _UNSPOKEN_DECORATION_UNIT,  # noqa: F401
    _WORD_TRAILING_MARKS,  # noqa: F401
    GALGAME_PHONETIC_REPLACEMENTS,  # noqa: F401
    INLINE_FURIGANA_PATTERN,  # noqa: F401
    INLINE_OKURIGANA_FURIGANA_PATTERN,  # noqa: F401
    INLINE_RUBY_PATTERN,  # noqa: F401
    _drop_unspoken_decoration,  # noqa: F401
    normalize_galgame_names_and_readings,  # noqa: F401
    normalize_japanese_furigana,  # noqa: F401
)



from galgame2voice.utils.custom_readings import apply_custom_readings
from galgame2voice.utils.japanese_common_readings import read_common_words
from galgame2voice.utils.japanese_hanzi import write_japanese_forms
from galgame2voice.utils.japanese_marks import drop_quote_marks, read_middle_dots, read_wave_dash
from galgame2voice.utils.japanese_numbers import spell_out_japanese_numbers

# ============================================================================
# Japanese Parentheses Cleaner (Stage Direction Stripper)
# ============================================================================

from .japanese_text_brackets import (  # noqa: F401
    BRACKET_REGEX_PAIRS,
    CHINESE_STAGE_ACTION_PATTERN,
    CHINESE_STAGE_CUE_EXACT_SET,
    CHINESE_STAGE_MODIFIERS_PATTERN,
    ENGLISH_STAGE_CUES,
    STAGE_CUE_ACTION_PATTERN,
    STAGE_CUE_EMOTION_MAP,
    STAGE_CUE_EXACT_SET,
    STAGE_CUE_MODIFIERS_PATTERN,
    VOCAL_CHAR_PATTERN,
    _ALL_BRACKET_CHARS,
    _BRACKET_ONOMATOPOEIA_CUES,
    _BRACKET_OPEN_CLOSE,
    _JA_LOOK_CUES,
    _KATAKANA_TO_HIRAGANA_TRANS,
    _RE_ACTION_ASTERISK,
    _RE_BRACKET_CUES,
    _RE_BRACKET_LAUGH,
    _RE_BRACKET_STRIP_EDGES,
    _RE_EMOTION_CANDIDATE_PREFIX,
    _RE_HAS_CJK_OR_KANA,
    _RE_HAS_KANA,
    _RE_INNER_VOICE_LABEL,
    _RE_INNER_VOICE_LABEL_START,
    _RE_INNERMOST_BRACKET,
    _RE_JAPANESE_LAUGH_W,
    _RE_JA_DIRECTION_END,
    _RE_JA_DIRECTION_START,
    _RE_JA_FACE_LOOK,
    _RE_JA_MANNER_ADVERB,
    _RE_JA_MANNER_PHRASE_END,
    _RE_JA_SCENE_LABEL,
    _RE_JA_SHORT_MIMETIC_TO,
    _RE_JA_SMILE_ACTION_END,
    _RE_JA_SPOKEN_VERB_END,
    _RE_KANA,
    _RE_LATIN_WORD_OR_NUM,
    _RE_MARKDOWN_DECORATION,
    _RE_MARKDOWN_LINK,
    _RE_ONE_KANJI,
    _RE_PUNCT_ELLIPSIS_STRIP,
    _RE_PURE_KATAKANA,
    _RE_SENTENCE_END_PUNCT,
    _RE_TERMINAL_PUNCT_CHECK,
    _RE_URL,
    _RE_ZH_MANNER_DIRECTION,
    _RE_ZH_ONLY_CHAR,
    _fold_katakana_to_hiragana,
    _is_bracket_gloss,
    _is_bracket_laugh,
    _is_bracket_onomatopoeia_cue,
    is_spoken_dialogue_inside_brackets,
    widen_halfwidth_katakana,
)

def has_vocal_text(text: str | None) -> bool:
    """Returns True if text contains at least one speakable alphanumeric, kana, or CJK character."""
    if not text:
        return False
    return bool(VOCAL_CHAR_PATTERN.search(text))


def has_kana(text: str | None) -> bool:
    """Returns True if text holds hiragana or katakana, the mark of written Japanese."""
    return bool(text and _RE_HAS_KANA.search(text))


_RE_HANZI = re.compile(r"[\u4e00-\u9fff]")


def is_chinese_voice_text(text: str | None) -> bool:
    """True for spoken text with no kana and a hanzi Japanese never writes (outside JIS, like 你 or 吗).

    Weaker models copy the Chinese into the Japanese slot; the Japanese front-end garbles it.
    Silent stage cues, glosses, kaomoji, and think blocks are stripped first so a Chinese cue on
    kanji-only Japanese (（叹气）本当？) stays Japanese and a kaomoji kana does not hide Chinese.
    A line that only calls a known name (乃爱？) stays Japanese too: its reading is known.
    """
    spoken = clean_japanese_parentheses(text) if text else ""
    if not spoken or has_kana(spoken) or not _RE_HANZI.search(normalize_galgame_names_and_readings(spoken)):
        return False
    for ch in spoken:
        if "\u4e00" <= ch <= "\u9fff":
            try:
                ch.encode("cp932")
            except UnicodeEncodeError:
                return True
    return False


def _strip_japanese_laugh_w(text: str) -> str:
    """Drops net laughter (w, www) and sleeping (zzz) runs, which a voice would spell out letter by letter."""
    cleaned = text
    while True:
        updated = _RE_JAPANESE_LAUGH_W.sub('', cleaned)
        if updated == cleaned:
            return cleaned
        cleaned = updated


# An emoticon written without brackets: >_<, ＞＜, ＞//＜, ^^, ^_^;, ＾ω＾, T_T, ;;.
# The engine has no symbol for >, <, ^, _ or ;, so each would reach it as an unknown token.
_RE_BARE_EMOTICON = re.compile(
    r"(?:[>＞][_＿・ω﹏.\-/／]{0,3}[<＜]"
    r"|[\^＾][_＿・ωoO.\-]?[\^＾]"
    r"|(?<![A-Za-z\uff21-\uff3a\uff41-\uff5a])[TＴ][_＿.][TＴ](?![A-Za-z\uff21-\uff3a\uff41-\uff5a]))[;；]*"
    r"|[;；]{2,}"
)
_RE_MULTI_SPACE = re.compile(r'[ \t]{2,}')


_RE_REASONING_CLOSED = re.compile(
    r"<\s*(think(?:ing)?|thought|reasoning)\b(?:[^>]*?/\s*>|[^>]*>.*?</\s*\1\s*>)",
    flags=re.IGNORECASE | re.DOTALL,
)
_RE_REASONING_UNCLOSED = re.compile(
    r"<\s*(think(?:ing)?|thought|reasoning)\b.*$",
    flags=re.IGNORECASE | re.DOTALL,
)
_RE_REASONING_PREFIX_PENDING = re.compile(
    r"<\s*([a-zA-Z]{1,9})$",
)
_RE_REASONING_ORPHAN_CLOSE_PREFIX = re.compile(
    r"^.*</\s*(think(?:ing)?|thought|reasoning)\b[^>]*>",
    flags=re.IGNORECASE | re.DOTALL,
)


def strip_reasoning_tags(text: str) -> str:
    """
    Strips closed <think>...</think>, <thought>...</thought>, <reasoning>...</reasoning>
    blocks, trailing unclosed think blocks, pending prefixes, and orphaned closing tags from text.
    """
    if not text:
        return ""
    if "<" not in text:
        return text
    cleaned = text
    prev = None
    while prev != cleaned:
        prev = cleaned
        cleaned = _RE_REASONING_CLOSED.sub("", cleaned)
    cleaned = _RE_REASONING_UNCLOSED.sub("", cleaned)
    m_pfx = _RE_REASONING_PREFIX_PENDING.search(cleaned)
    if m_pfx:
        pfx = m_pfx.group(1).lower()
        if any(tag.startswith(pfx) for tag in ("think", "thinking", "thought", "reasoning")):
            cleaned = cleaned[: m_pfx.start()]
    cleaned = _RE_REASONING_ORPHAN_CLOSE_PREFIX.sub("", cleaned)
    return cleaned


# A kaomoji's arms sit outside its brackets: ヾ(≧▽≦*)o, (・∀・)ノ, ＼(^o^)／, (｀・ω・´)ゞ,
# with Σ(ﾟДﾟ) for surprise, d(^_^o) or ( ´∀｀ )b for a thumbs up and m(_ _)m for a bow. Inside them, ノ, っ or 艸
# can be its hands, (*ﾉωﾉ), (っ´ω`c), (*´艸`*), and ロ its mouth, (゜ロ゜).
# Left behind, the engine reads ノ as "no" and Σ as "sigma".
_KAOMOJI_KANA = "ノヽヾゝゞロっ艸"
_KAOMOJI_KANA_TRANS = str.maketrans("", "", _KAOMOJI_KANA)
_STRAY_BRACKETS_TRANS = str.maketrans('', '', '（）()【】[]〖〗〔〕')
_RE_KAOMOJI_WITH_ARMS = re.compile(
    r"(?:[ヾヽ＼\\٩ლΣ∑]|(?<![A-Za-z])[dm])*[（(]([^（）()]{1,24})[）)](?:[ゞ／/وงლ]|[obm](?![A-Za-z])|ノ(?![\u30a1-\u30fa\u30fc]))*"
)


def _strip_kaomoji_with_arms(text: str) -> str:
    """Drops bracketed kaomoji together with the arms around them; other brackets stay."""
    def _replace(m: re.Match) -> str:
        face = m.group(1).translate(_KAOMOJI_KANA_TRANS)
        if not face.strip() or _RE_HAS_CJK_OR_KANA.search(face) or _RE_LATIN_WORD_OR_NUM.search(face):
            return m.group(0)
        return ""

    return _RE_KAOMOJI_WITH_ARMS.sub(_replace, text)


def _replace_brackets_in_pass(text: str, pat: re.Pattern) -> str:
    """Replaces matched brackets left-to-right while tracking whether vocal text precedes each bracket."""
    parts: list[str] = []
    last_end = 0
    preceded_by_vocal = False

    for m in pat.finditer(text):
        gap = text[last_end:m.start()]
        if gap:
            parts.append(gap)
            if not preceded_by_vocal and has_vocal_text(gap):
                preceded_by_vocal = True

        inside = next(g for g in m.groups() if g is not None)
        stripped = inside.strip()
        if _RE_INNER_VOICE_LABEL_START.match(stripped):
            monologue = _RE_INNER_VOICE_LABEL_START.sub('', stripped).strip()
            replacement = monologue if has_vocal_text(monologue) else ""
        elif _is_bracket_gloss(stripped, has_preceding_text=preceded_by_vocal):
            replacement = ""
        elif is_spoken_dialogue_inside_brackets(inside):
            replacement = inside
        else:
            replacement = ""

        if replacement:
            parts.append(replacement)
            if not preceded_by_vocal and has_vocal_text(replacement):
                preceded_by_vocal = True
        last_end = m.end()

    if last_end == 0:
        return text
    if last_end < len(text):
        parts.append(text[last_end:])
    return "".join(parts)


def clean_japanese_parentheses(text: str, max_passes: int = 5) -> str:
    """
    Strips stage cues and action directions enclosed in fullwidth （...）, ASCII (...),
    lenticular 【...】, square [...], white lenticular 〖...〗, tortoise shell 〔...〕 brackets,
    or Markdown asterisks *...*.
    Preserves actual spoken dialogue text that may be wrapped in parenthetical quotes.
    Applies multi-pass regex sanitization (up to max_passes) to handle nested brackets like （（ため息））.
    """
    if not text:
        return ""

    cleaned = strip_reasoning_tags(text)
    if not cleaned:
        return ""
    cleaned = widen_halfwidth_katakana(cleaned)

    # 0. Clean Markdown links, bare URLs, and Markdown decoration wrappers
    cleaned = _RE_MARKDOWN_LINK.sub(r'\1', cleaned)
    cleaned = _RE_URL.sub('', cleaned)
    cleaned = _RE_MARKDOWN_DECORATION.sub('', cleaned)

    # 1. Clean Markdown action asterisks e.g. *sighs*, *blushes*, *叹气*, *脸红*, and unwrap *emphasis*
    def _replace_asterisk(m: re.Match) -> str:
        inside = m.group(2).strip()
        if _RE_INNER_VOICE_LABEL_START.match(inside):
            monologue = _RE_INNER_VOICE_LABEL_START.sub('', inside).strip()
            return monologue if has_vocal_text(monologue) else ""
        if is_spoken_dialogue_inside_brackets(inside, is_asterisk=True):
            return inside
        return ""

    cleaned = _RE_ACTION_ASTERISK.sub(_replace_asterisk, cleaned)
    cleaned = _strip_kaomoji_with_arms(cleaned)

    # 2. Clean parenthetical brackets (preserve inner-voice monologues before stage-cue heuristics)
    for _ in range(max_passes):
        prev = cleaned
        cleaned = _replace_brackets_in_pass(cleaned, _RE_INNERMOST_BRACKET)
        if cleaned == prev:
            for pat in BRACKET_REGEX_PAIRS:
                cleaned = _replace_brackets_in_pass(cleaned, pat)
        if cleaned == prev:
            break

    # 3. Drop unbracketed inner-voice labels, stray brackets, and Japanese laugh w's after kaomoji removal
    cleaned = _RE_INNER_VOICE_LABEL.sub('', cleaned)
    cleaned = cleaned.translate(_STRAY_BRACKETS_TRANS)
    cleaned = _RE_BARE_EMOTICON.sub('', cleaned)
    cleaned = _strip_japanese_laugh_w(cleaned)
    cleaned = _RE_MULTI_SPACE.sub(' ', cleaned)
    return cleaned.strip()


def extract_stage_directions_and_emotion(text: str) -> tuple[str, str | None]:
    """Cleans stage cues for TTS while inferring character emotion from stripped cues."""
    if not text:
        return "", None
    inferred_emotion = infer_stage_cue_emotion(
        text,
        _RE_BRACKET_CUES,
        _RE_BRACKET_STRIP_EDGES,
        _RE_PUNCT_ELLIPSIS_STRIP,
    )
    return clean_japanese_parentheses(text), inferred_emotion


def normalize_japanese_for_tts(text: str) -> str:
    """
    Complete pre-synthesis Japanese text normalization pipeline:
    1. Strips thinking/reasoning tags via strip_reasoning_tags.
    2. Replaces inline furigana brackets 漢字（ふりがな） with phonetic kana.
    3. Strips stage cues and bracketed action directions via clean_japanese_parentheses.
    4. Substitutes known Galgame proper names and vocatives with canonical kana.
    A line that is_chinese_voice_text recognizes is prepared as normalize_chinese_for_tts does.
    """
    s = strip_reasoning_tags(text)
    return _normalize_for_tts(s, in_chinese=is_chinese_voice_text(s))


def normalize_chinese_for_tts(text: str) -> str:
    """Same clean-up for a line the caller voices with text_lang zh, which 四季夏目，早上好。 alone does not show.

    Its names and words stay in hanzi: the engine's Chinese front end has no kana.
    """
    return _normalize_for_tts(strip_reasoning_tags(text), in_chinese=True)


def _normalize_for_tts(s: str, *, in_chinese: bool) -> str:
    if not s:
        return ""
    # The player's own readings win over the model's and the built-in ones.
    if not in_chinese:
        s = apply_custom_readings(s)
    # The engine's Japanese front end only knows full-width kana.
    s = widen_halfwidth_katakana(s)
    s = spell_out_japanese_numbers(s)
    # 2. Furigana first before brackets might get touched
    s = normalize_japanese_furigana(s)
    # 3. Stage cues & bracket cleaner
    s = clean_japanese_parentheses(s)
    # Only now: the step above tells a Chinese gloss in brackets by its characters.
    if not in_chinese:
        s = write_japanese_forms(s)
        # 4. Canonical name phonetics
        s = normalize_galgame_names_and_readings(s)
        s = read_common_words(s)
    # 5. Symbols nobody reads aloud
    before_decor = s
    s = _drop_unspoken_decoration(s)
    s = _strip_japanese_laugh_w(s)
    s = _RE_MULTI_SPACE.sub(" ", s)
    if s != before_decor and not in_chinese:
        s = normalize_galgame_names_and_readings(s)
    s = read_wave_dash(s)
    s = drop_quote_marks(s)
    s = read_middle_dots(s)
    return s.strip()


__all__ = [
    "ENGLISH_STAGE_CUES",
    "STAGE_CUE_ACTION_PATTERN",
    "STAGE_CUE_MODIFIERS_PATTERN",
    "STAGE_CUE_EXACT_SET",
    "CHINESE_STAGE_CUE_EXACT_SET",
    "CHINESE_STAGE_ACTION_PATTERN",
    "CHINESE_STAGE_MODIFIERS_PATTERN",
    "STAGE_CUE_EMOTION_MAP",
    "VOCAL_CHAR_PATTERN",
    "has_kana",
    "has_vocal_text",
    "is_chinese_voice_text",
    "is_spoken_dialogue_inside_brackets",
    "strip_reasoning_tags",
    "clean_japanese_parentheses",
    "extract_stage_directions_and_emotion",
    "normalize_chinese_for_tts",
    "normalize_japanese_furigana",
    "normalize_galgame_names_and_readings",
    "normalize_japanese_for_tts",
]
