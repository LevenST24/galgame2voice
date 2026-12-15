"""Unit tests for galgame2voice.services.memory_layers."""

from __future__ import annotations

import pytest

from galgame2voice.services.memory_layers import (
    EMOTIONAL_CAUSE_REGEX,
    EMOTIONAL_MIND_REGEX,
    EMOTIONAL_WHAT_MAKES_REGEX,
    MEMORY_LAYER_ORDER,
    MEMORY_LAYERS,
    SHARED_EVENT_REGEX,
    MemoryLayerSpec,
    classify_memory_layer,
    clean_emotional_value,
    clean_shared_event_value,
)


def test_memory_layers_metadata_and_order() -> None:
    assert MEMORY_LAYER_ORDER == (
        "profile",
        "relationship",
        "shared_event",
        "promise",
        "emotional",
    )
    assert set(MEMORY_LAYERS.keys()) == set(MEMORY_LAYER_ORDER)
    for layer_id in MEMORY_LAYER_ORDER:
        spec = MEMORY_LAYERS[layer_id]
        assert isinstance(spec, MemoryLayerSpec)
        assert spec.id == layer_id
        assert spec.label
        assert spec.description


@pytest.mark.parametrize(
    ("category", "fact_key", "expected"),
    [
        ("nickname", None, "profile"),
        ("IDENTITY", None, "profile"),
        (" preference ", None, "profile"),
        ("relationship", None, "relationship"),
        ("bond", None, "relationship"),
        ("shared_event", None, "shared_event"),
        ("event", None, "shared_event"),
        ("promise", None, "promise"),
        ("todo", None, "promise"),
        ("emotional", None, "emotional"),
        ("mood", None, "emotional"),
        # Fallback to fact_key prefix
        (None, "promise_weekend_trip", "promise"),
        ("unknown", " shared_event_beach ", "shared_event"),
        ("", "EVENT_FESTIVAL", "shared_event"),
        (None, "emotional_rain", "emotional"),
        (None, "feeling_warm", "emotional"),
        (None, "relationship_sister", "relationship"),
        (None, "bond_level", "relationship"),
        # Category takes precedence over fact_key
        ("promise", "emotional_conflict", "promise"),
        # Unknowns default to profile
        (None, None, "profile"),
        ("unknown_cat", "unknown_key", "profile"),
    ],
)
def test_classify_memory_layer(category: str | None, fact_key: str | None, expected: str) -> None:
    assert classify_memory_layer(category, fact_key) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("我们上次一起去过海边", "一起去过海边"),
        ("我和你一起吃过拉面啊～", "一起吃过拉面"),
        ("陪你一起散过步", "一起散过步"),
        ("我们昨天一起淋过雨", "一起淋过雨"),
        ("跟你一起看了烟花大会！", "一起看了烟花大会"),
    ],
)
def test_clean_shared_event_value_valid(text: str, expected: str) -> None:
    match = SHARED_EVENT_REGEX.search(text)
    assert match is not None
    assert clean_shared_event_value(text, match, match.group(1)) == expected


@pytest.mark.parametrize(
    "text",
    [
        "我们一起去过海边吗？",
        "我们一起去过哪里",
        "如果我们一起去过海边",
        "我们从来没一起去过海边",
        "我们还没一起吃过拉面",
        "我们一起去了",
        "我们一起吃过",
        "我们一起去了那里",
        "我们一起吃过这个",
    ],
)
def test_clean_shared_event_value_rejected(text: str) -> None:
    match = SHARED_EVENT_REGEX.search(text)
    if match is None:
        return
    assert clean_shared_event_value(text, match, match.group(1)) is None


def test_clean_shared_event_value_edge_cases() -> None:
    match = SHARED_EVENT_REGEX.search("我们一起去过海边")
    assert match is not None
    assert clean_shared_event_value("我们一起去过海边", match, "") is None
    assert clean_shared_event_value("我们一起去过海边", match, "去过海边") is None
    assert clean_shared_event_value("我们一起去过海边", match, "一起") is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("送你花会让你很开心", "送你花会让你很开心"),
        ("其实提到离别会让你难过啊", "提到离别会让你难过"),
        ("今天的事让你开心", "今天的事让你开心"),
    ],
)
def test_clean_emotional_value_cause_valid(text: str, expected: str) -> None:
    match = EMOTIONAL_CAUSE_REGEX.search(text)
    assert match is not None
    assert clean_emotional_value(text, match, match.group(1), style="cause") == expected


@pytest.mark.parametrize(
    "text",
    [
        "送你花会让你开心？",
        "如果提到离别会让你难过",
        "这会让你开心",
        "今天会让你开心",
        "不会让你难过",
        "抱歉让你难过",
        "我让你开心",
    ],
)
def test_clean_emotional_value_cause_rejected(text: str) -> None:
    match = EMOTIONAL_CAUSE_REGEX.search(text)
    if match is None:
        return
    assert clean_emotional_value(text, match, match.group(1), style="cause") is None


def test_clean_emotional_value_what_makes() -> None:
    valid = "让你开心的是收到手写信啊"
    match = EMOTIONAL_WHAT_MAKES_REGEX.search(valid)
    assert match is not None
    assert clean_emotional_value(valid, match, match.group(1), style="what_makes") == "让你开心的是收到手写信"

    negated = "不会让你开心的是收到手写信"
    match_neg = EMOTIONAL_WHAT_MAKES_REGEX.search(negated)
    assert match_neg is not None
    assert clean_emotional_value(negated, match_neg, match_neg.group(1), style="what_makes") is None

    pointing = "让你开心的是这个"
    match_ptr = EMOTIONAL_WHAT_MAKES_REGEX.search(pointing)
    assert match_ptr is not None
    assert clean_emotional_value(pointing, match_ptr, match_ptr.group(1), style="what_makes") is None


def test_clean_emotional_value_mind() -> None:
    valid = "你很介意的是别人迟到"
    match = EMOTIONAL_MIND_REGEX.search(valid)
    assert match is not None
    assert clean_emotional_value(valid, match, match.group(1), style="mind") == "你很介意的是别人迟到"

    negated = "并不你很介意别人迟到"
    match_neg = EMOTIONAL_MIND_REGEX.search(negated)
    assert match_neg is not None
    assert clean_emotional_value(negated, match_neg, match_neg.group(1), style="mind") is None

    bad_de = "你很介意的声音"
    match_de = EMOTIONAL_MIND_REGEX.search(bad_de)
    assert match_de is not None
    assert clean_emotional_value(bad_de, match_de, match_de.group(1), style="mind") is None

    pointing = "你很介意这个"
    match_ptr = EMOTIONAL_MIND_REGEX.search(pointing)
    assert match_ptr is not None
    assert clean_emotional_value(pointing, match_ptr, match_ptr.group(1), style="mind") is None

    assert clean_emotional_value(valid, match, match.group(1), style="unknown") is None
