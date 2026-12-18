"""Pure heuristic regex fact-extraction helpers for MemoryService."""

from __future__ import annotations

import re
from typing import Any, Callable

from galgame2voice.services.memory_layers import (
    EMOTIONAL_CAUSE_REGEX,
    EMOTIONAL_MIND_REGEX,
    EMOTIONAL_WHAT_MAKES_REGEX,
    SHARED_EVENT_REGEX,
    clean_emotional_value,
    clean_shared_event_value,
)
from galgame2voice.services.memory_fact_filters import (
    _ALLERGY_HEDGES,
    _ALLERGY_MODIFIER,
    _ANCHOR_CATEGORIES as _ANCHOR_CATEGORIES,
    _DISLIKE_TRIGGER,
    _FACT_CHARS,
    _FACT_END,
    _LIKE_TRIGGER,
    _LOVE_TO_VERBS as _LOVE_TO_VERBS,
    _NICKNAME_ENDINGS,
    _PAST_TIME_BEFORE_WO,
    _PREFERENCE_ABOUT_THE_CHARACTER,
    _PROMISE_KEPT_TRIGGERS,
    _RECALL_WINDOW as _RECALL_WINDOW,
    _RE_CLAUSE_BREAK,
    _RE_IF_BEFORE_WO,
    _RE_TRAILING_NICKNAME_ENDINGS,
    _STAGE_GUIDANCE_TIERS as _STAGE_GUIDANCE_TIERS,
    _WHAT_I_MEAN_IS,
    _is_emoji_decoration as _is_emoji_decoration,
    _is_plausible_nickname,
    _preference_value,
    _promise_value,
    _strip_edge_quotes as _strip_edge_quotes,
    _strip_fact_decoration,
    _trailing_ba_is_the_word as _trailing_ba_is_the_word,
)

_RE_CONTROL_AND_BIDI = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")
_RE_DELIMITERS_TAGS = re.compile(r"[\r\n\t\[\]【】`'\"<>{}]")
_RE_WHITESPACE_COLLAPSE = re.compile(r"\s+")
_RE_KEY_SUFFIX_CHARS = re.compile(r"[^\w\u4e00-\u9fff]")
_RE_KEY_PREFIX = re.compile(
    r"^(?:dislike_|like_|promise_|shared_event_|event_|emotional_|emotion_|relationship_|relation_)"
)


