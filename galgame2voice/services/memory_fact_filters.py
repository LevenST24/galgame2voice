"""Fact-value decoration and filtering helpers for MemoryService."""

from __future__ import annotations

import re
import unicodedata

_RE_CLAUSE_BREAK = re.compile(r"[\s,，。！!？?~～…、；;：:]")
_FACT_STOPS = r"\s,，。！!？?~～〜…；、♪♡♥☆★（("
_FACT_CHARS = r"[^" + _FACT_STOPS + r"]"
_FACT_END = r"(?:\.{2,}|\.*(?:[" + _FACT_STOPS + r"]|$))"
# 我喜欢「孤独摇滚」 / 我叫小明」: outer or unmatched quote marks around a fact are not part of it,
# while paired quotes inside a fact (我喜欢看「孤独摇滚」) stay balanced.
_QUOTE_PAIRS: tuple[tuple[str, str], ...] = (("「", "」"), ("『", "』"))
_OPEN_QUOTES = {open_q: close_q for open_q, close_q in _QUOTE_PAIRS}
_CLOSE_QUOTES = {close_q: open_q for open_q, close_q in _QUOTE_PAIRS}
_EMOJI_CATEGORIES = ("So", "Sk", "Cf")
_VARIATION_SELECTORS = ("\ufe0e", "\ufe0f")


def _is_emoji_decoration(ch: str) -> bool:
    return unicodedata.category(ch) in _EMOJI_CATEGORIES or ch in _VARIATION_SELECTORS


def _strip_edge_quotes(value: str) -> str:
    """Strips matched outer quote pairs and unmatched quotes at the ends, keeping paired inner quotes."""
    value = value.strip()
    while value:
        first, last = value[0], value[-1]
        if first in _CLOSE_QUOTES:
            value = value[1:].strip()
            continue
        if last in _OPEN_QUOTES:
            value = value[:-1].strip()
            continue
        if first in _OPEN_QUOTES:
            close_q = _OPEN_QUOTES[first]
            depth = 0
            match_idx = -1
            for i, ch in enumerate(value):
                if ch == first:
                    depth += 1
                elif ch == close_q:
                    depth -= 1
                    if depth == 0:
                        match_idx = i
                        break
            if match_idx == len(value) - 1:
                value = value[1:-1].strip()
                continue
            if match_idx == -1:
                value = value[1:].strip()
                continue
        if last in _CLOSE_QUOTES:
            open_q = _CLOSE_QUOTES[last]
            depth = 0
            match_idx = -1
            for i in range(len(value) - 1, -1, -1):
                if value[i] == last:
                    depth += 1
                elif value[i] == open_q:
                    depth -= 1
                    if depth == 0:
                        match_idx = i
                        break
            if match_idx == -1:
                value = value[:-1].strip()
                continue
        break
    return value


def _strip_fact_decoration(
    value: str,
    *,
    strip_leading: bool = True,
    keep_emoji_only: bool = False,
) -> str:
    """Drops outer/stray quote marks and emoji around a fact: 我叫小明😊 is 小明."""
    fallback = _strip_edge_quotes(value)
    bare = fallback
    while bare:
        prev = bare
        bare = _strip_edge_quotes(bare)
        while bare and _is_emoji_decoration(bare[-1]):
            bare = bare[:-1]
        if strip_leading:
            while bare and _is_emoji_decoration(bare[0]):
                bare = bare[1:]
        bare = bare.strip()
        if bare == prev:
            break
    return bare or (fallback if keep_emoji_only else "")

