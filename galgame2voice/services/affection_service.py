"""
Dynamic Affection State Machine & Galgame Easter Egg Service for galgame2voice.
Manages 5-tier intimacy levels, data-driven character behavior packs (`behavior.json`),
daily rate limits, emotional state transitions, and interactive easter egg unlocks.
"""

from __future__ import annotations

import asyncio
from datetime import date
import logging
import re
import threading
from pathlib import Path
from typing import Any

from galgame2voice.database.crud_modules.memory_affection import apply_turn_affection
from galgame2voice.database.session import get_database_path, get_db
from galgame2voice.schemas.character_behavior import CharacterBehaviorConfig, EasterEggSpec, MilestoneSpec
from galgame2voice.services.character_behavior import (
    DEFAULT_COMPLIMENT_KEYWORDS,
    resolve_character_behavior,
)
from galgame2voice.services.character_identity import memory_owner_id
from galgame2voice.services.emotion_classifier import EMOTION_NAME_MAP, VALID_EMOTIONS
from galgame2voice.services.emotion_references import EMOTION_SYNONYMS

logger = logging.getLogger("galgame2voice.services.affection_service")

_RULE_STATE_MAX_ENTRIES = 4096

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


class AffectionService:
    """
    State machine controlling character intimacy, emotion transitions,
    data-driven behavior rules, and milestone / easter egg dialogue unlocks.
    """

    COMPLIMENT_KEYWORDS = list(DEFAULT_COMPLIMENT_KEYWORDS)

    @staticmethod
    def get_fallback_payload(emotion: str) -> dict[str, Any]:
        """Returns standard neutral affection payload used when an affection update fails."""
        return {
            "score": 0,
            "level": 1,
            "level_name": "初识/生疏",
            "emotion": emotion,
            "points_earned": 0,
            "new_milestones": [],
        }

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = str(db_path) if db_path is not None else get_database_path()
        self._rule_state_lock = threading.Lock()
        self._rule_last_turn: dict[tuple[str, int, str], int] = {}
        self._rule_daily_delta: dict[tuple[str, int, str, str], int] = {}

    def _check_and_consume_rule_budget(
        self,
        *,
        user_id: str,
        character_id: int,
        rule_id: str,
        requested_abs_delta: int,
        cooldown_turns: int,
        daily_cap: int | None,
        current_turn: int,
        today: str,
        rollback_log: list[tuple[str, Any, Any]] | None = None,
    ) -> int:
        """Checks per-rule cooldown & daily cap and returns the allowed absolute delta (0 if blocked)."""
        if requested_abs_delta <= 0:
            return 0
        cooldown_key = (user_id, character_id, rule_id)
        daily_key = (user_id, character_id, rule_id, today)

        with self._rule_state_lock:
            if cooldown_turns > 0:
                last_turn = self._rule_last_turn.get(cooldown_key)
                if last_turn is not None and 0 <= (current_turn - last_turn) <= cooldown_turns:
                    return 0

            allowed = requested_abs_delta
            if daily_cap is not None:
                used = self._rule_daily_delta.get(daily_key, 0)
                remaining = max(0, daily_cap - used)
                allowed = min(requested_abs_delta, remaining)
                if allowed <= 0:
                    return 0
                if rollback_log is not None:
                    rollback_log.append(("daily", daily_key, self._rule_daily_delta.get(daily_key)))
                if len(self._rule_daily_delta) >= _RULE_STATE_MAX_ENTRIES and daily_key not in self._rule_daily_delta:
                    self._rule_daily_delta.pop(next(iter(self._rule_daily_delta)), None)
                self._rule_daily_delta[daily_key] = used + allowed

            if cooldown_turns > 0:
                if rollback_log is not None:
                    rollback_log.append(("cooldown", cooldown_key, self._rule_last_turn.get(cooldown_key)))
                if len(self._rule_last_turn) >= _RULE_STATE_MAX_ENTRIES and cooldown_key not in self._rule_last_turn:
                    self._rule_last_turn.pop(next(iter(self._rule_last_turn)), None)
                self._rule_last_turn[cooldown_key] = current_turn

        return allowed

    def _rollback_rule_budget(self, rollback_log: list[tuple[str, Any, Any]]) -> None:
        """Restores rule cooldown/cap state if the surrounding DB transaction rolls back."""
        if not rollback_log:
            return
        with self._rule_state_lock:
            for kind, key, previous in reversed(rollback_log):
                store: dict[Any, int] = self._rule_daily_delta if kind == "daily" else self._rule_last_turn
                if previous is None:
                    store.pop(key, None)
                else:
                    store[key] = previous

    def _evaluate_turn_points(
        self,
        user_text: str,
        cfg: CharacterBehaviorConfig,
        *,
        user_id: str | None = None,
        character_id: int | None = None,
        current_turn: int | None = None,
        today: str | None = None,
        rollback_log: list[tuple[str, Any, Any]] | None = None,
    ) -> tuple[int, list[str]]:
        """Evaluates base, compliment, positive, and negative keyword rules for a behavior config."""
        base = cfg.base_turn_points
        reasons = ["base_turn", f"base_interaction (+{base})"]
        if not user_text or not isinstance(user_text, str):
            return base, reasons

        points = base
        combined = user_text[:4000].lower()
        track_limits = user_id is not None and character_id is not None and current_turn is not None and today is not None

        compliment_awarded = False
        if cfg.inherit_default_compliments and _has_unnegated_keyword(
            combined, self.COMPLIMENT_KEYWORDS, check_teasing=True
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
            if track_limits and (rule.cooldown_turns > 0 or rule.daily_cap is not None):
                assert user_id is not None and character_id is not None and current_turn is not None and today is not None
                awarded = self._check_and_consume_rule_budget(
                    user_id=user_id,
                    character_id=character_id,
                    rule_id=rule.effective_id(idx),
                    requested_abs_delta=rule.delta,
                    cooldown_turns=rule.cooldown_turns,
                    daily_cap=rule.daily_cap,
                    current_turn=current_turn,
                    today=today,
                    rollback_log=rollback_log,
                )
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
            if track_limits and (neg_rule.cooldown_turns > 0 or neg_rule.daily_cap is not None):
                assert user_id is not None and character_id is not None and current_turn is not None and today is not None
                penalty_abs = self._check_and_consume_rule_budget(
                    user_id=user_id,
                    character_id=character_id,
                    rule_id=neg_rule.effective_id(idx),
                    requested_abs_delta=penalty_abs,
                    cooldown_turns=neg_rule.cooldown_turns,
                    daily_cap=neg_rule.daily_cap,
                    current_turn=current_turn,
                    today=today,
                    rollback_log=rollback_log,
                )
            if penalty_abs <= 0:
                continue

            points -= penalty_abs
            reasons.extend([neg_rule.reason, f"{neg_rule.reason} (-{penalty_abs})"])

        clamped = max(cfg.min_turn_points, min(cfg.max_turn_points, points))
        return clamped, reasons

    def calculate_turn_points(
        self,
        user_text: str,
        assistant_text: str = "",
        character_name: str | None = None,
        *,
        behavior: CharacterBehaviorConfig | None = None,
        pack_dir: Path | None = None,
    ) -> tuple[int, list[str]]:
        """Calculates turn affection points and reason tags using the active behavior config."""
        cfg = behavior if behavior is not None else resolve_character_behavior(character_name, pack_dir=pack_dir)
        return self._evaluate_turn_points(user_text, cfg)

    def calculate_interaction_points(
        self,
        user_text: str,
        assistant_text: str = "",
        character_name: str | None = None,
        *,
        behavior: CharacterBehaviorConfig | None = None,
        pack_dir: Path | None = None,
    ) -> tuple[int, list[str]]:
        """Calculates affection points earned for a turn based on content analysis."""
        return self.calculate_turn_points(
            user_text, assistant_text, character_name, behavior=behavior, pack_dir=pack_dir
        )

    @staticmethod
    def _match_easter_egg(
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

    def check_easter_eggs(
        self,
        user_text: str,
        current_level: int = 1,
        character_name: str | None = None,
        *,
        current_score: int | None = None,
        behavior: CharacterBehaviorConfig | None = None,
        pack_dir: Path | None = None,
    ) -> dict[str, Any] | None:
        """Checks if the user input triggers a configured Galgame easter egg dialogue."""
        if not user_text or not isinstance(user_text, str):
            return None
        cfg = behavior if behavior is not None else resolve_character_behavior(character_name, pack_dir=pack_dir)
        egg = self._match_easter_egg(user_text, current_level, current_score, cfg)
        return egg.to_payload() if egg is not None else None

    def _resolve_turn_emotion(
        self,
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

    def _collect_new_dialogue_ids(
        self,
        updated: Any,
        triggered_egg: dict[str, Any] | None,
        character_name: str | None = None,
        *,
        behavior: CharacterBehaviorConfig | None = None,
        pack_dir: Path | None = None,
        new_milestones_out: list[MilestoneSpec] | None = None,
    ) -> list[str]:
        """Collects newly unlocked milestone and easter egg dialogue IDs for the current state.

        When ``new_milestones_out`` is given, the newly reached ``MilestoneSpec`` objects are appended to it.
        """
        cfg = behavior if behavior is not None else resolve_character_behavior(character_name, pack_dir=pack_dir)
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

    @staticmethod
    def _normalize_user_and_character_ids(user_id: Any, character_id: Any) -> tuple[str, int]:
        """Normalizes user_id string and character_id integer with safe defaults."""
        u_id = (user_id or "").strip() or "default_user"
        return u_id, memory_owner_id(character_id)

    async def handle_turn_affection(
        self,
        user_id: str = "default_user",
        character_id: int = 1,
        user_text: str = "",
        assistant_text: str = "",
        daily_limit: int = 15,
        explicit_emotion: str | None = None,
        character_name: str | None = None,
        *,
        behavior: CharacterBehaviorConfig | None = None,
        pack_dir: Path | None = None,
        today_date_str: str | None = None,
    ) -> dict[str, Any]:
        """
        Processes a full turn of affection update:
        1. Resolve active character's `CharacterBehaviorConfig`
        2. Detect eligible easter egg from user text and current state
        3. Calculate turn delta (including cooldown/cap bounds & easter egg bonus)
        4. Resolve emotion (explicit classification, or easter egg emotion)
        5. Atomically update SQLite score, emotion, and unlocked milestones/easter eggs
        """
        u_id, char_id = self._normalize_user_and_character_ids(user_id, character_id)
        try:
            d_limit = max(0, int(daily_limit))
        except (TypeError, ValueError):
            d_limit = 15

        u_text = (user_text or "")[:4000] if isinstance(user_text, str) else ""
        today = today_date_str or date.today().isoformat()

        cfg = (
            behavior
            if behavior is not None
            else await asyncio.to_thread(resolve_character_behavior, character_name, pack_dir=pack_dir)
        )

        triggered_egg_spec: EasterEggSpec | None = None
        triggered_egg: dict[str, Any] | None = None
        reasons: list[str] = []
        rule_rollback_log: list[tuple[str, Any, Any]] = []
        new_milestones: list[MilestoneSpec] = []

        def _resolve_emotion(current: Any) -> str:
            nonlocal triggered_egg_spec, triggered_egg
            triggered_egg_spec = self._match_easter_egg(
                u_text, current.affection_level, current.affection_score, cfg
            )
            triggered_egg = triggered_egg_spec.to_payload() if triggered_egg_spec is not None else None
            return self._resolve_turn_emotion(current, explicit_emotion, triggered_egg)

        def _resolve_delta(current: Any) -> int:
            nonlocal reasons
            points, turn_reasons = self._evaluate_turn_points(
                u_text,
                cfg,
                user_id=u_id,
                character_id=char_id,
                current_turn=current.interaction_count,
                today=today,
                rollback_log=rule_rollback_log,
            )
            if triggered_egg_spec is not None and triggered_egg_spec.bonus_delta > 0:
                already_unlocked = triggered_egg_spec.id in current.unlocked_dialogues
                if not (triggered_egg_spec.one_time_bonus and already_unlocked):
                    points = max(
                        cfg.min_turn_points,
                        min(cfg.max_turn_points, points + triggered_egg_spec.bonus_delta),
                    )
                    turn_reasons.extend(
                        [
                            "easter_egg_bonus",
                            f"easter_egg:{triggered_egg_spec.id} (+{triggered_egg_spec.bonus_delta})",
                        ]
                    )
            reasons = turn_reasons
            return points

        def _collect_dialogues(post_increment: Any) -> list[str]:
            new_milestones.clear()
            return self._collect_new_dialogue_ids(
                post_increment, triggered_egg, character_name, behavior=cfg, new_milestones_out=new_milestones
            )

        try:
            async with get_db(self.db_path) as conn:
                updated, actual_gain, level_up = await apply_turn_affection(
                    conn=conn,
                    user_id=u_id,
                    character_id=char_id,
                    delta_points=cfg.base_turn_points,
                    daily_limit=d_limit,
                    resolve_emotion=_resolve_emotion,
                    collect_dialogue_ids=_collect_dialogues,
                    today_date_str=today,
                    resolve_delta=_resolve_delta,
                )
        except BaseException:
            self._rollback_rule_budget(rule_rollback_log)
            raise

        custom_stage = cfg.resolve_stage(updated.affection_score)
        effective_level_name = custom_stage.display_name if custom_stage is not None else updated.level_name

        return {
            "score": updated.affection_score,
            "level": updated.affection_level,
            "level_name": effective_level_name,
            "emotion": updated.current_emotion,
            "points_earned": actual_gain,
            "daily_points_earned": updated.daily_points_earned,
            "daily_limit": daily_limit,
            "interaction_count": updated.interaction_count,
            "level_up": level_up,
            "reasons": reasons,
            "easter_egg": triggered_egg,
            "new_milestones": [{"id": m.id, "title": m.title, "level": m.level} for m in new_milestones],
            "unlocked_count": sum(
                1 for item in updated.unlocked_dialogues if not str(item).startswith("story_event:")
            ),
            "custom_nickname": updated.custom_nickname,
        }


EMOTION_KEYWORDS = {
    "tsundere": ["笨蛋", "才不是", "谁管你", "不要自作多情", "哼", "才没有", "别自以为是", "バカ"],
    "shy": ["脸红", "害羞", "唔……", "那个……", "别盯着我看", "秘密", "不好意思", "恥ずかしい"],
    "happy": ["太好了", "好高兴", "开心", "嘻嘻", "真棒", "笑", "うれしい", "よかった", "很高兴"],
    "sad": ["对不起", "难过", "伤心", "抱歉", "呜", "悲しい", "ごめん", "失落"],
    "gentle": ["微笑着", "没关系哦", "乖", "摸头", "辛苦了", "陪着你", "温柔", "大丈夫", "陪伴"],
    "cool": ["无聊", "……", "冷淡", "走开", "发卡", "別に"],
}

__all__ = [
    "AffectionService",
    "EMOTION_KEYWORDS",
]