EXTRACTION_PATTERNS: list[dict[str, Any]] = [
    # 1. Nickname / Name
    {
        "category": "nickname",
        "key": "player_name",
        "regex": re.compile(r'(?:我叫(?:做|作)?|你可以叫我|我的?名字(?:是|叫(?:做|作)?)|叫我)\s*(' + _FACT_CHARS + r'+?)' + _NICKNAME_ENDINGS + _FACT_END, re.IGNORECASE),
        "confidence": 1.0,
    },
    # 2. Preferences (Likes)
    {
        "category": "preference",
        "key_prefix": "like_",
        "regex": re.compile(_LIKE_TRIGGER + _WHAT_I_MEAN_IS + r'\s*(' + _FACT_CHARS + r'+)', re.IGNORECASE),
        "confidence": 0.95,
    },
    # 3. Dislikes / Taboos
    {
        "category": "taboo",
        "key_prefix": "dislike_",
        "regex": re.compile(_DISLIKE_TRIGGER + _WHAT_I_MEAN_IS + r'\s*(' + _FACT_CHARS + r'+)', re.IGNORECASE),
        "confidence": 0.95,
    },
    # 3b. Allergies: 我对猫毛过敏 / 我对花粉有点过敏. Stored with the dislikes, which the
    # prompt already labels 忌口.
    {
        "category": "taboo",
        "key_prefix": "dislike_",
        "regex": re.compile(
            r'我对\s*([^\s,，。！!？?~～〜…对不没；;：:]+?)'
            + _ALLERGY_MODIFIER
            + r'{0,2}过敏(?![^\s,，。！!？?~～〜…；;：:]*吗)'
        ),
        "confidence": 0.95,
    },
    # 4. Promises / Appointments
    {
        "category": "promise",
        "key_prefix": "promise_",
        # 我们约定好了周末去看海 / 我们约定了下周去游乐园: the promise follows 好了 or 了.
        # 这周末一起去看电影: when and with whom are part of the promise, so they stay in it.
        # 我们约好了明天见面 / 说好了明天一起去看海 promise the same way. 说好 needs 了,
        # so 你说好不好 asks instead. 答应我，明天早点睡: the promise may follow a comma.
        # 下次一起去看电影吧 / 周末一起打游戏 plan together like 以后一起.
        "regex": re.compile(r'(?:我们约定(?:好了?|了|过)?|我们约好了?|我们说好了|(?<![^\s,，。！!？?~～…、；;：:])说好了|答应我[，,]?|(?=' + _PROMISE_KEPT_TRIGGERS + r'))\s*(' + _FACT_CHARS + r'+)', re.IGNORECASE),
        "confidence": 0.9,
    },
    # 5. Identity / Occupation
    {
        "category": "identity",
        "key": "occupation",
        # 我是一名/一个/一位/个/名 学生. The word ends the statement: 我是医生的女儿, 我是学生会主席
        # and 我是老师吗 say no occupation. 我现在是 / 我也是 / 我还是 / 我只是个 / 我是个普通的
        # say it too; 我以前是老师 and 我不是学生 do not. Any mark but a question mark may follow,
        # so 我是学生～, 我是学生… and 我是学生😊 are kept like 我是学生。
        "regex": re.compile(r'(?:我(?:现在|目前|已经|也|还|只|就)?是(?:一名|一个|一位|个|名)?(?:普通的)?)\s*((?:高|初)[一二三](?:学生|生)?|大[一二三四](?:学生|新生)?|程序员|学生|老师|医生|工程师|店员|同班同学|店长|前辈|后辈|作家|画师|设计师|社畜|大学生|高三生|高中生|初中生|中学生|小学生|研究生|留学生|上班族|公务员|护士|律师|厨师|警察|会计|主播|演员|歌手|编辑|记者|翻译|自由职业者|自由职业|打工人)(?=[了啦哦喔噢呀啊呢嘛哈哟呗诶欸耶哇咯]*(?:[^\w?？]|$))', re.IGNORECASE),
        "confidence": 1.0,
    },
    # 6. Shared Events (共同经历: explicit shared past experiences with the character)
    {
        "category": "shared_event",
        "key_prefix": "event_",
        "regex": SHARED_EVENT_REGEX,
        "confidence": 0.85,
    },
    # 7. Emotional Memories (情绪记忆: concrete triggers/events making the character or player feel strongly)
    {
        "category": "emotional",
        "key_prefix": "emotional_",
        "regex": EMOTIONAL_CAUSE_REGEX,
        "emotional_style": "cause",
        "confidence": 0.85,
    },
    {
        "category": "emotional",
        "key_prefix": "emotional_",
        "regex": EMOTIONAL_WHAT_MAKES_REGEX,
        "emotional_style": "what_makes",
        "confidence": 0.85,
    },
    {
        "category": "emotional",
        "key_prefix": "emotional_",
        "regex": EMOTIONAL_MIND_REGEX,
        "emotional_style": "mind",
        "confidence": 0.85,
    },
]


def sanitize_fact_value(val: str, max_len: int = 50) -> str | None:
    """
    Defensively cleans and validates extracted memory fact values.
    Strips control characters, bidi overrides, newlines, tabs, structural delimiters, quotes.
    Enforces length limits.
    """
    if not val or not isinstance(val, str):
        return None

    # 1. Strip control characters and bidirectional overrides (Trojan Source protection)
    cleaned = _RE_CONTROL_AND_BIDI.sub("", val)

    # 2. Strip structural prompt delimiters, tags, braces, and quotes
    cleaned = _RE_DELIMITERS_TAGS.sub(" ", cleaned)

    # 3. Collapse multiple whitespace characters into single space
    cleaned = _RE_WHITESPACE_COLLAPSE.sub(" ", cleaned).strip()

    if not cleaned:
        return None

    # 4. Length clamping
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].strip()

    return cleaned if cleaned else None


