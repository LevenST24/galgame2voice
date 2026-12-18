"""
Pure text, regex, think-block, and prosody helpers for StreamingBilingualParser.

Single-direction dependency: ``streaming_parser.py`` imports from this module;
this module never imports ``streaming_parser``.
"""

import json
import re
from typing import Any

from galgame2voice.services.emotion_classifier import (
    EMOTION_NAME_MAP,
    VALID_EMOTIONS,
    extract_bracketed_emotion,
)
from galgame2voice.services.streaming_parser_filters import (
    _RE_BOLD_SPAN,
    _RE_BRACKETED_JAPANESE_STRIP,
    _RE_EMOTION_LABEL_LINE,
    _RE_FALLBACK_LABEL,  # noqa: F401
    _RE_JSON_OBJECT_START,  # noqa: F401
    _RE_THINK_BLOCK_UNCLOSED,  # noqa: F401
    _before_japanese_label,
    _check_leading_think_open,  # noqa: F401
    _classify_reply_head,  # noqa: F401
    _fallback_sections,
    _is_bracketed_japanese_line,
    _normalize_fallback_labels,
    _show_streaming_asterisk_actions,  # noqa: F401
    _strip_and_check_think_buffer,  # noqa: F401
    _strip_closed_think_blocks,  # noqa: F401
    _strip_streaming_bold,
    _strip_think_buffer,  # noqa: F401
    _trim_partial_japanese_label,
    _visible_fallback_chinese,
    clean_markdown_delimiters,  # noqa: F401
    count_orphan_think_closes,  # noqa: F401
    strip_incomplete_escape,
)
from galgame2voice.utils.prosody import (
    calculate_adaptive_prosody,
    clamp_dynamic_fragment_interval,
    clamp_dynamic_speed,
    clamp_dynamic_temperature,
    clamp_dynamic_top_k,
    clamp_dynamic_top_p,
)
from galgame2voice.utils.text_splitter import (
    ends_inside_number,
    has_unclosed_cue_brackets,
    is_natural_clause_boundary,
    is_short_salutation,
)

TERMINAL_PUNCT_WITH_CLOSING = re.compile(r'[。！？!?\n][」』"\'”’\)）\]】]*$')
CLAUSE_PUNCT_WITH_CLOSING = re.compile(r'[、，,][」』"\'”’\)）\]】]*$')
TRAILING_PUNCT_AND_CLOSING = re.compile(r'[、，,\s…\.〜~ー\-」』"\'”’\)）\]】]+$')

_RE_CHINESE_FIELD = re.compile(r'"chinese"\s*:\s*"((?:[^"\\]|\\.)*)')
_RE_JAPANESE_FIELD = re.compile(r'"japanese"\s*:\s*"((?:[^"\\]|\\.)*)')
_RE_JAPANESE_CLOSED = re.compile(r'"japanese"\s*:\s*"(?:[^"\\]|\\.)*"')
_RE_JSON_BLOCK = re.compile(r'\{.*\}', flags=re.DOTALL)
_RE_BRACKETED_JAPANESE = re.compile(r'【([^】]+)】')
_PLAIN_TEXT_MIN_CHARS = 15

_RE_TTS_BLOCK = re.compile(r'["\']?tts["\']?\s*:\s*\{([^}]*)')
_RE_PARAM_SPEED = re.compile(r'["\']?(?:speed|speed_factor)["\']?\s*:\s*["\']?(-?[0-9]*\.?[0-9]+)["\']?')
_RE_PARAM_TEMP = re.compile(r'["\']?(?:temp|temperature)["\']?\s*:\s*["\']?(-?[0-9]*\.?[0-9]+)["\']?')
_RE_PARAM_TOP_K = re.compile(r'["\']?top_?k["\']?\s*:\s*["\']?([0-9]+)["\']?', flags=re.IGNORECASE)
_RE_PARAM_TOP_P = re.compile(r'["\']?top_?p["\']?\s*:\s*["\']?(-?[0-9]*\.?[0-9]+)["\']?', flags=re.IGNORECASE)
_RE_PARAM_FRAG = re.compile(r'["\']?(?:fragment_interval|interval|pause)["\']?\s*:\s*["\']?(-?[0-9]*\.?[0-9]+)["\']?', flags=re.IGNORECASE)
_RE_PARAM_EMOTION = re.compile(r'["\']?emotion["\']?\s*:\s*["\']?([a-zA-Z\u4e00-\u9fa5]+)["\']?')

