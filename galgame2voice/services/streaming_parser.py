"""
Streaming Bilingual Parser for galgame2voice.
Incremental state machine for parsing streaming LLM output tokens into
immediate Chinese delta text, dynamic voice prosody parameters, emotion state,
and completed Japanese sentence chunks.
Decoupled from chat orchestration for clean architecture, high maintainability,
and isolated unit testing.
"""

import json
import logging
import re
from typing import Any

from galgame2voice.services.emotion_classifier import (
    EMOTION_NAME_MAP,
    VALID_EMOTIONS,
    classify_emotion,
    detect_emotion_cue,
    extract_bracketed_emotion,
)
from galgame2voice.utils.japanese_phonetics import (
    STAGE_CUE_EXACT_SET,
    clean_japanese_parentheses,
    extract_stage_directions_and_emotion,
    has_kana,
    is_chinese_voice_text,
)
from galgame2voice.utils.prosody import (
    clamp_dynamic_speed,
    clamp_dynamic_temperature,
    clamp_dynamic_top_k,
    clamp_dynamic_top_p,
    clamp_dynamic_fragment_interval,
    calculate_adaptive_prosody,
)
from galgame2voice.utils.text_splitter import (
    split_japanese_sentences,
    ends_inside_number,
    has_unclosed_cue_brackets,
    is_natural_clause_boundary,
    is_short_salutation,
)

logger = logging.getLogger("galgame2voice.services.streaming_parser")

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
_RE_THINK_TAG_PREFIX_PENDING = re.compile(
    r"<\s*([a-zA-Z]{0,9})$",
)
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


def _strip_and_check_think_buffer(buffer: str, is_final: bool = False) -> tuple[str, bool]:
    """
    Strips closed thinking blocks, orphaned close tags, and checks if the buffer
    is currently inside an unclosed thinking block or typing a thinking tag prefix.
    Returns:
        (effective_text, is_inside_or_pending_think)
    """
    effective, inside, _ = _strip_think_buffer(buffer, is_final)
    return effective, inside


def _strip_think_buffer(buffer: str, is_final: bool = False) -> tuple[str, bool, bool]:
    """``_strip_and_check_think_buffer`` plus whether the buffer ends inside a think block whose opening tag is
    complete. Appending text without a ``>`` to such a buffer cannot change the first two values: every block
    match and every closing tag ends at a ``>``, and the unclosed block still starts at the same place."""
    if not buffer:
        return "", False, False

    # 1. Strip all closed think blocks (loop to handle nested blocks)
    cleaned = _strip_closed_think_blocks(buffer)

    # 2. Check for unclosed think block (opening tag started, with or without '>')
    m_unclosed = _RE_THINK_BLOCK_UNCLOSED.search(cleaned)
    if m_unclosed:
        effective = _RE_THINK_TAG_ORPHAN_CLOSE_PREFIX.sub("", cleaned[: m_unclosed.start()])
        return effective, True, ">" in cleaned[m_unclosed.start() :]

    # 3. Check for partial prefix at the tail (e.g. "<", "<th", "<thought")
    m_pfx = _RE_THINK_TAG_PREFIX_PENDING.search(cleaned)
    if m_pfx:
        pfx = m_pfx.group(1).lower()
        if (pfx == "" and not is_final) or (
            pfx and any(tag.startswith(pfx) for tag in ("think", "thinking", "thought", "reasoning"))
        ):
            effective = _RE_THINK_TAG_ORPHAN_CLOSE_PREFIX.sub("", cleaned[: m_pfx.start()])
            return effective, True, False

    # 4. Strip orphaned closing tags and all thinking text preceding them
    cleaned = _RE_THINK_TAG_ORPHAN_CLOSE_PREFIX.sub("", cleaned)

    return cleaned, False, False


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


_QUOTE_PAIRS = (("「", "」"), ("『", "』"), ("“", "”"))
_QUOTE_CLOSERS = ("」", "』", "”", '"')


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
        # 「待って！ is still waiting for its 」, and 「待って！」 may go on with って言ったのに.
        return sentences[:-1]
    if is_first and len(sentences) == 1:
        if ends_inside_number(last_sent):
            # "1," may still grow into "1,000"; wait for the next chunk.
            return sentences[:-1]
        clause = TRAILING_PUNCT_AND_CLOSING.sub('', last_sent)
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


# 情绪：开心 on a line of its own after the 日文： part names the emotion; it is not a line to voice.
_RE_EMOTION_LABEL_LINE = re.compile(
    r"(?:^|\n)[ \t]*\**[ \t]*(?:情绪|心情|emotion)[ \t]*\**[ \t]*[:：][ \t]*([^\n]*)", flags=re.IGNORECASE
)


