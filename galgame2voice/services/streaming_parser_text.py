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
from galgame2voice.utils.japanese_phonetics import STAGE_CUE_EXACT_SET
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
# Every 中文：/日文： label of a plain reply, in either order and as often as the model repeats them.
_RE_FALLBACK_LABEL = re.compile(r'(中文|Chinese|日文|日语|日本語|日本语|Japanese)[:：]\s*', flags=re.IGNORECASE)
_RE_JSON_BLOCK = re.compile(r'\{.*\}', flags=re.DOTALL)
_RE_BRACKETED_JAPANESE = re.compile(r'【([^】]+)】')
_RE_BRACKETED_JAPANESE_STRIP = re.compile(r'【[^】]+】')
# Japanese in 【】 has kana; 【微笑】 or 【叹气】 is a stage direction, not the line to voice.
_RE_KANA = re.compile(r'[\u3041-\u3096\u30a1-\u30fa\uff66-\uff9d]')
_RE_EMOTION_TAG_PREFIX = re.compile(r'^(?:情绪|心情|状态|emotion|emo)[:：\s]*', flags=re.IGNORECASE)
# A JSON object opening after a preamble ("好的～" + {"tts": ...), or a brace still waiting for its key.
_RE_JSON_OBJECT_START = re.compile(r'\{\s*(?:["\']|$)')
# 日语 and 日本語 are as common as 日文 when a model labels the two parts itself.
_JAPANESE_FALLBACK_LABELS = tuple(
    form.format(name)
    for name in ("日文", "日语", "日本語", "日本语", "japanese", "日文原文", "日语原文", "日文翻译", "日语翻译", "日文翻譯")
    for form in (
        "{}:", "{}：", "*{}:", "*{}：", "*{}*:", "*{}*：", "**{}:", "**{}：", "**{}**:", "**{}**：",
        "# {}\n", "## {}\n", "### {}\n", "【{}】", "（{}）", "({})",
    )
)
_MAX_JAPANESE_FALLBACK_LABEL_LEN = max(len(label) for label in _JAPANESE_FALLBACK_LABELS)
_PLAIN_TEXT_MIN_CHARS = 15
# **你好呀** in a plain-text reply; a lone * (2*3=6) stays.
_RE_BOLD_SPAN = re.compile(r"\*\*([^*\n]+?)\*\*")

_RE_MD_CODE_BLOCK = re.compile(r'```(?:json)?\s*', flags=re.IGNORECASE)
_RE_MD_LEADING_BACKTICK = re.compile(r'^`\s*', flags=re.MULTILINE)
_RE_INCOMPLETE_UNICODE = re.compile(r'(?<!\\)(?:\\\\)*(\\u[0-9a-fA-F]{0,3})$')
_RE_TRAILING_BACKSLASHES = re.compile(r'\\+$')

_RE_TTS_BLOCK = re.compile(r'["\']?tts["\']?\s*:\s*\{([^}]*)')
_RE_PARAM_SPEED = re.compile(r'["\']?(?:speed|speed_factor)["\']?\s*:\s*["\']?(-?[0-9]*\.?[0-9]+)["\']?')
_RE_PARAM_TEMP = re.compile(r'["\']?(?:temp|temperature)["\']?\s*:\s*["\']?(-?[0-9]*\.?[0-9]+)["\']?')
_RE_PARAM_TOP_K = re.compile(r'["\']?top_?k["\']?\s*:\s*["\']?([0-9]+)["\']?', flags=re.IGNORECASE)
_RE_PARAM_TOP_P = re.compile(r'["\']?top_?p["\']?\s*:\s*["\']?(-?[0-9]*\.?[0-9]+)["\']?', flags=re.IGNORECASE)
_RE_PARAM_FRAG = re.compile(r'["\']?(?:fragment_interval|interval|pause)["\']?\s*:\s*["\']?(-?[0-9]*\.?[0-9]+)["\']?', flags=re.IGNORECASE)
_RE_PARAM_EMOTION = re.compile(r'["\']?emotion["\']?\s*:\s*["\']?([a-zA-Z\u4e00-\u9fa5]+)["\']?')