# "我叫" and "叫我" also start everyday phrases (我叫了个外卖, 我叫你别闹, 别叫我笨蛋,
# 明天叫我起床). A negation or question just before the trigger, or a capture that opens
# with a particle, pronoun or verb, is not a name.
_NICKNAME_NEGATIONS = ("别", "不", "没", "谁", "什么", "啥", "干嘛", "怎么")
_NICKNAME_NON_NAME_STARTS = (
    "了", "过", "着", "我", "你", "您", "他", "她", "它", "们", "大家", "的", "得", "是", "不", "没", "一声", "一下",
    "起", "去", "来", "回", "吃", "喝", "做", "干", "帮", "给", "买", "拿", "看", "听", "睡",
    "什么", "啥", "谁", "怎么",
    # 你叫我出来就行. Whole words, so 我叫上官 still starts with 上 and is kept.
    "出来", "出去", "进来", "进去", "上来", "上去", "下来", "下去", "上楼", "下楼",
    # 我叫醒你了, 我叫个车, 我的名字叫错了, 叫我早点睡, 叫我明天去学校. Time words are whole words, so
    # 早苗 and 明日香 are still names.
    "醒", "错", "个", "早点", "晚点", "早上", "晚上", "中午", "下午", "今天", "明天", "后天",
    "待会", "等会", "一会",
    # 你叫我有事吗: asks why the player was called. Whole words, so 有希 is still a name.
    "有事", "有什么",
    # 叫我名字就好 / 叫我小名可以吗 / 我叫外卖去了: how to address the player, or things one calls for.
    "名字", "全名", "大名", "小名", "昵称", "外卖", "出租车", "快递", "救护车",
    # 老板叫我加班, 老师叫我写作业, 领导叫我开会, 妈妈叫我洗碗: someone told the player to do something.
    "加班", "开会", "上班", "上课", "写", "交", "打", "等", "洗", "搬", "陪", "送", "带", "读", "背", "练", "改",
)
# 我叫车了: calling a cab on its own, while 车晓 is still a surname.
_NICKNAME_NOT_NAMES = ("车",)
# Words people add after a name, any number of them: 叫我小明就行, 你可以叫我小明了吗, 有事你叫我哈.
# A capture made only of these words is not a name.
_NICKNAME_ENDINGS = (
    r'(?:就好了?|就行了?|就可以了?|即可|好了|吧|啊|呀|哦|喔|呢|嘛|啦|了'
    r'|哈|吗|么|呗|噢|哟|喂|嘿)*'
)
# 有事你叫我就行, 你叫我好了: nothing but those words follows the trigger, so no name was said.
_RE_ONLY_NICKNAME_ENDINGS = re.compile(_NICKNAME_ENDINGS + _FACT_END)
_RE_TRAILING_NICKNAME_ENDINGS = re.compile(_NICKNAME_ENDINGS + r"$")
# 我最喜欢的是猫, 我喜欢的动漫是孤独摇滚: the fact is what follows 是.
_WHAT_I_MEAN_IS = r'(?!的[^\s,，。！!？?~是不]{0,6}不[^\s,，。！!？?~是]{0,5}是)(?:的[^\s,，。！!？?~是]{0,6}是)?'

# Anchor facts (name, occupation) stay in the prompt however many newer facts exist.
_ANCHOR_CATEGORIES = ("nickname", "identity")
_RECALL_WINDOW = 200

# Upper bounds are exclusive. Stages switch at 20 and 80 like the levels do
# (calculate_affection_level), so Lv.5 never comes with the third stage.
_STAGE_GUIDANCE_TIERS: tuple[tuple[int, str], ...] = (
    (20, "阶段一（0-19分【初识相识】）：保持适度礼貌与客套距离感，略带拘谨，展现初次相识的克制，不可过早过度亲昵或轻易表白"),
    (50, "阶段二（20-49分【日常相伴】）：熟悉的朋友与同伴关系，日常轻松互动，可互相调侃与关照，保持好友边界"),
    (80, "阶段三（50-79分【心动共鸣】）：深厚信赖与心动萌芽，偶现害羞脸红或傲娇依赖，展现明显羁绊，情感自然递进"),
    (101, "阶段四（80-100分【恋慕誓约】）：专属誓约与深度依恋，由衷袒露爱意与心意相通，解锁最亲密的专属互动"),
)


def _is_plausible_nickname(text: str, match: re.Match, value: str) -> bool:
    """Tells a name ("我叫昂晴", "叫我昂晴就好") apart from phrases that share the trigger."""
    clause = _RE_CLAUSE_BREAK.split(text[:match.start()])[-1]
    if clause.endswith("把") or any(word in clause[-4:] for word in _NICKNAME_NEGATIONS):
        return False
    if _RE_ONLY_NICKNAME_ENDINGS.fullmatch(text, match.start(1), match.end()):
        return False
    # 么 is an ending, so the capture of 叫我怎么了 is 怎. The blocked word is still
    # there once the eaten endings are put back.
    spoken = text[match.start(1):match.end()]
    if value in _NICKNAME_NOT_NAMES:
        return False
    return not (
        value.startswith(_NICKNAME_NON_NAME_STARTS) or spoken.startswith(_NICKNAME_NON_NAME_STARTS)
    )


