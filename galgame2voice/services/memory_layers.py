"""Layered Long-Term Memory taxonomy and extraction helpers (DB v7 compatible).

Maps both legacy DB memory categories (`nickname`, `identity`, `preference`,
`taboo`, `dislike`, `fact`, `promise`, `event`) and new layered categories
(`relationship`, `shared_event`, `emotional`) into 5 explicit semantic layers:
- `profile`      (玩家档案)
- `relationship` (角色关系)
- `shared_event` (共同经历)
- `promise`      (未完成约定)
- `emotional`    (情绪记忆)
"""

from __future__ import annotations

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class MemoryLayerSpec:
    """Descriptor for one canonical long-term memory layer."""

    id: str
    label: str
    description: str
    prompt_order: int


MEMORY_LAYERS: dict[str, MemoryLayerSpec] = {
    "profile": MemoryLayerSpec(
        id="profile",
        label="玩家档案",
        description="玩家的称呼、身份、喜好与忌口等基础事实",
        prompt_order=1,
    ),
    "relationship": MemoryLayerSpec(
        id="relationship",
        label="角色关系",
        description="玩家与角色之间的称谓、定位与羁绊信息",
        prompt_order=2,
    ),
    "shared_event": MemoryLayerSpec(
        id="shared_event",
        label="共同经历",
        description="玩家与角色一起经历过或去过的事情",
        prompt_order=3,
    ),
    "promise": MemoryLayerSpec(
        id="promise",
        label="未完成约定",
        description="双方许下的约定与待履行的计划",
        prompt_order=4,
    ),
    "emotional": MemoryLayerSpec(
        id="emotional",
        label="情绪记忆",
        description="让角色或玩家开心、感动、介意或难过的事情",
        prompt_order=5,
    ),
}

MEMORY_LAYER_ORDER: tuple[str, ...] = tuple(
    spec.id for spec in sorted(MEMORY_LAYERS.values(), key=lambda s: s.prompt_order)
)

_CATEGORY_TO_LAYER: dict[str, str] = {
    # Layer 1: profile (玩家档案)
    "profile": "profile",
    "nickname": "profile",
    "identity": "profile",
    "preference": "profile",
    "taboo": "profile",
    "dislike": "profile",
    "fact": "profile",
    # Layer 2: relationship (角色关系)
    "relationship": "relationship",
    "relation": "relationship",
    "bond": "relationship",
    "role": "relationship",
    "milestone": "relationship",
    # Layer 3: shared_event (共同经历)
    "shared_event": "shared_event",
    "event": "shared_event",
    "experience": "shared_event",
    "memory_event": "shared_event",
    # Layer 4: promise (未完成约定)
    "promise": "promise",
    "appointment": "promise",
    "plan": "promise",
    "todo": "promise",
    # Layer 5: emotional (情绪记忆)
    "emotional": "emotional",
    "emotion": "emotional",
    "feeling": "emotional",
    "mood": "emotional",
    "trigger": "emotional",
}

_KEY_PREFIX_TO_LAYER: tuple[tuple[str, str], ...] = (
    ("promise_", "promise"),
    ("shared_event_", "shared_event"),
    ("event_", "shared_event"),
    ("emotional_", "emotional"),
    ("emotion_", "emotional"),
    ("feeling_", "emotional"),
    ("relationship_", "relationship"),
    ("relation_", "relationship"),
    ("bond_", "relationship"),
)


def classify_memory_layer(category: str | None, fact_key: str | None = None) -> str:
    """Maps a legacy or layered memory category/fact_key to one of the 5 canonical MEMORY_LAYERS."""
    cat = (category or "").strip().lower()
    if cat in _CATEGORY_TO_LAYER:
        return _CATEGORY_TO_LAYER[cat]

    key = (fact_key or "").strip().lower()
    for prefix, layer in _KEY_PREFIX_TO_LAYER:
        if key.startswith(prefix):
            return layer

    return "profile"


# ==================== Shared Event & Emotional Extraction ====================

