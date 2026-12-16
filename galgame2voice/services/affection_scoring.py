"""
Pure keyword-matching, scoring, emotion-resolution, and milestone/easter-egg
evaluation helpers for `AffectionService`.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from galgame2voice.schemas.character_behavior import CharacterBehaviorConfig, EasterEggSpec, MilestoneSpec
from galgame2voice.services.character_identity import memory_owner_id
from galgame2voice.services.emotion_classifier import EMOTION_NAME_MAP, VALID_EMOTIONS
from galgame2voice.services.emotion_references import EMOTION_SYNONYMS

_CLAUSE_SPLIT_RE = re.compile(r"[\s,，。！!?？~、；;：:…]+")
# A keyword right after one of these in the same clause is negated ("不喜欢你", "真不可爱", "谈不上好看",
# "并不是很可爱", "不是特别喜欢", "不觉得你可爱", "不会再喜欢你", "不是那么喜欢你", "没那么喜欢你", "不够温柔");
# a negated negation ("不是不可爱", "不得不喜欢你") is not, and neither is "特别" ("especially"), whose 别 is
# not "don't". 这么 only follows 不: "从来没这么喜欢你" is "never liked you this much".
_NEGATED_PREFIX_RE = re.compile(
    r"(?:(?<!不)(?<!并非)(?<!不是)(?<!不得)(?<!不能)"
    r"(?:不(?:是|太)?(?:那么|这么)|没(?:有)?那么|不|没|没有|(?<!特)别|莫|勿|未|甭)"
    r"(?:是|算|(?:觉得|认为)[你您她他]?|喜欢|爱|太|很|真|挺|怎么|会|能|想|肯|配|要|许|准|特别|再|够){0,3}"
    r"|算不上|谈不上|称不上|谁说(?:你|她|他|我)?|讨厌|最烦|恨透(?:了)?)$"
)
# Teasing compliments ask it back ("你哪里可爱了", "别以为你很可爱") or mock right after ("你可爱个鬼",
# "可爱什么啊"). Kept off preference topics so "你在哪里兼职" or "那家咖啡馆什么时候开门" still count, and
# "什么" only mocks at the end or before a particle/slur so "谢谢你什么事都帮我" still thanks.
_TEASING_PREFIX_RE = re.compile(r"(?:哪里|哪儿|以为(?:你|您|她|他|自己)?(?:很|真|挺|有多|多)?)$")
_MOCKING_SUFFIX_RE = re.compile(r"(?:个(?:鬼|屁|头|毛)|什么(?:$|[啊呀嘛呢啦吧哦哈鬼屁]|玩意|东西))")

EMOTION_KEYWORDS = {
    "tsundere": ["笨蛋", "才不是", "谁管你", "不要自作多情", "哼", "才没有", "别自以为是", "バカ"],
    "shy": ["脸红", "害羞", "唔……", "那个……", "别盯着我看", "秘密", "不好意思", "恥ずかしい"],
    "happy": ["太好了", "好高兴", "开心", "嘻嘻", "真棒", "笑", "うれしい", "よかった", "很高兴"],
    "sad": ["对不起", "难过", "伤心", "抱歉", "呜", "悲しい", "ごめん", "失落"],
    "gentle": ["微笑着", "没关系哦", "乖", "摸头", "辛苦了", "陪着你", "温柔", "大丈夫", "陪伴"],
    "cool": ["无聊", "……", "冷淡", "走开", "发卡", "別に"],
}


def _has_unnegated_keyword(text: str, keywords: list[str] | tuple[str, ...], *, check_teasing: bool = False) -> bool:
    """Whether a keyword appears in ``text`` without a negation right before it in the same clause."""
    for clause in _CLAUSE_SPLIT_RE.split(text):
        blocked_spans: list[tuple[int, int]] = []
        unnegated_spans: list[tuple[int, int]] = []
        for keyword in keywords:
            keyword = keyword.lower()
            pos = clause.find(keyword)
            while pos != -1:
                end = pos + len(keyword)
                prefix = clause[max(0, pos - 10) : pos]
                negated = bool(_NEGATED_PREFIX_RE.search(prefix)) or (
                    check_teasing
                    and bool(_TEASING_PREFIX_RE.search(prefix) or _MOCKING_SUFFIX_RE.match(clause, end))
                )
                if negated:
                    blocked_spans.append((pos, end))
                else:
                    unnegated_spans.append((pos, end))
                pos = clause.find(keyword, end)
        if any(
            not any(pos < b_end and b_pos < end for b_pos, b_end in blocked_spans)
            for pos, end in unnegated_spans
        ):
            return True
    return False


def evaluate_turn_points(
    user_text: str,
    cfg: CharacterBehaviorConfig,
    compliment_keywords: list[str] | tuple[str, ...],
    *,
    consume_budget: Callable[[str, int, int, int | None], int] | None = None,
) -> tuple[int, list[str]]:
    """Evaluates base, compliment, positive, and negative keyword rules for a behavior config."""
    base = cfg.base_turn_points
    reasons = ["base_turn", f"base_interaction (+{base})"]
    if not user_text or not isinstance(user_text, str):
        return base, reasons

    points = base
    combined = user_text[:4000].lower()

    compliment_awarded = False
    if cfg.inherit_default_compliments and _has_unnegated_keyword(
        combined, compliment_keywords, check_teasing=True
    ):
        points += 2
        reasons.extend(["compliment", "warm_compliment (+2)"])
        compliment_awarded = True

    for idx, rule in enumerate(cfg.positive_keywords):
        if rule.reason == "compliment" and compliment_awarded:
            continue
        if not _has_unnegated_keyword(combined, rule.keywords, check_teasing=rule.check_teasing):
            continue

        awarded = rule.delta
        if consume_budget is not None and (rule.cooldown_turns > 0 or rule.daily_cap is not None):
            awarded = consume_budget(rule.effective_id(idx), rule.delta, rule.cooldown_turns, rule.daily_cap)
        if awarded <= 0:
            continue

        points += awarded
        if rule.reason == "compliment":
            compliment_awarded = True
            reasons.extend(["compliment", f"warm_compliment (+{awarded})"])
        else:
            reasons.extend([rule.reason, f"{rule.reason} (+{awarded})"])

    for idx, neg_rule in enumerate(cfg.negative_keywords):
        matched = (
            _has_unnegated_keyword(combined, neg_rule.keywords, check_teasing=False)
            if neg_rule.respect_negation
            else any(kw.lower() in combined for kw in neg_rule.keywords)
        )
        if not matched:
            continue

        penalty_abs = abs(neg_rule.delta)
        if consume_budget is not None and (neg_rule.cooldown_turns > 0 or neg_rule.daily_cap is not None):
            penalty_abs = consume_budget(
                neg_rule.effective_id(idx), penalty_abs, neg_rule.cooldown_turns, neg_rule.daily_cap
            )
        if penalty_abs <= 0:
            continue

        points -= penalty_abs
        reasons.extend([neg_rule.reason, f"{neg_rule.reason} (-{penalty_abs})"])

    clamped = max(cfg.min_turn_points, min(cfg.max_turn_points, points))
    return clamped, reasons


def match_easter_egg(
    user_text: str,
    current_level: int,
    current_score: int | None,
    cfg: CharacterBehaviorConfig,
) -> EasterEggSpec | None:
    """Returns the first eligible matching EasterEggSpec from ``cfg``, if any."""
    if not user_text or not isinstance(user_text, str) or not cfg.easter_eggs:
        return None
    try:
        curr_lvl = int(current_level)
    except (TypeError, ValueError):
        curr_lvl = 1

    text_lower = user_text[:4000].lower()
    for egg in cfg.easter_eggs:
        if egg.is_eligible(curr_lvl, current_score) and egg.matches_text(text_lower):
            return egg
    return None


def resolve_turn_emotion(
    current: Any,
    explicit_emotion: str | None,
    triggered_egg: dict[str, Any] | None,
) -> str:
    """Resolves target emotion using explicit classification or easter egg triggers."""
    clean_exp = (explicit_emotion or "").strip().lower()
    if clean_exp and clean_exp in EMOTION_SYNONYMS:
        emotion = EMOTION_SYNONYMS[clean_exp]
    elif clean_exp and clean_exp in EMOTION_NAME_MAP:
        emotion = EMOTION_NAME_MAP[clean_exp]
    else:
        raw_clean = (current.current_emotion or "").strip().lower()
        emotion = EMOTION_SYNONYMS.get(raw_clean, EMOTION_NAME_MAP.get(raw_clean, raw_clean))

    if triggered_egg:
        egg_emo = (triggered_egg.get("emotion") or "").strip().lower()
        if egg_emo:
            emotion = EMOTION_SYNONYMS.get(egg_emo, EMOTION_NAME_MAP.get(egg_emo, egg_emo))

    if emotion not in VALID_EMOTIONS:
        emotion = "gentle"
    return emotion


def collect_new_dialogue_ids(
    updated: Any,
    triggered_egg: dict[str, Any] | None,
    cfg: CharacterBehaviorConfig,
    *,
    new_milestones_out: list[MilestoneSpec] | None = None,
) -> list[str]:
    """Collects newly unlocked milestone and easter egg dialogue IDs for the current state."""
    new_dialogue_ids: list[str] = []
    unlocked_set = set(updated.unlocked_dialogues)

    for milestone in cfg.milestones:
        if (
            milestone.is_reached(updated.affection_level, updated.affection_score)
            and milestone.id not in unlocked_set
        ):
            new_dialogue_ids.append(milestone.id)
            unlocked_set.add(milestone.id)
            if new_milestones_out is not None:
                new_milestones_out.append(milestone)

    if triggered_egg and triggered_egg["id"] not in unlocked_set:
        new_dialogue_ids.append(triggered_egg["id"])

    return new_dialogue_ids


def normalize_user_and_character_ids(user_id: Any, character_id: Any) -> tuple[str, int]:
    """Normalizes user_id string and character_id integer with safe defaults."""
    u_id = (user_id or "").strip() or "default_user"
    return u_id, memory_owner_id(character_id)