# "你还记得我喜欢什么吗？" asks about a preference instead of stating one, and a sentence-final
# particle (我最喜欢狗了, 我喜欢猫吧, 我也喜欢你哟) is not part of the thing liked.
_PREFERENCE_QUESTION_WORDS = ("什么", "啥", "哪个", "哪些", "哪里", "哪儿", "谁", "怎么")
_PREFERENCE_TRAILING_PARTICLES = "了啊呀哦呢嘛啦喔噢哈哟呗"
# 我喜欢这样 / 我讨厌那个 / 我喜欢他 / 我吃不了这么多: the thing is only pointed at, and
# means nothing in a later chat. 我喜欢这个游戏 names it and is kept.
_PREFERENCE_POINTING_WORDS = (
    "这", "那", "这样", "那样", "这个", "那个", "这些", "那些", "这种", "那种", "这样子", "那样子",
    "这么多", "那么多", "他", "她", "它", "他们", "她们", "它们", "自己", "大家",
    "这里", "那里", "这儿", "那儿", "现在", "一切", "这一切", "这些东西", "那些东西",
)
_PREFERENCE_ABOUT_THE_CHARACTER = frozenset({"你", "您"})
# 吧 is the particle in 猫吧 / 绿茶吧 / 喝酒吧. It stays when it belongs to the word:
# 去酒吧, 正统酒吧, 网吧, 泡吧, and a place such as 茶吧 or 旁边的咖啡吧.
_BA_DRINK_BEFORE_JIU = "红啤白米清洋黄果喝美烈烧药料"
_BA_PLACE = ("咖啡吧", "茶吧", "书吧", "水吧", "氧吧", "清吧", "迪吧", "冰吧")
_BA_PLACE_BOUNDARY = "去到来在进的家个"
# 我现在最喜欢绿茶 / 我还是不喜欢猫 / 我也讨厌香菜 / 我其实一直喜欢猫 / 我已经不喜欢猫了. Only these
# adverbs, at most two: a wider gap (我可能喜欢, 我才不喜欢) would store a like the player did not state.
_PREFERENCE_ADVERB = r"(?:(?:现在|还是|其实|一直|已经|也|还){1,2})"
# 我好喜欢你 / 我非常喜欢猫 / 我真的很讨厌香菜 / 我有点喜欢猫: how much, not whether.
_PREFERENCE_DEGREE = r"(?:最|真的很|真的|好|很|非常|特别|超级|超|挺|蛮|真|有点|有一点|有些)"
# 我爱吃草莓 / 我不爱喝咖啡: 爱 before what one does with the thing. 爱 alone stays out,
# so 我爱你 is not stored as a like.
_LOVE_TO_VERBS = "吃喝玩看听唱逛画"
_LOVE_TO = r"(?=[" + _LOVE_TO_VERBS + r"])"
# 我喜欢上了布丁 / 我喜欢上你了 / 我讨厌死你了 / 我讨厌死了 / 我喜欢过你: 上 (after 喜欢),
# 死 and 过 belong to the verb. They do only before 了 or a pronoun, so 我喜欢上海,
# 我喜欢上网, 我讨厌上你的当, 我讨厌死亡, 我喜欢过年 and 我喜欢过山车 keep theirs.
_OBJECT_AHEAD = r"(?=[ \t]*" + _FACT_CHARS + r")"
_DIE_OR_GUO = r"死了" + _OBJECT_AHEAD + r"|死(?=[你您他她它了])|过(?=[你您他她它])"
_LIKE_COMPLEMENT = r"(?:上了" + _OBJECT_AHEAD + r"|上(?=[你您他她它了])|" + _DIE_OR_GUO + r")?"
_DISLIKE_COMPLEMENT = r"(?:" + _DIE_OR_GUO + r")?"
_LIKE_TRIGGER = (
    r"(?:我" + _PREFERENCE_ADVERB + r"?" + _PREFERENCE_DEGREE + r"?喜欢" + _LIKE_COMPLEMENT
    + r"|我" + _PREFERENCE_ADVERB + r"?" + _PREFERENCE_DEGREE + r"?爱" + _LOVE_TO
    + r"|我超爱|我的爱好是|我平时喜欢" + _LIKE_COMPLEMENT + r")"
)
# 我不太喜欢猫 / 我不是很喜欢香菜 / 我一点也不喜欢: a softer or stronger 不, still a dislike.
# 我不再喜欢猫了 / 我再也不喜欢猫了: no longer, the usual way to take back a like.
# 我不是不喜欢 says the opposite and matches none of these.
_NOT_MUCH = r"(?:不太|不怎么|不是很|不是太|不大|一点也不|一点都不|并不|不再|再也不|不)"
_DISLIKE_TRIGGER = (
    r"(?:我" + _PREFERENCE_ADVERB + r"?" + _PREFERENCE_DEGREE + r"?" + _NOT_MUCH + r"喜欢"
    + r"|我" + _PREFERENCE_ADVERB + r"?" + _PREFERENCE_DEGREE + r"?" + _NOT_MUCH + r"爱" + _LOVE_TO
    + r"|我" + _PREFERENCE_ADVERB + r"?" + _PREFERENCE_DEGREE + r"?讨厌" + _DISLIKE_COMPLEMENT
    + r"|我吃不了|我受不了)"
)
_ALLERGY_MODIFIER = r"(?:" + _PREFERENCE_DEGREE + r"|还是|也|还|一直|其实|会|严重)"
_ALLERGY_HEDGES = ("可能", "好像", "似乎", "大概", "应该", "也许", "或许")