def _fallback_sections(labelled: str, chinese: bool) -> tuple[str, bool] | None:
    """
    All the 中文： parts (or all the 日文： parts) of a labelled plain reply, in order.
    A model that alternates 中文：/日文： line by line keeps every line, not just the first pair.
    Returns the joined text and whether its last part still runs to the end of the buffer,
    or None when there is no such label.
    """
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


# 日文（Japanese）： while its gloss is still being written.
_RE_PARTIAL_GLOSSED_JAPANESE_LABEL = re.compile(
    r"(?:\*{1,2})?(?:日文|日语|日本語|日本语)[ \t]*[（(][ \t]*[A-Za-z]{0,10}[ \t]*(?:[）)][ \t]*\*{0,2}[ \t]*)?$"
)
# A list marker, heading hashes, or bold stars at the tail that may precede a 日文： label.
_RE_TRAILING_LABEL_MARKER = re.compile(
    r"(?:^|\n)[ \t]*(?:[-*•·]+|#{1,6}|\d{1,2}[.、)）]?)[ \t]*\Z|[ \t]*\*+[ \t]*\Z"
)


def _before_japanese_label(labelled: str) -> str:
    """
    The unlabeled Chinese of a reply such as 早上好！\n日文：おはよう！, that is
    everything before the 日文： label, held back while such a label may be forming.
    """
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


_RE_UNCLOSED_ASTERISK_START = re.compile(r"(?<!\*)\*(?!\*)(?!(?<=[A-Za-z0-9]\*)[A-Za-z0-9])")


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
    candidate = _RE_EMOTION_TAG_PREFIX.sub('', stripped).strip().lower()
    return candidate not in EMOTION_NAME_MAP


def _visible_fallback_chinese(text: str, *, is_closed: bool = False) -> str:
    """
    The part of a non-JSON reply that finalize() keeps as Chinese, so far.
    A JSON object after a preamble is left to the JSON path, 【日文】 blocks
    become the voice line, and an unclosed 【 may still turn into one.
    """
    json_start = _RE_JSON_OBJECT_START.search(text)
    if json_start:
        text = text[:json_start.start()]
    text = _RE_BRACKETED_JAPANESE_STRIP.sub('', text)
    unclosed = text.find('【')
    if unclosed != -1:
        text = text[:unclosed]
    text = _strip_streaming_bold(text, is_closed=is_closed)
    return _show_streaming_asterisk_actions(text, is_closed=is_closed).strip()


