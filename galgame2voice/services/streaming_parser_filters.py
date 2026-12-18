"""
Think-block stripping, head classification, and markdown/fallback sanitization helpers.

Single-direction dependency: ``streaming_parser_text.py`` imports from this module;
this module never imports ``streaming_parser`` or ``streaming_parser_text``.
"""

import re
from typing import Any

from galgame2voice.services.emotion_classifier import EMOTION_NAME_MAP
from galgame2voice.utils.japanese_phonetics import STAGE_CUE_EXACT_SET

# Every 中文：/日文： label of a plain reply, in either order and as often as the model repeats them.
_RE_FALLBACK_LABEL = re.compile(r'(中文|Chinese|日文|日语|日本語|日本语|Japanese)[:：]\s*', flags=re.IGNORECASE)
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
# **你好呀** in a plain-text reply; a lone * (2*3=6) stays.
_RE_BOLD_SPAN = re.compile(r"\*\*([^*\n]+?)\*\*")

_RE_MD_CODE_BLOCK = re.compile(r'```(?:json)?\s*', flags=re.IGNORECASE)
_RE_MD_LEADING_BACKTICK = re.compile(r'^`\s*', flags=re.MULTILINE)
_RE_INCOMPLETE_UNICODE = re.compile(r'(?<!\\)(?:\\\\)*(\\u[0-9a-fA-F]{0,3})$')
_RE_TRAILING_BACKSLASHES = re.compile(r'\\+$')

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