def _trailing_ba_is_the_word(value: str) -> bool:
    """True when a final 吧 is part of the thing, not the particle after it."""
    if value.endswith("酒吧"):
        return len(value) < 3 or value[-3] not in _BA_DRINK_BEFORE_JIU
    if value.endswith("网吧"):
        return not value.endswith("上网吧")
    if value.endswith("泡吧"):
        return True
    for word in _BA_PLACE:
        if value.endswith(word):
            head = value[:-len(word)]
            return not head or head[-1] in _BA_PLACE_BOUNDARY
    return False


# 我喜欢猫很多年了 / 其实我喜欢你很久了: how long it has lasted, not part of the like.
# Only with 了, so 我讨厌等很久 keeps what it says.
_RE_PREFERENCE_DURATION_TAIL = re.compile(
    r"(?:很久很久|好久好久|很久|好久|好多年|很多年|好几年|很长时间|好长时间|很长一段时间|这么久|这么多年)"
    r"[了啦][" + _PREFERENCE_TRAILING_PARTICLES + r"吧]*$"
)


def _preference_value(value: str, closes_with_de: bool = False) -> str | None:
    """The liked or disliked thing in a statement, or None when the clause is a question.

    closes_with_de: the trigger said 挺 or 蛮, so a final 的 closes 我挺喜欢猫的 and is not the thing.
    """
    # Strip trailing emoji and outer quotes first, without stripping leading emoji yet,
    # so an emoji-only like followed by a particle (我最喜欢🍣了) is not reduced to just 了.
    value = _strip_fact_decoration(value, strip_leading=False, keep_emoji_only=True)
    if not value:
        return None
    # 我喜欢你么 asks like 我喜欢你吗.
    if value.endswith(("吗", "么")) or any(word in value for word in _PREFERENCE_QUESTION_WORDS):
        return None
    value = _RE_PREFERENCE_DURATION_TAIL.sub("", value)
    value = value.rstrip(_PREFERENCE_TRAILING_PARTICLES)
    if value.endswith("吧") and not _trailing_ba_is_the_word(
        _strip_fact_decoration(value, keep_emoji_only=True)
    ):
        value = value[:-1].rstrip(_PREFERENCE_TRAILING_PARTICLES)
    if closes_with_de and len(value) > 1 and value.endswith("的"):
        value = value[:-1]
    value = _strip_fact_decoration(value, keep_emoji_only=True) if value else ""
    if value.startswith("的是"):
        value = _strip_fact_decoration(value[2:], keep_emoji_only=True)
    elif len(value) >= 3 and value[0] in _LOVE_TO_VERBS and value[1:3] == "的是":
        # 我喜欢吃的是草莓: the thing is 吃草莓.
        rest = _strip_fact_decoration(value[3:], keep_emoji_only=True)
        value = (value[0] + rest) if rest else ""
    elif len(value) >= 2 and value[0] in _LOVE_TO_VERBS and value[1] == "的":
        # 我喜欢吃的不是草莓 / 我爱吃的草莓卖完了: a relative clause, not the liked thing.
        return None
    elif value.startswith(("的", "是")):
        return None
    if value in _PREFERENCE_POINTING_WORDS:
        return None
    # 我喜欢吃 / 我不爱喝: the verb alone names nothing.
    if len(value) == 1 and value in _LOVE_TO_VERBS:
        return None
    return value or None