_QUOTE_PAIRS = (("「", "」"), ("『", "』"), ("“", "”"))
_QUOTE_CLOSERS = ("」", "』", "”", '"')


def _extract_numeric_param(
    text: str,
    pattern: re.Pattern,
    converter: type,
    clamp_fn: Any,
) -> Any | None:
    """Searches pattern in text, parses numerical value, and applies safety clamping."""
    match = pattern.search(text)
    if match:
        try:
            return clamp_fn(converter(match.group(1)))
        except (ValueError, TypeError):
            pass
    return None


def _has_unclosed_quote(sentences: list[str]) -> bool:
    """True when streamed sentences end inside an open quote still waiting for its closer."""
    text = "".join(sentences)
    for opener, closer in _QUOTE_PAIRS:
        depth = 0
        for ch in text:
            if ch == opener:
                depth += 1
            elif ch == closer and depth > 0:
                depth -= 1
        if depth > 0:
            return True
    return text.count('"') % 2 == 1


def _trim_unclosed_sentence(sentences: list[str], is_first: bool) -> list[str]:
    """Trims incomplete trailing sentence chunk if sentence ending punctuation is missing."""
    if not sentences:
        return sentences
    last_sent = sentences[-1]
    if last_sent.endswith(_QUOTE_CLOSERS) or _has_unclosed_quote(sentences):
        return sentences[:-1]
    if is_first and len(sentences) == 1:
        if ends_inside_number(last_sent):
            return sentences[:-1]
        clause = TRAILING_PUNCT_AND_CLOSING.sub("", last_sent)
        valid_end = bool(
            TERMINAL_PUNCT_WITH_CLOSING.search(last_sent)
            or (
                CLAUSE_PUNCT_WITH_CLOSING.search(last_sent)
                and not has_unclosed_cue_brackets(last_sent)
                and (len(last_sent.strip()) >= 6 or is_short_salutation(clause))
                and is_natural_clause_boundary(clause)
            )
        )
        if not valid_end:
            return sentences[:-1]
    else:
        if not TERMINAL_PUNCT_WITH_CLOSING.search(last_sent):
            return sentences[:-1]
    return sentences


def _normalize_valid_emotion(val: Any) -> str | None:
    """Normalizes raw emotion label and verifies it belongs to VALID_EMOTIONS."""
    if not val:
        return None
    raw_e = str(val).lower()
    norm = EMOTION_NAME_MAP.get(raw_e, raw_e)
    return norm if norm in VALID_EMOTIONS else None


def unescape_json_string(raw_str: str) -> str:
    """Safely unescapes raw JSON string fragment."""
    safe_str = strip_incomplete_escape(raw_str)
    try:
        return json.loads(f'"{safe_str}"')
    except Exception:
        return (
            safe_str.replace('\\"', '"')
            .replace('\\n', '\n')
            .replace('\\t', '\t')
            .replace('\\r', '\r')
            .replace('\\\\', '\\')
        )


def parse_json_payload(sanitized: str) -> dict[str, Any] | None:
    """Attempts to parse JSON payload directly or extracts embedded JSON block."""
    try:
        parsed = json.loads(sanitized)
    except json.JSONDecodeError:
        parsed = None
        json_match = _RE_JSON_BLOCK.search(sanitized)
        if json_match:
            try:
                parsed = json.loads(json_match.group(0))
            except json.JSONDecodeError:
                pass
    if isinstance(parsed, dict) and ("chinese" in parsed or "japanese" in parsed):
        return parsed
    return None


