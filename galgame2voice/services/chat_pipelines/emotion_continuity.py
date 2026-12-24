"""Lightweight emotional continuity helper for chat prompt construction.

Inspects the already-loaded conversation messages (zero extra database queries)
to derive the character's recent emotional arc across the last 1-3 assistant turns
and emits a concise 1-2 line Chinese continuity hint when non-neutral or carrying
recent emotional momentum.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Sequence

from galgame2voice.services.chat_pipelines.line_validation import EMOTIONS
from galgame2voice.services.emotion_classifier import EMOTION_NAME_MAP
from galgame2voice.services.metrics_collector import MetricsCollector

NEUTRAL_EMOTION = "gentle"
MAX_RECENT_TURNS = 3
DEFAULT_CONTEXT_TOKEN_BUDGET = 12000

EMOTION_LABELS: dict[str, str] = {
    "gentle": "温柔平静",
    "happy": "开心轻快",
    "shy": "害羞腼腆",
    "tsundere": "傲娇别扭",
    "cool": "冷静沉稳",
    "sad": "低落难过",
    "angry": "生气不满",
}


@dataclass(frozen=True)
class EmotionalArc:
    """Recent emotional trajectory derived from the last 1-3 assistant turns."""

    recent_turn_emotions: tuple[str, ...]
    latest_line_emotion: str
    previous_line_emotion: str | None = None


def _normalize_emotion(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    token = raw.strip().lower()
    if not token:
        return None
    token = EMOTION_NAME_MAP.get(token, token)
    return token if token in EMOTIONS else None


def _read_field(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _extract_turn_emotions(message: Any) -> list[str]:
    """Extracts ordered valid emotions from one assistant message or SessionTurn."""
    if _read_field(message, "role") != "assistant":
        return []

    emotions: list[str] = []
    lines = _read_field(message, "lines")
    if isinstance(lines, list):
        for line in lines:
            if isinstance(line, dict):
                emo = _normalize_emotion(line.get("emotion"))
                if emo is not None:
                    emotions.append(emo)
        if emotions:
            return emotions

    content = _read_field(message, "content")
    if isinstance(content, str):
        stripped = content.lstrip()
        if stripped.startswith("{"):
            try:
                payload = json.loads(stripped)
            except (ValueError, TypeError):
                payload = None
            if isinstance(payload, dict):
                raw_lines = payload.get("lines")
                if isinstance(raw_lines, list):
                    for line in raw_lines:
                        if isinstance(line, dict) and not line.get("by"):
                            emo = _normalize_emotion(line.get("emotion"))
                            if emo is not None:
                                emotions.append(emo)
                if not emotions:
                    tts = payload.get("tts")
                    if isinstance(tts, dict):
                        emo = _normalize_emotion(tts.get("emotion"))
                        if emo is not None:
                            emotions.append(emo)

    if not emotions:
        fallback = _normalize_emotion(_read_field(message, "emotion"))
        if fallback is not None:
            emotions.append(fallback)
    return emotions


def extract_emotional_arc(
    messages: Sequence[Any],
    *,
    max_turns: int = MAX_RECENT_TURNS,
) -> EmotionalArc | None:
    """Derives the recent emotional arc from the last 1..max_turns assistant turns."""
    if max_turns <= 0 or not messages:
        return None

    turn_sequences: list[list[str]] = []
    for message in messages:
        turn_emotions = _extract_turn_emotions(message)
        if turn_emotions:
            turn_sequences.append(turn_emotions)

    if not turn_sequences:
        return None

    recent = turn_sequences[-max_turns:]
    turn_endings = tuple(seq[-1] for seq in recent)
    latest_seq = recent[-1]
    latest_line = latest_seq[-1]

    previous_line: str | None = None
    for emo in reversed(latest_seq[:-1]):
        if emo != latest_line:
            previous_line = emo
            break

    return EmotionalArc(
        recent_turn_emotions=turn_endings,
        latest_line_emotion=latest_line,
        previous_line_emotion=previous_line,
    )


def _estimate_messages_tokens(messages: Sequence[Any]) -> int:
    total = 0
    for message in messages:
        content = _read_field(message, "content")
        if isinstance(content, str) and content:
            total += MetricsCollector.estimate_tokens(content)
            continue
        zh = _read_field(message, "content_chinese")
        ja = _read_field(message, "content_japanese")
        if isinstance(zh, str) and zh:
            total += MetricsCollector.estimate_tokens(zh)
        if isinstance(ja, str) and ja:
            total += MetricsCollector.estimate_tokens(ja)
    return total


def format_emotion_continuity_hint(arc: EmotionalArc, after_break: bool = False) -> str | None:
    """Formats a crisp 1-2 line Chinese continuity hint, or None when purely neutral.

    ``after_break``: the player is back after hours, and last time's mood has had time to pass.
    """
    latest = arc.latest_line_emotion
    latest_label = EMOTION_LABELS.get(latest, latest)

    has_non_neutral = any(emo != NEUTRAL_EMOTION for emo in arc.recent_turn_emotions) or (
        arc.previous_line_emotion is not None and arc.previous_line_emotion != NEUTRAL_EMOTION
    )
    if not has_non_neutral:
        return None

    if after_break:
        if latest == NEUTRAL_EMOTION:
            return None
        return (
            f"【情绪连续性】上次分开时你处于「{latest_label}（{latest}）」的情绪，现在隔了一阵，心情已经平复了大半。\n"
            "按现在的时间和玩家这句话重新开始；还记得当时为什么这样，可以自然提起，但不要像刚发生一样。"
        )

    if latest != NEUTRAL_EMOTION:
        if len(arc.recent_turn_emotions) >= 2:
            trail = " → ".join(EMOTION_LABELS.get(e, e) for e in arc.recent_turn_emotions)
            line1 = f"【情绪连续性】上一轮结束时你处于「{latest_label}（{latest}）」的情绪（近期走势：{trail}）。"
        elif arc.previous_line_emotion is not None:
            prev_label = EMOTION_LABELS.get(arc.previous_line_emotion, arc.previous_line_emotion)
            line1 = (
                f"【情绪连续性】上一轮你从「{prev_label}」转为「{latest_label}（{latest}）」的情绪。"
            )
        else:
            line1 = f"【情绪连续性】上一轮结束时你处于「{latest_label}（{latest}）」的情绪中。"
        line2 = "除非玩家明显转移话题，否则请顺着这份余韵自然过渡，避免生硬跳变。"
        return f"{line1}\n{line2}"

    # Latest line returned to neutral, but carried non-neutral momentum right before it.
    prior_non_neutral: str | None = None
    if arc.previous_line_emotion is not None and arc.previous_line_emotion != NEUTRAL_EMOTION:
        prior_non_neutral = arc.previous_line_emotion
    else:
        for emo in reversed(arc.recent_turn_emotions[:-1]):
            if emo != NEUTRAL_EMOTION:
                prior_non_neutral = emo
                break
    if prior_non_neutral is None:
        return None

    prior_label = EMOTION_LABELS.get(prior_non_neutral, prior_non_neutral)
    line1 = f"【情绪连续性】你刚从「{prior_label}（{prior_non_neutral}）」缓和到「{latest_label}（{latest}）」，情绪仍有余波。"
    line2 = "除非话题已彻底翻篇，否则请自然承接这段情绪变化，不要像毫无铺垫一样切换。"
    return f"{line1}\n{line2}"


def build_emotion_continuity_hint(
    messages: Sequence[Any],
    *,
    max_turns: int = MAX_RECENT_TURNS,
    token_budget: int | None = DEFAULT_CONTEXT_TOKEN_BUDGET,
    after_break: bool = False,
) -> str | None:
    """Extracts the recent emotional arc and builds a budget-aware continuity hint."""
    arc = extract_emotional_arc(messages, max_turns=max_turns)
    if arc is None:
        return None
    hint = format_emotion_continuity_hint(arc, after_break)
    if not hint:
        return None
    if token_budget is not None:
        hint_tokens = MetricsCollector.estimate_tokens(hint)
        if _estimate_messages_tokens(messages) + hint_tokens > token_budget:
            return None
    return hint


__all__ = [
    "DEFAULT_CONTEXT_TOKEN_BUDGET",
    "EMOTION_LABELS",
    "EmotionalArc",
    "MAX_RECENT_TURNS",
    "NEUTRAL_EMOTION",
    "build_emotion_continuity_hint",
    "extract_emotional_arc",
    "format_emotion_continuity_hint",
]