# 以前我是老师 / 小时候我讨厌青椒 / 曾经我喜欢猫: a time word before 我 in the same clause makes it a
# past statement, like 我以前是老师, so it is not remembered as how the player is now.
_PAST_TIME_BEFORE_WO = ("以前", "小时候", "曾经", "过去", "从前", "之前", "以往")
# 如果我是老师，… / 假如我叫小明 / 要是我讨厌香菜呢: an "if" right before 我 imagines the fact instead
# of stating it. 主要是我是学生 is not an "if".
_RE_IF_BEFORE_WO = re.compile(
    r"(?:如果|假如|假设|假使|假若|倘若|如若|若是|(?<![主只需重])要是|万一)(?:说)?(?:有一天|哪天|将来|以后)?$"
)


_PROMISE_KEPT_TRIGGER_WORDS = ("这周末一起", "下周末一起", "周末一起", "下次一定要", "下次一起", "改天一起", "以后一起")
_PROMISE_KEPT_TRIGGERS = "|".join(w.replace("一起", "一起(?!床)") for w in _PROMISE_KEPT_TRIGGER_WORDS)
_PROMISE_NEGATIONS = ("不", "没", "别", "如果", "要是", "只要", "先")
_RE_PROMISE_REMINDER = re.compile(r"(?:千万|可)?(?:不要|别|没)忘记?了?")
_PROMISE_PAST_PREFIXES = ("上", "上个", "每")
_PROMISE_PAST_WORDS = ("以前", "之前", "去年", "上次", "前天")
# 答应我好不好 / 以后一起吗 / 以后一起做什么呢 / 下次一起去哪呢 ask instead of promising.
_PROMISE_QUESTION_WORDS = ("好不好", "行不行", "可不可以", "要不要", "什么", "啥", "干嘛", "去哪", "哪里", "哪儿", "哪个", "哪些")
_PROMISE_TRAILING_PARTICLES = _PREFERENCE_TRAILING_PARTICLES
_PROMISE_TRAILING_PUNCT = "～…."
_PROMISE_EMPTY_LEFTOVERS = ("一件事", "件事", "一个要求", "一个请求", "没", "没有", "就好", "就行", "了就好", "了就行")


def _promise_value(text: str, match: re.Match, value: str) -> str | None:
    """What was promised, or None when the words after the trigger promise nothing."""
    value = value.rstrip(_PROMISE_TRAILING_PUNCT)
    if not value:
        return None
    if text[match.end():].lstrip("~～…. ").startswith(("?", "？")):
        return None
    clause = _RE_CLAUSE_BREAK.split(text[:match.start()])[-1]
    if value.startswith("周末一起") and (
        clause.endswith(_PROMISE_PAST_PREFIXES) or any(word in clause for word in _PROMISE_PAST_WORDS)
    ):
        return None
    if any(word in _RE_PROMISE_REMINDER.sub("", clause) for word in _PROMISE_NEGATIONS):
        return None
    # 你答应我的事呢 talks about a promise without saying it.
    if value.startswith("的"):
        return None
    if value.endswith(("吗", "么")) or any(word in value for word in _PROMISE_QUESTION_WORDS):
        return None
    trailing = _PROMISE_TRAILING_PARTICLES + _PROMISE_TRAILING_PUNCT
    value = value.rstrip(trailing)
    if value.endswith("吧") and not _trailing_ba_is_the_word(value):
        value = value[:-1].rstrip(trailing)
    # 我们约定好了。 / 我们约定过的: the promise is not in this clause.
    if not value.strip("好了过的") or value in _PROMISE_KEPT_TRIGGER_WORDS:
        return None
    # 答应我一件事 / 说好了没 / 说好了就好: the promise is not in this clause.
    if value in _PROMISE_EMPTY_LEFTOVERS:
        return None
    return value

