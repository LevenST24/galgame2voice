"""Unit tests for galgame2voice.services.chat_pipelines.emotion_continuity."""

from __future__ import annotations

from dataclasses import dataclass
import json

from galgame2voice.services.chat_pipelines.emotion_continuity import (
    NEUTRAL_EMOTION,
    EmotionalArc,
    build_emotion_continuity_hint,
    extract_emotional_arc,
    format_emotion_continuity_hint,
)


@dataclass
class _TurnObj:
    role: str
    content: str = ""
    emotion: str | None = None
    content_chinese: str = ""
    content_japanese: str = ""


def test_extract_emotional_arc_empty_and_invalid() -> None:
    assert extract_emotional_arc([]) is None
    assert extract_emotional_arc([{"role": "assistant", "emotion": "happy"}], max_turns=0) is None
    assert extract_emotional_arc([{"role": "user", "emotion": "happy"}]) is None
    assert extract_emotional_arc([{"role": "assistant", "content": "{not-json"}]) is None
    assert extract_emotional_arc([{"role": "assistant", "emotion": "unknown_emo"}]) is None


def test_extract_emotional_arc_sources_and_precedence() -> None:
    messages = [
        {"role": "assistant", "lines": [{"emotion": "happy"}, {"emotion": "shy"}]},
        {
            "role": "assistant",
            "content": json.dumps({"lines": [{"emotion": "cool"}, {"emotion": "sad"}]}),
        },
        {
            "role": "assistant",
            "content": json.dumps({"tts": {"emotion": "angry"}}),
        },
        _TurnObj(role="assistant", emotion="tsundere"),
    ]
    arc = extract_emotional_arc(messages, max_turns=3)
    assert arc == EmotionalArc(
        recent_turn_emotions=("sad", "angry", "tsundere"),
        latest_line_emotion="tsundere",
        previous_line_emotion=None,
    )


def test_extract_emotional_arc_previous_line_emotion() -> None:
    messages = [
        {"role": "assistant", "lines": [{"emotion": "happy"}, {"emotion": "shy"}, {"emotion": "shy"}]},
    ]
    arc = extract_emotional_arc(messages)
    assert arc == EmotionalArc(
        recent_turn_emotions=("shy",),
        latest_line_emotion="shy",
        previous_line_emotion="happy",
    )


def test_format_emotion_continuity_hint_branches() -> None:
    # Purely neutral -> None
    assert (
        format_emotion_continuity_hint(
            EmotionalArc(recent_turn_emotions=(NEUTRAL_EMOTION,), latest_line_emotion=NEUTRAL_EMOTION)
        )
        is None
    )

    # Non-neutral with multi-turn trail
    hint_trail = format_emotion_continuity_hint(
        EmotionalArc(recent_turn_emotions=("happy", "shy"), latest_line_emotion="shy")
    )
    assert hint_trail is not None
    assert "开心轻快 → 害羞腼腆" in hint_trail

    # Non-neutral single turn with previous_line_emotion
    hint_intra = format_emotion_continuity_hint(
        EmotionalArc(
            recent_turn_emotions=("angry",),
            latest_line_emotion="angry",
            previous_line_emotion="sad",
        )
    )
    assert hint_intra is not None
    assert "从「低落难过」转为「生气不满（angry）」" in hint_intra

    # Non-neutral single turn without previous_line_emotion
    hint_single = format_emotion_continuity_hint(
        EmotionalArc(recent_turn_emotions=("cool",), latest_line_emotion="cool")
    )
    assert hint_single is not None
    assert "处于「冷静沉稳（cool）」" in hint_single

    # Returned to neutral after non-neutral momentum
    hint_recover = format_emotion_continuity_hint(
        EmotionalArc(
            recent_turn_emotions=("sad", NEUTRAL_EMOTION),
            latest_line_emotion=NEUTRAL_EMOTION,
        )
    )
    assert hint_recover is not None
    assert "从「低落难过（sad）」缓和到「温柔平静（gentle）」" in hint_recover


def test_build_emotion_continuity_hint_budget() -> None:
    messages = [
        {"role": "user", "content": "你好"},
        {"role": "assistant", "emotion": "happy", "content": "今天天气真好！"},
    ]
    hint = build_emotion_continuity_hint(messages, token_budget=None)
    assert hint is not None

    # Tight budget drops the hint
    assert build_emotion_continuity_hint(messages, token_budget=5) is None

    # Bilingual fields on object messages also count toward token budget
    bilingual = [
        _TurnObj(role="user", content_chinese="你好" * 50, content_japanese="こんにちは" * 50),
        _TurnObj(role="assistant", emotion="happy", content_chinese="开心"),
    ]
    assert build_emotion_continuity_hint(bilingual, token_budget=20) is None