_RE_THINK_BLOCK_CLOSED = re.compile(
    r"<\s*(think(?:ing)?|thought|reasoning)\b(?:[^>]*?/\s*>|[^>]*>.*?</\s*\1\s*>)",
    flags=re.IGNORECASE | re.DOTALL,
)
_RE_THINK_BLOCK_UNCLOSED = re.compile(
    r"<\s*(think(?:ing)?|thought|reasoning)\b.*$",
    flags=re.IGNORECASE | re.DOTALL,
)
_RE_THINK_TAG_PREFIX_PENDING = re.compile(r"<\s*([a-zA-Z]{0,9})$")
_RE_THINK_TAG_ORPHAN_CLOSE = re.compile(
    r"</\s*(think(?:ing)?|thought|reasoning)\b[^>]*>",
    flags=re.IGNORECASE,
)
_RE_THINK_TAG_ORPHAN_CLOSE_PREFIX = re.compile(
    r"^.*</\s*(think(?:ing)?|thought|reasoning)\b[^>]*>",
    flags=re.IGNORECASE | re.DOTALL,
)
_RE_LEADING_THINK_OPEN = re.compile(
    r"^<\s*(?:think(?:ing)?|thought|reasoning)(?:\s|>|/)",
    flags=re.IGNORECASE,
)
_RE_MD_FENCE_PREFIX = re.compile(r"^`{1,3}(?:j(?:s(?:o(?:n)?)?)?)?$", flags=re.IGNORECASE)
_RE_LEADING_MD_FENCE = re.compile(r"^```(?:json)?\s*", flags=re.IGNORECASE)
# Models dress their own labels up as **中文：** or 【日文】; read those as the plain 中文：/日文： labels.
_LABEL_NAMES = r"中文|Chinese|日文|日语|日本語|日本语|Japanese"
_LABEL_SUFFIX = r"(?:翻译|翻譯|原文|译文|譯文|[ \t]*[（(][ \t]*[A-Za-z]{1,10}[ \t]*[）)])*"
_RE_LEADING_CHINESE_LABEL = re.compile(
    rf"^(?:\*{{1,2}}[ \t]*)?(?:中文|Chinese){_LABEL_SUFFIX}[ \t]*\*{{0,2}}[ \t]*[:：]"
    rf"|^[【（(][ \t]*(?:中文|Chinese){_LABEL_SUFFIX}[ \t]*[】）)]"
    rf"|^#{{1,6}}[ \t]*(?:中文|Chinese){_LABEL_SUFFIX}(?:[ \t]*[:：]|[ \t]*$)",
    flags=re.IGNORECASE | re.MULTILINE,
)
_CHINESE_FALLBACK_LABELS = tuple(
    form.format(name)
    for name in ("中文", "chinese", "中文翻译", "中文翻譯", "中文译文")
    for form in (
        "{}:", "{}：", "*{}:", "*{}：", "*{}*:", "*{}*：", "**{}:", "**{}：", "**{}**:", "**{}**：",
        "【{}】", "（{}）", "({})", "# {}\n", "## {}\n", "### {}\n",
    )
)
_MAX_CHINESE_FALLBACK_LABEL_LEN = max(len(label) for label in _CHINESE_FALLBACK_LABELS)
_RE_BOLD_FALLBACK_LABEL = re.compile(
    rf"(\*{{1,2}})({_LABEL_NAMES}){_LABEL_SUFFIX}(?:\1[ \t]*([:：])|[ \t]*([:：])(?:\1|\*(?=$)|(?=$)))",
    flags=re.IGNORECASE,
)
_RE_BRACKET_FALLBACK_LABEL = re.compile(
    rf"【[ \t]*({_LABEL_NAMES}){_LABEL_SUFFIX}[ \t]*】[ \t]*[:：]?[ \t]*"
    rf"|^[ \t]*(?:(?:[-*•·]|\d{{1,2}}[.、)）])[ \t]+)?[（(][ \t]*({_LABEL_NAMES}){_LABEL_SUFFIX}[ \t]*[）)][ \t]*[:：]?[ \t]*",
    flags=re.IGNORECASE | re.MULTILINE,
)
# 中文翻译： / 日文原文： / 日文（Japanese）：: a word or a gloss after the label name is still the label.
_RE_SUFFIXED_FALLBACK_LABEL = re.compile(
    rf"({_LABEL_NAMES})(?:翻译|翻譯|原文|译文|譯文|[ \t]*[（(][ \t]*[A-Za-z]{{1,10}}[ \t]*[）)])+[ \t]*([:：])",
    flags=re.IGNORECASE,
)
# "### 中文" on a line of its own, or "### 中文：..." as a Markdown heading.
_RE_HEADING_FALLBACK_LABEL = re.compile(
    rf"^[ \t]*#{{1,6}}[ \t]*({_LABEL_NAMES}){_LABEL_SUFFIX}(?:[ \t]*[:：][ \t]*|[ \t]*(?:\n|$))",
    flags=re.IGNORECASE | re.MULTILINE,
)
# "- 中文：…" / "1. 中文：…": a list marker in front of a normalized label is not part of the reply.
_RE_LISTED_FALLBACK_LABEL = re.compile(
    rf"^[ \t]*(?:[-*•·]|\d{{1,2}}[.、)）])[ \t]+(?=(?:{_LABEL_NAMES})[:：])",
    flags=re.IGNORECASE | re.MULTILINE,
)
# 情绪：开心 on a line of its own after the 日文： part names the emotion; it is not a line to voice.
_RE_EMOTION_LABEL_LINE = re.compile(
    r"(?:^|\n)[ \t]*\**[ \t]*(?:情绪|心情|emotion)[ \t]*\**[ \t]*[:：][ \t]*([^\n]*)",
    flags=re.IGNORECASE,
)
# 日文（Japanese）： while its gloss is still being written.
_RE_PARTIAL_GLOSSED_JAPANESE_LABEL = re.compile(
    r"(?:\*{1,2})?(?:日文|日语|日本語|日本语)[ \t]*[（(][ \t]*[A-Za-z]{0,10}[ \t]*(?:[）)][ \t]*\*{0,2}[ \t]*)?$"
)
# A list marker, heading hashes, or bold stars at the tail that may precede a 日文： label.
_RE_TRAILING_LABEL_MARKER = re.compile(
    r"(?:^|\n)[ \t]*(?:[-*•·]+|#{1,6}|\d{1,2}[.、)）]?)[ \t]*\Z|[ \t]*\*+[ \t]*\Z"
)
_RE_UNCLOSED_ASTERISK_START = re.compile(r"(?<!\*)\*(?!\*)(?!(?<=[A-Za-z0-9]\*)[A-Za-z0-9])")