class StreamingBilingualParser:
    """
    Incremental state machine for parsing streaming LLM output tokens into
    immediate Chinese delta text, emotion state, and completed Japanese sentence chunks.
    Robust against markdown code fences, unescaped characters, partial JSON tokens,
    Unicode escape sequences split across chunks, and non-JSON fallback text.
    """

    def __init__(self, *, speaker_name: str | None = None):
        # Import after class initialization to avoid the pipeline package's
        # public exports importing this parser while it is still being defined.
        from galgame2voice.services.chat_pipelines.line_scanner import LineScanner

        self.line_scanner = LineScanner(speaker_name=speaker_name)
        self._lines_started = False
        self.lines_truncated = False
        self.buffer: str = ""
        # Strip result kept while the buffer is inside a think block with a complete opening tag (see feed_chunk).
        self._think_frozen: tuple[str, bool] | None = None
        # Hold back non-JSON text until a closing reasoning tag or finalize(), because local
        # inference servers often pre-fill <think> in the prompt template and stream only </think>.
        self._orphan_close_count: int = 0
        # Bumps when an unmatched close tag throws away text the scanner already treated as the reply.
        self.reply_generation: int = 0
        self._started_with_open_think: bool | None = None
        self._scanner_deferred: bool = False
        self._needs_effective_replay: bool = False
        self.is_thinking: bool = False
        self.chinese_extracted: str = ""
        self.japanese_extracted: str = ""
        self.emotion_extracted: str = ""
        self.emitted_chinese_len: int = 0
        # Character cursor in the original extracted Japanese text, including
        # whitespace/newline offsets. It also survives the first-comma splitter
        # switching back to strict sentence mode after its first emission.
        self.emitted_japanese_len: int = 0
        self.first_sentence_emitted: bool = False
        self.is_plain_text_fallback: bool = False
        # The reply had no Japanese, so its Chinese text is what gets voiced.
        self.japanese_from_chinese: bool = False
        # Streaming a reply with neither JSON fields nor 中文：/日文： labels.
        self._unlabeled_text_mode: bool = False
        # Put between a streamed preamble and the reply that follows it.
        self._chinese_separator: str = ""
        self.tts_speed: float | None = None
        self.tts_temperature: float | None = None
        self.tts_top_k: int | None = None
        self.tts_top_p: float | None = None
        self.tts_fragment_interval: float | None = None
        self.tts_emotion: str | None = None
        self.tts_params: dict[str, Any] = {}

    def _advance_chinese(self, current_ch: str) -> str:
        """Updates extracted Chinese buffer and returns new incremental delta text."""
        new_delta = ""
        if len(current_ch) > self.emitted_chinese_len:
            new_delta = self._chinese_separator + current_ch[self.emitted_chinese_len:]
            self._chinese_separator = ""
            self.emitted_chinese_len = len(current_ch)
        self.chinese_extracted = current_ch
        return new_delta

    def _leave_unlabeled_text_mode(self) -> None:
        """
        Text streamed before the JSON fields or 中文： label turned out to be a
        preamble ("好的，以下是回复："). The real reply restarts the cursor, so it
        is shown in full after the preamble instead of from the preamble's length.
        """
        if not self._unlabeled_text_mode:
            return
        self._unlabeled_text_mode = False
        self.is_plain_text_fallback = False
        if self.emitted_chinese_len:
            self._chinese_separator = "\n"
        self.emitted_chinese_len = 0
        self.chinese_extracted = ""

    def _set_lead_emotion(self, emo: str) -> None:
        """Sets lead extracted emotion and defaults TTS emotion parameter if unset."""
        self.emotion_extracted = emo
        if self.tts_emotion is None:
            self.tts_emotion = emo
            self.tts_params["emotion"] = emo

    def clean_markdown_delimiters(self, text: str) -> str:
        """Strips markdown ```json and ``` code block wrappers."""
        cleaned = _RE_MD_CODE_BLOCK.sub('', text)
        return _RE_MD_LEADING_BACKTICK.sub('', cleaned)

    def _strip_incomplete_escape(self, s: str) -> str:
        """Strips trailing incomplete unicode or dangling backslash escape sequence."""
        u_match = _RE_INCOMPLETE_UNICODE.search(s)
        if u_match:
            return s[:-len(u_match.group(1))]

        m = _RE_TRAILING_BACKSLASHES.search(s)
        if m and len(m.group(0)) % 2 == 1:
            return s[:-1]

        return s

    def _unescape_json_string(self, raw_str: str) -> str:
        """Safely unescapes raw JSON string fragment."""
        safe_str = self._strip_incomplete_escape(raw_str)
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

    def get_emotion(self) -> str:
        """Returns the classified emotion for current extracted content."""
        return classify_emotion(self.chinese_extracted, self.japanese_extracted, self.emotion_extracted)

    def get_dynamic_tts_options(
        self,
        base_options: dict[str, Any] | None = None,
        adaptive_enabled: bool = True,
        sentence_text: str | None = None,
        emotion_override: str | None = None,
    ) -> dict[str, Any]:
        """
        Merges base session TTS options with dynamic parameters if adaptive_enabled is True.
        When adaptive_enabled is False, returns base_options without dynamic overrides.
        If explicit dynamic parameters are provided (e.g. from LLM JSON), uses them.
        Otherwise, applies fine-grained emotion archetype baseline + sentence nuance prosody.
        """
        opts = dict(base_options or {})
        if "ai_adaptive_voice" in opts or not adaptive_enabled:
            opts["ai_adaptive_voice"] = bool(adaptive_enabled)
        if not adaptive_enabled:
            return opts

        has_dynamic_llm = any(
            v is not None
            for v in (self.tts_speed, self.tts_temperature, self.tts_top_k, self.tts_top_p, self.tts_fragment_interval, self.tts_emotion)
        )
        has_explicit_emotion = bool(emotion_override or self.tts_emotion or opts.get("emotion"))

        # Backward compatibility for legacy tests checking get_dynamic_tts_options(base_opts) without sentence
        if not has_dynamic_llm and not has_explicit_emotion and not sentence_text and not self.is_plain_text_fallback:
            return opts

        # A line's own emotion (lines format) outranks the reply-level one.
        emo = emotion_override or self.tts_emotion or opts.get("emotion")
        if not emo and sentence_text:
            _, text_emo = extract_stage_directions_and_emotion(sentence_text)
            if text_emo:
                emo = text_emo
        effective_buf: str | None = None
        if not emo and self.buffer:
            effective_buf, _ = _strip_and_check_think_buffer(self.buffer)
            if effective_buf:
                _, text_emo = extract_stage_directions_and_emotion(effective_buf)
                if text_emo:
                    emo = text_emo
        if not emo:
            emo = self.get_emotion()

        text_context = sentence_text or self.japanese_extracted or self.chinese_extracted
        if not text_context:
            if effective_buf is None:
                effective_buf, _ = _strip_and_check_think_buffer(self.buffer)
            text_context = effective_buf
        adaptive_calc = calculate_adaptive_prosody(text=text_context, emotion=emo, base_params=opts)

        # Apply calculated baseline if not explicitly pinned in base_options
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

        # Lines-mode TTS fields are reply defaults; pinned user options win.
        user_options = (base_options or {}) if self.line_scanner.format == "lines" else {}
        if self.tts_speed is not None and not {"speed", "speed_factor"}.intersection(user_options):
            opts["speed"] = self.tts_speed
            opts["speed_factor"] = self.tts_speed
        if self.tts_temperature is not None and not {"temperature", "temp"}.intersection(user_options):
            opts["temperature"] = self.tts_temperature
            opts["temp"] = self.tts_temperature
        if self.tts_top_k is not None and "top_k" not in user_options:
            opts["top_k"] = self.tts_top_k
        if self.tts_top_p is not None and "top_p" not in user_options:
            opts["top_p"] = self.tts_top_p
        if self.tts_fragment_interval is not None and "fragment_interval" not in user_options:
            opts["fragment_interval"] = self.tts_fragment_interval
        if emo:
            opts["emotion"] = emo

        return opts

    def _parse_dynamic_tts_block(self, sanitized: str) -> None:
        """Extracts dynamic TTS parameters and emotion tags from regex matches in raw stream buffer."""
        tts_match = _RE_TTS_BLOCK.search(sanitized)
        if tts_match:
            tts_block = tts_match.group(1)

            val_speed = _extract_numeric_param(tts_block, _RE_PARAM_SPEED, float, clamp_dynamic_speed)
            if val_speed is not None:
                self.tts_speed = val_speed
                self.tts_params["speed"] = val_speed

            val_temp = _extract_numeric_param(tts_block, _RE_PARAM_TEMP, float, clamp_dynamic_temperature)
            if val_temp is not None:
                self.tts_temperature = val_temp
                self.tts_params["temperature"] = val_temp
                self.tts_params["temp"] = val_temp

            val_top_k = _extract_numeric_param(tts_block, _RE_PARAM_TOP_K, int, clamp_dynamic_top_k)
            if val_top_k is not None:
                self.tts_top_k = val_top_k
                self.tts_params["top_k"] = val_top_k

            val_top_p = _extract_numeric_param(tts_block, _RE_PARAM_TOP_P, float, clamp_dynamic_top_p)
            if val_top_p is not None:
                self.tts_top_p = val_top_p
                self.tts_params["top_p"] = val_top_p

            val_frag = _extract_numeric_param(tts_block, _RE_PARAM_FRAG, float, clamp_dynamic_fragment_interval)
            if val_frag is not None:
                self.tts_fragment_interval = val_frag
                self.tts_params["fragment_interval"] = val_frag

            emo_match_tts = _RE_PARAM_EMOTION.search(tts_block)
            if emo_match_tts:
                norm_emo = _normalize_valid_emotion(emo_match_tts.group(1))
                if norm_emo:
                    self.tts_emotion = norm_emo
                    self.emotion_extracted = norm_emo
                    self.tts_params["emotion"] = norm_emo

        # Standalone emotion extraction
        emo_match = _RE_PARAM_EMOTION.search(sanitized)
        if emo_match:
            norm_emo = _normalize_valid_emotion(emo_match.group(1))
            if norm_emo:
                self.emotion_extracted = norm_emo

    def _consume_completed_lines(self, completed_lines: list[Any]) -> tuple[str, list[str]]:
        if not self._lines_started:
            self._lines_started = True
            self.chinese_extracted = ""
            self.japanese_extracted = ""
            self.is_plain_text_fallback = False
        delta = "".join(line.zh for line in completed_lines)
        self.chinese_extracted += delta
        self.japanese_extracted += "".join(line.ja for line in completed_lines)
        if self.line_scanner.tts is not None:
            self._apply_parsed_json_dict({"tts": self.line_scanner.tts})
        elif not self.emotion_extracted:
            for line in completed_lines:
                if line.emotion:
                    self.emotion_extracted = line.emotion
                    break
        self.emitted_chinese_len = len(self.chinese_extracted)
        return delta, []

    def _reset_after_orphan_close(self) -> None:
        """Discards any buffered state accumulated before an unmatched closing reasoning tag."""
        self.reply_generation += 1
        self._scanner_deferred = False
        self._needs_effective_replay = True
        self._think_frozen = None
        self.line_scanner._reset_state()
        self._lines_started = False
        self.chinese_extracted = ""
        self.japanese_extracted = ""
        self.emotion_extracted = ""
        self.emitted_chinese_len = 0
        self.emitted_japanese_len = 0
        self.first_sentence_emitted = False
        self._unlabeled_text_mode = False
        self.is_plain_text_fallback = False
        self._chinese_separator = ""

    def feed_chunk(self, chunk: str) -> tuple[str, list[str]]:
        """
        Feeds an incoming stream token chunk.
        Returns:
            (new_chinese_delta, list_of_newly_completed_japanese_sentences)
        """
        if not chunk:
            return "", []

        self.buffer += chunk

        if self._started_with_open_think is None:
            self._started_with_open_think = _check_leading_think_open(self.buffer.lstrip())

        orphan_reset = False
        if self._lines_started and self.line_scanner.format == "lines":
            resets_before = self.line_scanner.orphan_resets
            completed_lines = self.line_scanner.feed(chunk)
            if self.line_scanner.orphan_resets == resets_before and self.line_scanner.format == "lines":
                self.is_thinking = False
                return self._consume_completed_lines(completed_lines)
            # An orphan closing reasoning tag reset line_scanner after draft lines.
            orphan_reset = True

        if ">" in chunk and "</" in self.buffer:
            without_closed = _strip_closed_think_blocks(self.buffer)
            m_unclosed = _RE_THINK_BLOCK_UNCLOSED.search(without_closed)
            prefix_before_unclosed = without_closed[: m_unclosed.start()] if m_unclosed else without_closed
            new_orphan_count = len(_RE_THINK_TAG_ORPHAN_CLOSE.findall(prefix_before_unclosed))
            if new_orphan_count > self._orphan_close_count:
                self._orphan_close_count = new_orphan_count
                orphan_reset = True

        if orphan_reset:
            self._reset_after_orphan_close()

        # Fast path while holding back potential un-prefixed thinking before a closing reasoning tag.
        if self._scanner_deferred and ">" not in chunk:
            self.is_thinking = True
            return "", []

        if self._think_frozen is not None and ">" not in chunk:
            # Inside a think block whose opening tag is complete, a chunk without '>' cannot finish a closing tag,
            # so the result stays the same. Rescanning the whole buffer here made long think blocks quadratic.
            effective_buffer, is_inside_think = self._think_frozen
        else:
            effective_buffer, is_inside_think, frozen = _strip_think_buffer(self.buffer)
            self._think_frozen = (effective_buffer, is_inside_think) if frozen else None

        if is_inside_think and not effective_buffer.strip():
            self.is_thinking = True
            if not (self._scanner_deferred or self._needs_effective_replay):
                self.line_scanner.feed(chunk)
            return "", []

        head = _classify_reply_head(effective_buffer)
        if head == "wait":
            self.is_thinking = False
            self._needs_effective_replay = True
            return "", []
        if head == "prose" and not (self._started_with_open_think is True and self._orphan_close_count == 0):
            self._scanner_deferred = True
            self._needs_effective_replay = True
            self.is_thinking = True
            return "", []

        self.is_thinking = False
        if self._scanner_deferred or self._needs_effective_replay:
            self._scanner_deferred = False
            self._needs_effective_replay = False
            self.line_scanner._reset_state()
            completed_lines = self.line_scanner.feed(effective_buffer)
        else:
            completed_lines = self.line_scanner.feed(chunk)

        if self.line_scanner.format == "lines":
            return self._consume_completed_lines(completed_lines)

        sanitized = self.clean_markdown_delimiters(effective_buffer)
        labelled = _normalize_fallback_labels(sanitized)

        new_chinese_delta = ""
        new_sentences: list[str] = []

        # 0. Dynamic TTS Parameter & Emotion Extraction
        self._parse_dynamic_tts_block(sanitized)

        # 1. Incremental Chinese Extraction
        ch_match = _RE_CHINESE_FIELD.search(sanitized)
        if ch_match:
            self._leave_unlabeled_text_mode()
            raw_ch = ch_match.group(1)
            current_ch = self._unescape_json_string(raw_ch)
            new_chinese_delta = self._advance_chinese(current_ch)
        else:
            # Fallback check: If the stream contains structured Chinese: / 中文:
            ch_fallback = _fallback_sections(labelled, chinese=True)
            if ch_fallback:
                self._leave_unlabeled_text_mode()
                self.is_plain_text_fallback = True
                current_ch, still_open = ch_fallback
                if still_open:
                    # No 日文： label yet, and its first characters must not be shown as Chinese.
                    current_ch = _trim_partial_japanese_label(current_ch).rstrip(" \t*-•·#")
                current_ch = _visible_fallback_chinese(current_ch, is_closed=not still_open)
                if current_ch and current_ch != self.chinese_extracted:
                    new_chinese_delta = self._advance_chinese(current_ch)
            elif not sanitized.lstrip().startswith(("{", "```")):
                # Plain text keeps streaming once detected; only the first
                # characters wait, in case JSON or a 中文： label follows.
                current_ch = _visible_fallback_chinese(_before_japanese_label(labelled))
                if not is_inside_think and (
                    self._unlabeled_text_mode
                    or (
                        not self.chinese_extracted and len(current_ch) > _PLAIN_TEXT_MIN_CHARS
                    )
                ):
                    self._unlabeled_text_mode = True
                    self.is_plain_text_fallback = True
                    new_chinese_delta = self._advance_chinese(current_ch)

        if not self.emotion_extracted:
            lead_emo = None
            if self.chinese_extracted:
                lead_emo, _ = extract_bracketed_emotion(self.chinese_extracted)
            if not lead_emo and self.japanese_extracted:
                lead_emo, _ = extract_bracketed_emotion(self.japanese_extracted)
            if lead_emo:
                self._set_lead_emotion(lead_emo)

        # 2. Incremental Japanese Sentence Slicing
        ja_match = _RE_JAPANESE_FIELD.search(sanitized)
        if ja_match:
            raw_ja = ja_match.group(1)
            current_ja = self._unescape_json_string(raw_ja)
            self.japanese_extracted = current_ja

            if not self.emotion_extracted:
                lead_emo_ja, _ = extract_bracketed_emotion(self.japanese_extracted)
                if lead_emo_ja:
                    self._set_lead_emotion(lead_emo_ja)

            is_ja_closed = bool(
                _RE_JAPANESE_CLOSED.search(sanitized)
                or sanitized.rstrip().endswith(('"}', '"}`', '"} \n`', '"} \n'))
            )
            new_sentences = self._extract_new_ja_sentences(current_ja, is_closed=is_ja_closed)
        elif self.is_plain_text_fallback:
            ja_fallback = _fallback_sections(labelled, chinese=False)
            if ja_fallback:
                current_ja = _strip_streaming_bold(ja_fallback[0], is_closed=not ja_fallback[1]).lstrip()
                self.japanese_extracted = current_ja
                new_sentences = self._extract_new_ja_sentences(current_ja, is_closed=False)

        return new_chinese_delta, new_sentences

    def _extract_new_ja_sentences(self, current_ja: str, is_closed: bool) -> list[str]:
        """Splits accumulated Japanese text into sentences and drains newly confirmed ones."""
        is_first = not self.first_sentence_emitted
        all_sentences = split_japanese_sentences(current_ja, is_first_chunk=is_first)
        # If the sentence source is not yet closed, the trailing sentence might still be growing
        if not is_closed and not current_ja.rstrip(" \t\r").endswith("\n"):
            all_sentences = _trim_unclosed_sentence(all_sentences, is_first)
        return self._drain_new_ja_sentences(all_sentences)

    def _drain_new_ja_sentences(self, confirmed_sentences: list[str]) -> list[str]:
        """Drain original sentence spans without joining away newline boundaries.

        Strict splitting can merge the already-emitted first comma chunk back
        into its sentence. Trim that span at the original character cursor,
        keeping every later confirmed sentence as a separate chunk.
        """
        new_sentences = []
        search_from = 0
        for sentence in confirmed_sentences:
            start = self.japanese_extracted.find(sentence, search_from)
            if start < 0:
                raise ValueError("Confirmed Japanese sentence has no source offset")
            end = start + len(sentence)
            search_from = end
            if end <= self.emitted_japanese_len:
                continue
            remainder = self.japanese_extracted[max(start, self.emitted_japanese_len):end].strip()
            if remainder:
                new_sentences.append(remainder)
            self.emitted_japanese_len = end
        if new_sentences:
            self.first_sentence_emitted = True
        return new_sentences

    @staticmethod
    def _parse_json_payload(sanitized: str) -> dict[str, Any] | None:
        """Attempts to parse JSON payload directly or extracts embedded JSON block."""
        try:
            # Fast path: direct JSON parse if buffer is a clean JSON object
            parsed = json.loads(sanitized)
        except json.JSONDecodeError:
            # Only fall back to regex block extraction when direct JSON decoding fails
            parsed = None
            json_match = _RE_JSON_BLOCK.search(sanitized)
            if json_match:
                try:
                    parsed = json.loads(json_match.group(0))
                except json.JSONDecodeError:
                    # Extracted block is also malformed JSON; fall through to buffer regex extraction
                    pass
        if isinstance(parsed, dict) and ("chinese" in parsed or "japanese" in parsed):
            return parsed
        return None

    def _apply_parsed_json_dict(self, parsed: dict[str, Any]) -> None:
        """Applies parsed JSON fields to extracted Chinese, Japanese, and TTS parameters."""
        # "chinese": null must not replace the streamed text with None.
        if isinstance(parsed.get("chinese"), str):
            self.chinese_extracted = parsed["chinese"]
        if isinstance(parsed.get("japanese"), str):
            self.japanese_extracted = parsed["japanese"]
        if "emotion" in parsed:
            norm_e = _normalize_valid_emotion(parsed["emotion"])
            if norm_e:
                self.emotion_extracted = norm_e
        # Parse tts block
        if "tts" in parsed and isinstance(parsed["tts"], dict):
            t_dict = parsed["tts"]
            if "speed" in t_dict or "speed_factor" in t_dict:
                raw_sp = t_dict.get("speed", t_dict.get("speed_factor"))
                self.tts_speed = clamp_dynamic_speed(raw_sp)
                self.tts_params["speed"] = self.tts_speed
            if "temp" in t_dict or "temperature" in t_dict:
                raw_temp = t_dict.get("temp", t_dict.get("temperature"))
                self.tts_temperature = clamp_dynamic_temperature(raw_temp)
                self.tts_params["temperature"] = self.tts_temperature
                self.tts_params["temp"] = self.tts_temperature
            if "emotion" in t_dict:
                norm_te = _normalize_valid_emotion(t_dict["emotion"])
                if norm_te:
                    self.tts_emotion = norm_te
                    self.emotion_extracted = norm_te
                    self.tts_params["emotion"] = norm_te

    def _apply_fallback_buffer_parsing(self, sanitized: str) -> None:
        """Extracts Chinese, Japanese, and TTS parameters using regex and heuristics on unclosed buffer."""
        ch_match = _RE_CHINESE_FIELD.search(sanitized)
        if ch_match:
            self.chinese_extracted = self._unescape_json_string(ch_match.group(1))
        ja_match = _RE_JAPANESE_FIELD.search(sanitized)
        if ja_match:
            self.japanese_extracted = self._unescape_json_string(ja_match.group(1))
        self._parse_dynamic_tts_block(sanitized)

        # Fallback for structured text without valid JSON
        if not ch_match and not ja_match:
            labelled = _normalize_fallback_labels(sanitized)
            ch_fallback = _fallback_sections(labelled, chinese=True)
            ja_fallback = _fallback_sections(labelled, chinese=False)
            if ch_fallback:
                self.chinese_extracted = ch_fallback[0].strip()
            if ja_fallback:
                self.japanese_extracted = ja_fallback[0].strip()
                emotion_label = _RE_EMOTION_LABEL_LINE.search(labelled)
                if emotion_label and not self.emotion_extracted:
                    label_emo = _normalize_valid_emotion(emotion_label.group(1).strip(" \t*。."))
                    if label_emo:
                        self._set_lead_emotion(label_emo)
            if not self.chinese_extracted or self._unlabeled_text_mode:
                # Streaming plain text stops at a brace or an open 【; the reply is the whole buffer,
                # up to a 日文： label that follows the unlabeled Chinese.
                if ja_fallback and not ch_fallback:
                    self.chinese_extracted = _before_japanese_label(labelled).strip() or self.japanese_extracted
                elif ja_fallback:
                    self.chinese_extracted = self.japanese_extracted
                else:
                    self.chinese_extracted = sanitized

        if self.chinese_extracted and "【" in self.chinese_extracted and "】" in self.chinese_extracted:
            brackets = list(_RE_BRACKETED_JAPANESE.finditer(self.chinese_extracted))
            if brackets:
                ja_bracket = None
                for m in brackets:
                    if _is_bracketed_japanese_line(m.group(1)):
                        if ja_bracket is None:
                            ja_bracket = m
                    elif not self.emotion_extracted:
                        lead_emo, _ = extract_bracketed_emotion(m.group(0))
                        if lead_emo:
                            self._set_lead_emotion(lead_emo)
                if ja_bracket and (not self.japanese_extracted or self.japanese_extracted == self.chinese_extracted):
                    self.japanese_extracted = ja_bracket.group(1).strip()
                self.chinese_extracted = _RE_BRACKETED_JAPANESE_STRIP.sub('', self.chinese_extracted).strip()

        # A plain-text reply often marks words in bold; the dialogue box shows the stars as written.
        # Strip before mirroring into japanese_extracted so zh == ja suppresses the duplicate subtitle line.
        self.chinese_extracted = _RE_BOLD_SPAN.sub(r"\1", self.chinese_extracted)
        if not self.japanese_extracted:
            self.japanese_extracted = self.chinese_extracted
            self.japanese_from_chinese = True
        elif (not ch_match and not ja_match) or self.emitted_japanese_len == 0:
            self.japanese_extracted = _RE_BOLD_SPAN.sub(r"\1", self.japanese_extracted)

    def voice_text_lang(self, sentence: str) -> str | None:
        """The engine language for a sentence that is not Japanese, else None for the voice's own."""
        if has_kana(clean_japanese_parentheses(sentence)):
            return None
        # A japanese field the model filled with Chinese (你, 吗) is read as Chinese too.
        if (
            self.japanese_from_chinese
            or is_chinese_voice_text(sentence)
            or is_chinese_voice_text(self.japanese_extracted)
        ):
            return "zh"
        return None

    def _extract_trailing_bracketed_emotion(self) -> None:
        """Extracts and strips bracketed emotion from extracted Chinese or Japanese text if emotion is unset."""
        if self.emotion_extracted:
            return
        lead_emo = None
        if self.chinese_extracted:
            lead_emo, cl_ch = extract_bracketed_emotion(self.chinese_extracted)
            if lead_emo and cl_ch:
                self.chinese_extracted = cl_ch
                if self.japanese_from_chinese:
                    self.japanese_extracted = cl_ch
        if not lead_emo and self.japanese_extracted:
            lead_emo, cl_ja = extract_bracketed_emotion(self.japanese_extracted)
            if lead_emo and cl_ja:
                self.japanese_extracted = cl_ja
        if lead_emo:
            self._set_lead_emotion(lead_emo)

    def finalize(self) -> tuple[str, str, list[str]]:
        """
        Flushes parser buffer at end of stream.
        Returns:
            (full_chinese, full_japanese, remaining_unemitted_sentences)
        """
        self.is_thinking = False
        effective_buffer, is_inside_think = _strip_and_check_think_buffer(self.buffer, is_final=True)
        if self._scanner_deferred or self._needs_effective_replay:
            self._scanner_deferred = False
            self._needs_effective_replay = False
            self.line_scanner._reset_state()
            self.line_scanner.feed(effective_buffer)

        scanned = self.line_scanner.finish()
        if scanned.format == "lines":
            from galgame2voice.services.chat_pipelines.line_scanner import aggregate

            self.lines_truncated = scanned.truncated
            self.chinese_extracted, self.japanese_extracted = aggregate(scanned.lines)
            if scanned.tts is not None:
                self._apply_parsed_json_dict({"tts": scanned.tts})
            elif not self.emotion_extracted:
                for line in scanned.lines:
                    if line.emotion:
                        self.emotion_extracted = line.emotion
                        break
            self.emotion_extracted = self.get_emotion()
            return self.chinese_extracted, self.japanese_extracted, []
        if is_inside_think or scanned.truncated:
            self.lines_truncated = True

        sanitized = self.clean_markdown_delimiters(effective_buffer).strip()

        if not sanitized:
            self.chinese_extracted = ""
            self.japanese_extracted = ""
            return "", "", []

        parsed = self._parse_json_payload(sanitized)
        if parsed is not None:
            self._apply_parsed_json_dict(parsed)
        else:
            self._apply_fallback_buffer_parsing(sanitized)

        self._extract_trailing_bracketed_emotion()
        self.emotion_extracted = classify_emotion(self.chinese_extracted, self.japanese_extracted, self.emotion_extracted)

        remaining_sentences: list[str] = []
        if self.japanese_extracted:
            # Re-split the full accumulated Japanese text with the same
            # is_first_chunk parameter as feed_chunk, then drain everything
            # beyond the monotone emitted-sentence cursor so feed_chunk and
            # finalize stay aligned (no duplicated or skipped sentences).
            remaining_sentences = self._extract_new_ja_sentences(self.japanese_extracted, is_closed=True)
            if parsed is None:
                self.japanese_extracted = _RE_BOLD_SPAN.sub(r"\1", self.japanese_extracted)

        from galgame2voice.services.chat_pipelines.line_scanner import show_asterisk_actions

        self.chinese_extracted = show_asterisk_actions(self.chinese_extracted)
        self.japanese_extracted = show_asterisk_actions(self.japanese_extracted)
        return self.chinese_extracted, self.japanese_extracted, remaining_sentences

    def normalized_lines(self, *, with_audio: bool = False, start_index: int = 0) -> list[dict[str, Any]]:
        """Snapshot validated lines with server indexes and per-line emotion fallback."""
        result = []
        for index in range(start_index, len(self.line_scanner.lines)):
            line = self.line_scanner.lines[index]
            emotion = line.emotion or detect_emotion_cue(line.zh, line.ja) or self.tts_emotion or "gentle"
            record = {
                "index": index, "zh": line.zh, "ja": line.ja,
                "emotion": emotion, "act": dict(line.act),
            }
            if with_audio:
                record["audio"] = {"status": "skipped", "chunks": []}
            result.append(record)
        return result