_CLAUSE_STOPS = r"\s,，。！!？?~～〜…；;：:、♪♡♥☆★（("
_CLAUSE_BREAK_RE = re.compile(r"[\s,，。！!？?~～…、；;：:]")
_TRAILING_PARTICLES = "了啊呀哦呢嘛啦喔噢哈哟呗吧"
_QUESTION_WORDS = (
    "什么", "啥", "哪个", "哪些", "哪里", "哪儿", "谁", "怎么", "为什么", "几",
    "是不是", "会不会", "有没有", "能不能", "可不可以", "好不好", "要不要",
)
_CONDITIONAL_RE = re.compile(r"(?:如果|假如|假设|假使|假若|倘若|如若|若是|(?<![主只需重])要是|万一)")
_NEGATION_BEFORE_EVENT_RE = re.compile(
    r"(?:从来没|从没|还没|没能|未能|不能|无法|没法|没机会|没有机会|来不及|没有|没|未|不曾|从未|别|不要|不)$"
)
_NEGATION_BEFORE_EMOTION_RE = re.compile(
    r"(?:不会|并不会|并不|不想|不要|不能|不可|没|没有|从未|从没|(?<![特离告分区差个类])别|才不|不"
    r"|(?:好想|想要|想|希望|盼望|期待|打算|准备|试图|尽量|努力)(?:能|能够|可以|会|要)?)$"
)
_APOLOGY_OR_UNINTENDED_RE = re.compile(
    r"(?:抱歉|对不起|不好意思|不是故意|不是有意|并非故意|并非有意|无意|不是想|并不是想)$"
)

_POINTING_ONLY = frozenset({
    "这", "那", "这样", "那样", "这个", "那个", "这些", "那些", "这种", "那种",
    "这样子", "那样子", "这里", "那里", "这儿", "那儿", "我", "你", "您", "他", "她", "它",
    "自己", "大家", "别人", "一切", "这一切", "这些东西", "那些东西",
})
# Sentence-initial discourse particles that can be safely trimmed before an emotional cause
# (never temporal nouns like 今天/昨天/刚才 which often modify a following noun phrase with 的).
_STRIPPABLE_LEADINS: tuple[str, ...] = tuple(
    sorted(
        ("其实", "但是", "不过", "而且", "然后", "所以", "因为", "原来", "确实", "真的", "只是", "本来", "反正", "话说"),
        key=len,
        reverse=True,
    )
)
_DISCOURSE_FILLERS = frozenset({
    *_STRIPPABLE_LEADINS,
    "今天", "昨天", "前天", "现在", "刚才", "一直", "总是", "经常", "有时候",
    "有时", "好像", "似乎", "应该", "可能", "也许", "或许", "已经", "还是",
})

_SHARED_EVENT_PAST_VERBS = (
    "去过", "去了", "吃过", "吃了", "看过", "看了", "玩过", "玩了", "逛过", "逛了",
    "听过", "听了", "做过", "做了", "喝过", "喝了", "聊过", "聊了", "走过", "走了",
    "买过", "买了", "度过", "经历过", "散过步", "淋过雨",
)
_BARE_PAST_VERBS = frozenset(v for v in _SHARED_EVENT_PAST_VERBS if v not in ("散过步", "淋过雨"))
_SHARED_EVENT_VERBS_PATTERN = "|".join(_SHARED_EVENT_PAST_VERBS)

SHARED_EVENT_REGEX = re.compile(
    r"(?:(?:我们(?:上次|之前|以前|昨天|前天|那天|今天|上个?周末|上周|去年|前几天|曾经|刚才|刚|刚刚)?)"
    r"|(?:我)?(?:和你|跟你|陪你|与你))"
    r"\s*(一起(?!床)\s*(?:" + _SHARED_EVENT_VERBS_PATTERN + r")[^" + _CLAUSE_STOPS + r"]*)",
    re.IGNORECASE,
)

_EMOTION_STATES = (
    r"开心|高兴|感动|难过|伤心|生气|介意|委屈|不开心|失落|安心|温暖|害羞|紧张|难受"
)
_EMOTION_DEGREE = r"(?:最|很|特别|非常|超|超级|好|挺|蛮|有点|有一点|有些|真|十分|格外)"
_EMOTION_CAUSE_BRIDGE_RE = re.compile(
    r"^(.*?)(?:会|总是|总)?(?:让|令|使|惹)(?:你|我)"
    + _EMOTION_DEGREE + r"?(?:" + _EMOTION_STATES + r")$"
)

EMOTIONAL_CAUSE_REGEX = re.compile(
    r"([^" + _CLAUSE_STOPS + r"]{2,30}?(?:会|总是|总)?(?:让|令|使|惹)(?:你|我)"
    + _EMOTION_DEGREE + r"?(?:" + _EMOTION_STATES + r"))(?!的是)",
    re.IGNORECASE,
)

EMOTIONAL_WHAT_MAKES_REGEX = re.compile(
    r"((?:让|令|使)(?:你|我)"
    + _EMOTION_DEGREE + r"?(?:" + _EMOTION_STATES + r")的是\s*[^" + _CLAUSE_STOPS + r"]+)",
    re.IGNORECASE,
)