_QUOTE_PAIRS = (("「", "」"), ("『", "』"), ("“", "”"))
_QUOTE_CLOSERS = ("」", "』", "”", '"')


def _normalize_fallback_labels(text: str) -> str:
    """Turns **中文：** and 【中文】 headers into the plain 中文： labels the fallback reads."""
    text = _RE_SUFFIXED_FALLBACK_LABEL.sub(r"\1\2", text)
    text = _RE_HEADING_FALLBACK_LABEL.sub(r"\1：", text)
    text = _RE_BOLD_FALLBACK_LABEL.sub(lambda m: m.group(2) + (m.group(3) or m.group(4)), text)
    text = _RE_BRACKET_FALLBACK_LABEL.sub(lambda m: (m.group(1) or m.group(2)) + "：", text)
    return _RE_LISTED_FALLBACK_LABEL.sub("", text)


def _strip_closed_think_blocks(buffer: str) -> str:
    """Removes all matched <think>...</think> blocks, handling nested pairs."""
    cleaned = buffer
    prev = None
    while prev != cleaned:
        prev = cleaned
        cleaned = _RE_THINK_BLOCK_CLOSED.sub("", cleaned)
    return cleaned


def _check_leading_think_open(stripped: str) -> bool | None:
    """Returns True if buffer starts with an opening reasoning tag, False if ruled out, None if still partial."""
    if not stripped:
        return None
    if _RE_LEADING_THINK_OPEN.match(stripped):
        return True
    if stripped.startswith("<"):
        tail = stripped[1:].lstrip().lower()
        if not tail or any(tag.startswith(tail) for tag in ("think", "thinking", "thought", "reasoning")):
            return None
    return False