def extract_dynamic_tts_params(sanitized: str) -> tuple[dict[str, Any], str | None, str | None]:
    """Extracts clamped dynamic TTS parameters, TTS-block emotion, and standalone emotion."""
    params: dict[str, Any] = {}
    tts_emotion: str | None = None
    standalone_emotion: str | None = None

    tts_match = _RE_TTS_BLOCK.search(sanitized)
    if tts_match:
        tts_block = tts_match.group(1)
        val_speed = _extract_numeric_param(tts_block, _RE_PARAM_SPEED, float, clamp_dynamic_speed)
        if val_speed is not None:
            params["speed"] = val_speed
        val_temp = _extract_numeric_param(tts_block, _RE_PARAM_TEMP, float, clamp_dynamic_temperature)
        if val_temp is not None:
            params["temperature"] = val_temp
            params["temp"] = val_temp
        val_top_k = _extract_numeric_param(tts_block, _RE_PARAM_TOP_K, int, clamp_dynamic_top_k)
        if val_top_k is not None:
            params["top_k"] = val_top_k
        val_top_p = _extract_numeric_param(tts_block, _RE_PARAM_TOP_P, float, clamp_dynamic_top_p)
        if val_top_p is not None:
            params["top_p"] = val_top_p
        val_frag = _extract_numeric_param(tts_block, _RE_PARAM_FRAG, float, clamp_dynamic_fragment_interval)
        if val_frag is not None:
            params["fragment_interval"] = val_frag
        emo_match_tts = _RE_PARAM_EMOTION.search(tts_block)
        if emo_match_tts:
            tts_emotion = _normalize_valid_emotion(emo_match_tts.group(1))

    emo_match = _RE_PARAM_EMOTION.search(sanitized)
    if emo_match:
        standalone_emotion = _normalize_valid_emotion(emo_match.group(1))

    return params, tts_emotion, standalone_emotion


def merge_adaptive_tts_options(
    opts: dict[str, Any],
    *,
    text_context: str,
    emo: str | None,
    user_options: dict[str, Any],
    tts_speed: float | None,
    tts_temperature: float | None,
    tts_top_k: int | None,
    tts_top_p: float | None,
    tts_fragment_interval: float | None,
) -> dict[str, Any]:
    """Merges adaptive prosody baseline and dynamic LLM TTS overrides into option dict."""
    adaptive_calc = calculate_adaptive_prosody(text=text_context, emotion=emo, base_params=opts)
    if "speed" not in opts and "speed_factor" not in opts:
        opts["speed"] = adaptive_calc["speed"]
        opts["speed_factor"] = adaptive_calc["speed"]
    if "temperature" not in opts and "temp" not in opts:
        opts["temperature"] = adaptive_calc["temperature"]
        opts["temp"] = adaptive_calc["temperature"]
    if "top_k" not in opts:
        opts["top_k"] = adaptive_calc["top_k"]
    if "top_p" not in opts:
        opts["top_p"] = adaptive_calc["top_p"]
    if "fragment_interval" not in opts:
        opts["fragment_interval"] = adaptive_calc["fragment_interval"]

    if tts_speed is not None and not {"speed", "speed_factor"}.intersection(user_options):
        opts["speed"] = tts_speed
        opts["speed_factor"] = tts_speed
    if tts_temperature is not None and not {"temperature", "temp"}.intersection(user_options):
        opts["temperature"] = tts_temperature
        opts["temp"] = tts_temperature
    if tts_top_k is not None and "top_k" not in user_options:
        opts["top_k"] = tts_top_k
    if tts_top_p is not None and "top_p" not in user_options:
        opts["top_p"] = tts_top_p
    if tts_fragment_interval is not None and "fragment_interval" not in user_options:
        opts["fragment_interval"] = tts_fragment_interval
    if emo:
        opts["emotion"] = emo
    return opts