EMOTIONAL_MIND_REGEX = re.compile(
    r"((?:你|我)" + _EMOTION_DEGREE + r"(?:介意|在意)(?:的是)?\s*[^" + _CLAUSE_STOPS + r"]+)",
    re.IGNORECASE,
)


def _is_question_tail(text: str, match: re.Match[str], value: str) -> bool:
    if text[match.end():].lstrip("~～…. ").startswith(("?", "？")):
        return True
    if value.endswith(("吗", "么")):
        return True
    return any(word in value for word in _QUESTION_WORDS)


def clean_shared_event_value(text: str, match: re.Match[str], value: str) -> str | None:
    """Validates and normalizes a matched shared past experience with the character."""
    if not value or _is_question_tail(text, match, value):
        return None
    clause_before = _CLAUSE_BREAK_RE.split(text[:match.start()])[-1]
    if _CONDITIONAL_RE.search(clause_before) or _NEGATION_BEFORE_EVENT_RE.search(clause_before):
        return None

    cleaned = value.rstrip("～…. ").rstrip("啊呀哦呢嘛啦喔噢哈哟呗吧")
    if not cleaned.startswith("一起"):
        return None
    rest = cleaned[2:].strip()
    if not rest:
        return None

    # Reject bare verb with no concrete object (e.g. "一起去了" / "一起吃过") except self-contained events.
    if rest in _BARE_PAST_VERBS:
        return None
    for verb in _BARE_PAST_VERBS:
        if rest.startswith(verb):
            obj = rest[len(verb):].strip().rstrip(_TRAILING_PARTICLES)
            if not obj or obj in _POINTING_ONLY:
                return None
            break

    return cleaned


def clean_emotional_value(text: str, match: re.Match[str], value: str, *, style: str) -> str | None:
    """Validates and normalizes a matched emotional memory statement."""
    if not value or _is_question_tail(text, match, value):
        return None
    clause_before = _CLAUSE_BREAK_RE.split(text[:match.start()])[-1]
    if _CONDITIONAL_RE.search(clause_before):
        return None

    cleaned = value.rstrip("～…. ").rstrip("啊呀哦呢嘛啦喔噢哈哟呗吧")
    if not cleaned or _CONDITIONAL_RE.search(cleaned):
        return None

    if style == "cause":
        # Strip leading discourse lead-in like "其实" so "其实提到离别会让你难过" -> "提到离别会让你难过",
        # never stripping when the remainder begins with "的" (preserving noun phrases like "今天的事").
        for filler in _STRIPPABLE_LEADINS:
            if cleaned.startswith(filler) and len(cleaned) > len(filler) + 4:
                remainder = cleaned[len(filler):].strip()
                if remainder and not remainder.startswith("的"):
                    cleaned = remainder
                break
        bridge = _EMOTION_CAUSE_BRIDGE_RE.match(cleaned)
        if not bridge:
            return None
        subject = bridge.group(1).strip()
        if (
            len(subject) < 2
            or subject in _POINTING_ONLY
            or subject in _DISCOURSE_FILLERS
            or _NEGATION_BEFORE_EMOTION_RE.search(subject)
            or _APOLOGY_OR_UNINTENDED_RE.search(subject)
        ):
            return None
        return cleaned

    if style == "what_makes":
        if _NEGATION_BEFORE_EMOTION_RE.search(clause_before):
            return None
        parts = cleaned.split("的是", 1)
        if len(parts) != 2:
            return None
        detail = parts[1].strip().rstrip(_TRAILING_PARTICLES)
        if len(detail) < 2 or detail in _POINTING_ONLY:
            return None
        return cleaned

    if style == "mind":
        if _NEGATION_BEFORE_EMOTION_RE.search(clause_before):
            return None
        tail = re.sub(r"^(?:你|我)" + _EMOTION_DEGREE + r"(?:介意|在意)", "", cleaned).strip()
        if tail.startswith("的是"):
            tail = tail[2:].strip()
        elif tail.startswith("的"):
            return None
        tail_bare = tail.rstrip(_TRAILING_PARTICLES)
        if len(tail_bare) < 2 or tail_bare in _POINTING_ONLY:
            return None
        return cleaned

    return None


__all__ = [
    "EMOTIONAL_CAUSE_REGEX",
    "EMOTIONAL_MIND_REGEX",
    "EMOTIONAL_WHAT_MAKES_REGEX",
    "MEMORY_LAYERS",
    "MEMORY_LAYER_ORDER",
    "SHARED_EVENT_REGEX",
    "MemoryLayerSpec",
    "classify_memory_layer",
    "clean_emotional_value",
    "clean_shared_event_value",
]