def _classify_reply_head(text: str) -> str:
    """Classifies leading effective text as 'wait', 'json_or_label', or 'prose'."""
    leading = text.lstrip()
    if not leading or _RE_MD_FENCE_PREFIX.match(leading):
        return "wait"
    after_fence = _RE_LEADING_MD_FENCE.sub("", leading).lstrip()
    if not after_fence:
        return "wait"
    if after_fence[0] == "{":
        return "json_or_label"
    if after_fence[0] == "[":
        rest = after_fence[1:].lstrip()
        if not rest:
            return "wait"
        return "json_or_label" if rest[0] in ("{", '"', "]") else "prose"
    if _RE_LEADING_CHINESE_LABEL.match(after_fence):
        return "json_or_label"
    low = after_fence.lower()
    if len(low) < _MAX_CHINESE_FALLBACK_LABEL_LEN and any(label.startswith(low) for label in _CHINESE_FALLBACK_LABELS):
        return "wait"
    return "prose"


def _strip_think_buffer(
    buffer: str,
    is_final: bool = False,
    *,
    unclosed_pattern: Any = _RE_THINK_BLOCK_UNCLOSED,
) -> tuple[str, bool, bool]:
    """Strips closed/unclosed think blocks and reports whether the buffer is frozen inside an open think block."""
    if not buffer:
        return "", False, False

    cleaned = _strip_closed_think_blocks(buffer)

    m_unclosed = unclosed_pattern.search(cleaned)
    if m_unclosed:
        effective = _RE_THINK_TAG_ORPHAN_CLOSE_PREFIX.sub("", cleaned[: m_unclosed.start()])
        return effective, True, ">" in cleaned[m_unclosed.start() :]

    m_pfx = _RE_THINK_TAG_PREFIX_PENDING.search(cleaned)
    if m_pfx:
        pfx = m_pfx.group(1).lower()
        if (pfx == "" and not is_final) or (
            pfx and any(tag.startswith(pfx) for tag in ("think", "thinking", "thought", "reasoning"))
        ):
            effective = _RE_THINK_TAG_ORPHAN_CLOSE_PREFIX.sub("", cleaned[: m_pfx.start()])
            return effective, True, False

    cleaned = _RE_THINK_TAG_ORPHAN_CLOSE_PREFIX.sub("", cleaned)
    return cleaned, False, False


def _strip_and_check_think_buffer(
    buffer: str,
    is_final: bool = False,
    *,
    unclosed_pattern: Any = _RE_THINK_BLOCK_UNCLOSED,
) -> tuple[str, bool]:
    """Strips closed thinking blocks, orphaned close tags, and checks if currently inside or pending think."""
    effective, inside, _ = _strip_think_buffer(buffer, is_final, unclosed_pattern=unclosed_pattern)
    return effective, inside


def count_orphan_think_closes(buffer: str, *, unclosed_pattern: Any = _RE_THINK_BLOCK_UNCLOSED) -> int:
    """Counts unmatched closing reasoning tags appearing before any unclosed opening tag."""
    without_closed = _strip_closed_think_blocks(buffer)
    m_unclosed = unclosed_pattern.search(without_closed)
    prefix_before_unclosed = without_closed[: m_unclosed.start()] if m_unclosed else without_closed
    return len(_RE_THINK_TAG_ORPHAN_CLOSE.findall(prefix_before_unclosed))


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


def _fallback_sections(labelled: str, chinese: bool) -> tuple[str, bool] | None:
    """All the 中文： parts (or all the 日文： parts) of a labelled plain reply, in order."""
    labels = list(_RE_FALLBACK_LABEL.finditer(labelled))
    joined = ""
    found = still_open = False
    for i, label in enumerate(labels):
        if (label.group(1).lower() in ("中文", "chinese")) != chinese:
            continue
        end = labels[i + 1].start() if i + 1 < len(labels) else len(labelled)
        part = labelled[label.end():end]
        if not chinese:
            part = _RE_EMOTION_LABEL_LINE.sub("", part)
        if joined and part and not joined[-1].isspace():
            joined += "\n"
        joined += part
        found = True
        still_open = i + 1 == len(labels)
    return (joined, still_open) if found else None