def fact_from_match(pat: dict[str, Any], text: str, match: re.Match, *, sanitize_fn: Callable[[str, int], str | None] = sanitize_fact_value) -> dict[str, Any] | None:
    """Builds one sanitized fact from a pattern match, or None when the match is unusable."""
    raw_val = match.group(1).strip()
    if not raw_val:
        return None
    if pat["category"] not in ("promise", "shared_event"):
        clause_before = _RE_CLAUSE_BREAK.split(text[:match.start()])[-1]
        if clause_before.endswith(_PAST_TIME_BEFORE_WO) or _RE_IF_BEFORE_WO.search(clause_before):
            return None

    max_len = 20 if pat["category"] in ("nickname", "identity") else 50
    sanitized_val = sanitize_fn(raw_val, max_len=max_len)
    if not sanitized_val:
        return None
    if pat["category"] in ("preference", "taboo"):
        trigger = text[match.start():match.start(1)]
        if trigger.startswith("我对") and any(word in sanitized_val for word in _ALLERGY_HEDGES):
            return None
        sanitized_val = _preference_value(sanitized_val, closes_with_de=("挺" in trigger or "蛮" in trigger))
        # 我喜欢上你了 / 我讨厌死你了 is said to the character, often as teasing. Affection
        # tracks it; saved as a dislike it would read as the player hating them for good.
        if not sanitized_val or sanitized_val in _PREFERENCE_ABOUT_THE_CHARACTER:
            return None
    elif pat["category"] == "promise":
        sanitized_val = _strip_fact_decoration(sanitized_val)
        if not sanitized_val:
            return None
        sanitized_val = _promise_value(text, match, sanitized_val)
        if not sanitized_val:
            return None
        sanitized_val = _strip_fact_decoration(sanitized_val)
        if not sanitized_val:
            return None
    elif pat["category"] == "shared_event":
        sanitized_val = _strip_fact_decoration(sanitized_val)
        if not sanitized_val:
            return None
        sanitized_val = clean_shared_event_value(text, match, sanitized_val)
        if not sanitized_val:
            return None
        sanitized_val = _strip_fact_decoration(sanitized_val)
        if not sanitized_val:
            return None
    elif pat["category"] == "emotional":
        sanitized_val = _strip_fact_decoration(sanitized_val)
        if not sanitized_val:
            return None
        sanitized_val = clean_emotional_value(
            text, match, sanitized_val, style=str(pat.get("emotional_style", "cause"))
        )
        if not sanitized_val:
            return None
        sanitized_val = _strip_fact_decoration(sanitized_val)
        if not sanitized_val:
            return None
    else:
        sanitized_val = _strip_fact_decoration(sanitized_val)
        if not sanitized_val:
            return None
    if pat["category"] == "nickname":
        if not _is_plausible_nickname(text, match, sanitized_val):
            return None
        trimmed = _RE_TRAILING_NICKNAME_ENDINGS.sub("", sanitized_val)
        if trimmed != sanitized_val:
            if not trimmed:
                return None
            sanitized_val = _strip_fact_decoration(trimmed)
            if not sanitized_val or not _is_plausible_nickname(text, match, sanitized_val):
                return None

    if "key" in pat:
        key = pat["key"]
    else:
        # Word characters only, not clipped at 10. A fact of at most 10 of them
        # keeps the old key, so a row already stored under it still replaces.
        # A longer fact keeps the rest, so it no longer overwrites a different one.
        sanitized_key_suffix = _RE_KEY_SUFFIX_CHARS.sub("", sanitized_val)
        if pat["category"] in ("preference", "taboo") and sanitized_key_suffix in _PREFERENCE_ABOUT_THE_CHARACTER:
            return None
        if not sanitized_key_suffix:
            sanitized_key_suffix = "item"
        key = f"{pat.get('key_prefix', 'fact_')}{sanitized_key_suffix}"

    return {
        "category": pat["category"],
        "fact_key": key,
        "fact_value": sanitized_val,
        "confidence": pat["confidence"],
    }