def resolve_fallback_bilingual_text(
    sanitized: str,
    *,
    chinese_extracted: str,
    japanese_extracted: str,
    emotion_extracted: str,
    unlabeled_text_mode: bool,
    emitted_japanese_len: int,
) -> tuple[str, str, str | None, bool]:
    """Extracts Chinese, Japanese, lead emotion, and japanese_from_chinese flag for non-JSON fallback."""
    ch_match = _RE_CHINESE_FIELD.search(sanitized)
    if ch_match:
        chinese_extracted = unescape_json_string(ch_match.group(1))
    ja_match = _RE_JAPANESE_FIELD.search(sanitized)
    if ja_match:
        japanese_extracted = unescape_json_string(ja_match.group(1))

    lead_emotion: str | None = None
    if not ch_match and not ja_match:
        labelled = _normalize_fallback_labels(sanitized)
        ch_fallback = _fallback_sections(labelled, chinese=True)
        ja_fallback = _fallback_sections(labelled, chinese=False)
        if ch_fallback:
            chinese_extracted = ch_fallback[0].strip()
        if ja_fallback:
            japanese_extracted = ja_fallback[0].strip()
            emotion_label = _RE_EMOTION_LABEL_LINE.search(labelled)
            if emotion_label and not emotion_extracted:
                label_emo = _normalize_valid_emotion(emotion_label.group(1).strip(" \t*。."))
                if label_emo:
                    lead_emotion = label_emo
        if not chinese_extracted or unlabeled_text_mode:
            if ja_fallback and not ch_fallback:
                chinese_extracted = _before_japanese_label(labelled).strip() or japanese_extracted
            elif ja_fallback:
                chinese_extracted = japanese_extracted
            else:
                chinese_extracted = sanitized

    if chinese_extracted and "【" in chinese_extracted and "】" in chinese_extracted:
        brackets = list(_RE_BRACKETED_JAPANESE.finditer(chinese_extracted))
        if brackets:
            ja_bracket = None
            for m in brackets:
                if _is_bracketed_japanese_line(m.group(1)):
                    if ja_bracket is None:
                        ja_bracket = m
                elif not emotion_extracted and not lead_emotion:
                    found_emo, _ = extract_bracketed_emotion(m.group(0))
                    if found_emo:
                        lead_emotion = found_emo
            if ja_bracket and (not japanese_extracted or japanese_extracted == chinese_extracted):
                japanese_extracted = ja_bracket.group(1).strip()
            chinese_extracted = _RE_BRACKETED_JAPANESE_STRIP.sub("", chinese_extracted).strip()

    chinese_extracted = _RE_BOLD_SPAN.sub(r"\1", chinese_extracted)
    japanese_from_chinese = False
    if not japanese_extracted:
        japanese_extracted = chinese_extracted
        japanese_from_chinese = True
    elif (not ch_match and not ja_match) or emitted_japanese_len == 0:
        japanese_extracted = _RE_BOLD_SPAN.sub(r"\1", japanese_extracted)

    return chinese_extracted, japanese_extracted, lead_emotion, japanese_from_chinese


def extract_streaming_chinese_step(
    sanitized: str,
    labelled: str,
    *,
    is_inside_think: bool,
    unlabeled_text_mode: bool,
    chinese_extracted: str,
) -> tuple[str | None, bool, bool, bool]:
    """Resolves incremental Chinese text for legacy JSON or plain-text fallback chunks.

    Returns ``(new_chinese_or_none, leave_unlabeled, set_plain_fallback, enter_unlabeled)``.
    """
    ch_match = _RE_CHINESE_FIELD.search(sanitized)
    if ch_match:
        return unescape_json_string(ch_match.group(1)), True, False, False

    ch_fallback = _fallback_sections(labelled, chinese=True)
    if ch_fallback:
        current_ch, still_open = ch_fallback
        if still_open:
            current_ch = _trim_partial_japanese_label(current_ch).rstrip(" \t*-•·#")
        current_ch = _visible_fallback_chinese(current_ch, is_closed=not still_open)
        return (current_ch if current_ch and current_ch != chinese_extracted else None), True, True, False

    if not sanitized.lstrip().startswith(("{", "```")):
        current_ch = _visible_fallback_chinese(_before_japanese_label(labelled))
        if not is_inside_think and (
            unlabeled_text_mode or (not chinese_extracted and len(current_ch) > _PLAIN_TEXT_MIN_CHARS)
        ):
            return current_ch, False, True, True
    return None, False, False, False


def extract_streaming_japanese_step(
    sanitized: str,
    labelled: str,
    *,
    is_plain_text_fallback: bool,
) -> tuple[str | None, bool, bool]:
    """Resolves incremental Japanese text for legacy JSON or plain-text fallback chunks.

    Returns ``(current_ja_or_none, is_closed, check_lead_emotion)``.
    """
    ja_match = _RE_JAPANESE_FIELD.search(sanitized)
    if ja_match:
        current_ja = unescape_json_string(ja_match.group(1))
        is_ja_closed = bool(
            _RE_JAPANESE_CLOSED.search(sanitized)
            or sanitized.rstrip().endswith(('"}', '"}`', '"} \n`', '"} \n'))
        )
        return current_ja, is_ja_closed, True
    if is_plain_text_fallback:
        ja_fallback = _fallback_sections(labelled, chinese=False)
        if ja_fallback:
            current_ja = _strip_streaming_bold(ja_fallback[0], is_closed=not ja_fallback[1]).lstrip()
            return current_ja, False, False
    return None, False, False