def _before_japanese_label(labelled: str) -> str:
    """Everything before a 日文： label, held back while such a label may be forming."""
    label = _RE_FALLBACK_LABEL.search(labelled)
    if label:
        return labelled[:label.start()].rstrip(" \t*-•·#")
    return _trim_partial_japanese_label(labelled).rstrip(" \t*-•·#")


def _trim_partial_japanese_label(text: str) -> str:
    """Holds back a tail that may still grow into the 日文：/Japanese: label."""
    glossed = _RE_PARTIAL_GLOSSED_JAPANESE_LABEL.search(text)
    if glossed:
        text = text[:glossed.start()]
    else:
        lowered = text.lower()
        for size in range(min(len(lowered), _MAX_JAPANESE_FALLBACK_LABEL_LEN), 0, -1):
            if any(label.startswith(lowered[-size:]) for label in _JAPANESE_FALLBACK_LABELS):
                text = text[:-size]
                break
    return _RE_TRAILING_LABEL_MARKER.sub("", text)


def _strip_streaming_bold(text: str, *, is_closed: bool = False) -> str:
    """Strips closed **bold** spans; while streaming, holds back a trailing * or unclosed ** on the last line."""
    text = _RE_BOLD_SPAN.sub(r"\1", text)
    if is_closed:
        return text
    line_start = text.rfind("\n") + 1
    open_bold = text.find("**", line_start)
    if open_bold != -1:
        return text[:open_bold]
    if text.endswith("*"):
        return text[:-1]
    return text


def _show_streaming_asterisk_actions(text: str, *, is_closed: bool = False) -> str:
    """Converts closed *action*/*emphasis* spans for display; while streaming, holds back an unclosed *."""
    from galgame2voice.services.chat_pipelines.line_scanner import show_asterisk_actions

    text = show_asterisk_actions(text)
    if is_closed:
        return text
    line_start = text.rfind("\n") + 1
    m_ast = _RE_UNCLOSED_ASTERISK_START.search(text, line_start)
    if m_ast is not None and len(text) - m_ast.start() <= 32:
        return text[:m_ast.start()]
    return text


def _is_bracketed_japanese_line(text: str) -> bool:
    """True when a 【...】 block is a spoken Japanese line rather than a stage direction or emotion tag."""
    if not _RE_KANA.search(text):
        return False
    stripped = text.strip()
    if stripped in STAGE_CUE_EXACT_SET:
        return False
    candidate = _RE_EMOTION_TAG_PREFIX.sub("", stripped).strip().lower()
    return candidate not in EMOTION_NAME_MAP


def _visible_fallback_chinese(text: str, *, is_closed: bool = False) -> str:
    """The part of a non-JSON reply that finalize() keeps as Chinese, so far."""
    json_start = _RE_JSON_OBJECT_START.search(text)
    if json_start:
        text = text[:json_start.start()]
    text = _RE_BRACKETED_JAPANESE_STRIP.sub("", text)
    unclosed = text.find("【")
    if unclosed != -1:
        text = text[:unclosed]
    text = _strip_streaming_bold(text, is_closed=is_closed)
    return _show_streaming_asterisk_actions(text, is_closed=is_closed).strip()


def clean_markdown_delimiters(text: str) -> str:
    """Strips markdown ```json and ``` code block wrappers."""
    cleaned = _RE_MD_CODE_BLOCK.sub("", text)
    return _RE_MD_LEADING_BACKTICK.sub("", cleaned)


def strip_incomplete_escape(s: str) -> str:
    """Strips trailing incomplete unicode or dangling backslash escape sequence."""
    u_match = _RE_INCOMPLETE_UNICODE.search(s)
    if u_match:
        return s[:-len(u_match.group(1))]
    m = _RE_TRAILING_BACKSLASHES.search(s)
    if m and len(m.group(0)) % 2 == 1:
        return s[:-1]
    return s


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

