"""Unit tests for reply_contract and voice_resolver."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from galgame2voice.services.character_identity import AmbiguousProfileName
from galgame2voice.services.chat_pipelines.reply_contract import (
    OLD_FORMAT_END,
    OLD_FORMAT_HEADER,
    OLD_FORMAT_START,
    _LEGACY_BILINGUAL_OUTPUT_CONTRACT,
    extract_reply_choices,
    format_lines_turn,
    normalize_reply_choices,
    render_lines_contract,
    strip_old_format_block,
)
from galgame2voice.services.voice_resolver import (
    ResolvedVoiceContext,
    VoiceContextChangedError,
    VoiceContextUnavailableError,
    VoiceProfileResolver,
    _extract_field,
    get_voice_resolver,
)


# ---------------------------------------------------------------------------
# reply_contract.py
# ---------------------------------------------------------------------------


def test_normalize_reply_choices_boundaries_and_dedup():
    assert normalize_reply_choices("not a list") == []
    assert normalize_reply_choices(["a", "b"], max_choices=1) == []
    assert normalize_reply_choices(["a", "b"], max_chars=0) == []
    assert normalize_reply_choices(["only one"]) == []

    raw = [
        123,
        None,
        "   ",
        "\t\r\n",
        "  First\n\tchoice  ",
        "First choice",
        "x" * 11,
        "Second",
        "Third",
        "Fourth",
    ]
    assert normalize_reply_choices(raw, max_choices=3, max_chars=12) == [
        "First choice",
        "x" * 11,
        "Second",
    ]
    # Exact max_chars=10 drops "First choice" (12 chars) and "x"*11 (11 chars)
    assert normalize_reply_choices(raw, max_choices=3, max_chars=10) == [
        "Second",
        "Third",
        "Fourth",
    ]


def test_extract_reply_choices_various_formats():
    assert extract_reply_choices("") == []
    assert extract_reply_choices("   ") == []
    assert extract_reply_choices(None) == []  # type: ignore[arg-type]
    assert extract_reply_choices('{"choices": ["a", "b"]}', max_choices=1) == []
    assert extract_reply_choices('{"choices": ["a", "b"]}', max_chars=0) == []
    assert extract_reply_choices("no json here") == []
    assert extract_reply_choices('["a", "b"]') == []

    # Fenced JSON + thinking tags
    fenced = (
        "<think>internal</think>\n"
        "<reasoning>more</reasoning>\n"
        "```json\n"
        '{"lines": [], "choices": ["Go left", "Go right"]}\n'
        "```\n"
        "<thought>unclosed"
    )
    assert extract_reply_choices(fenced) == ["Go left", "Go right"]

    # Orphan closing tag
    orphan = 'junk</thinking>{"choices": ["Yes", "No"]}'
    assert extract_reply_choices(orphan) == ["Yes", "No"]

    # Fallback raw_decode when surrounded by non-JSON text
    embedded = 'prefix {"bad": 1} middle {"choices": ["A", "B"]} suffix'
    assert extract_reply_choices(embedded) == ["A", "B"]

    # Malformed JSON with no valid choices object
    assert extract_reply_choices('prefix {"choices": [bad]}') == []


def test_render_lines_contract_menu_variants():
    base = render_lines_contract(None)
    assert "不要输出 index、audio、outfit 或 pose。" in base
    assert "blush" not in base

    menu = {
        "faces": ["smile", "sad", ""],
        "poses": ["p1", "p2"],
        "pose_names": {"p1": "Standing"},
        "blush": True,
        "scenes": ["room", "park", ""],
        "scene_names": {"room": "My Room", "park": "park"},
    }
    rendered = render_lines_contract(menu)
    assert "不要输出 index、audio 或 outfit。" in rendered
    assert "p1（Standing）、p2（p2）" in rendered
    assert "face 通常每行都给出，只能取：smile、sad。" in rendered
    assert "blush 仅在需要时设为 true" in rendered
    assert "room（My Room）、park" in rendered


def test_strip_old_format_block():
    assert strip_old_format_block("") == ""
    assert strip_old_format_block("plain prompt") == "plain prompt"

    with_legacy = f"Intro\n{_LEGACY_BILINGUAL_OUTPUT_CONTRACT}\nOutro"
    assert strip_old_format_block(with_legacy) == "Intro\n\nOutro"

    with_header = f"Before\n{OLD_FORMAT_HEADER}\n{OLD_FORMAT_START} body {OLD_FORMAT_END}\nAfter"
    assert strip_old_format_block(with_header) == "Before\nAfter"

    unclosed = f"Keep {OLD_FORMAT_START} without end"
    assert strip_old_format_block(unclosed) == unclosed


def test_format_lines_turn():
    replayed_str = format_lines_turn(
        None,
        chinese="你好",
        japanese="こんにちは",
        emotion="happy",
        tts={"speed": 1.2},
    )
    data = json.loads(replayed_str)
    assert data["tts"] == {"speed": 1.2, "temp": 1.0, "emotion": "happy"}
    assert len(data["lines"]) >= 1
    assert data["lines"][0]["emotion"] == "happy"

    custom = format_lines_turn(
        ["skip-me", {"zh": "中", "ja": "日", "act": "bad"}],  # type: ignore[list-item]
        chinese="",
        japanese="",
        emotion=None,
        tts=None,
    )
    custom_data = json.loads(custom)
    assert "tts" not in custom_data
    assert custom_data["lines"] == [{"zh": "中", "ja": "日", "emotion": "gentle", "act": {}}]


# ---------------------------------------------------------------------------
# voice_resolver.py
# ---------------------------------------------------------------------------


def test_resolved_voice_context_get_emotion_ref():
    ctx = ResolvedVoiceContext(
        profile_id=1,
        name="Test",
        gpt_weights_path="",
        sovits_weights_path="",
        ref_audio_path="",
        prompt_text="",
        prompt_lang="ja",
        text_lang="ja",
        emotions={
            "happy": {"ref_audio_path": "h.wav", "prompt_text": "hi", "prompt_lang": "ja"},
        },
    )
    assert ctx.get_emotion_ref("") is None
    assert ctx.get_emotion_ref("  HAPPY ") == {"ref_audio_path": "h.wav", "prompt_text": "hi", "prompt_lang": "ja"}
    assert ctx.get_emotion_ref("missing") is None


def test_extract_field():
    obj = SimpleNamespace(name="Alice")
    assert _extract_field(obj, "name") == "Alice"
    assert _extract_field(obj, "missing", "fallback") == "fallback"
    assert _extract_field({"k": 42}, "k") == 42
    assert _extract_field("not-a-dict", "k", "d") == "d"


def test_voice_resolver_cache_ttl_lru_and_invalidation(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("galgame2voice.services.voice_resolver.time.monotonic", lambda: now[0])

    resolver = VoiceProfileResolver(ttl_seconds=10.0, negative_ttl_seconds=2.0, max_entries=2)
    calls = {"fetch": 0}

    async def fake_fetch(db_path, profile_id, character_name):
        calls["fetch"] += 1
        if character_name == "missing":
            return None
        return {"id": profile_id, "name": character_name or "Default"}

    async def fake_pkg(db_path, raw):
        return None

    monkeypatch.setattr(resolver, "_fetch_raw_profile", fake_fetch)
    monkeypatch.setattr(resolver, "_package_for_profile", fake_pkg)
    monkeypatch.setattr("galgame2voice.services.voice_resolver.resolve_weight_file_path", lambda p: p)
    monkeypatch.setattr("galgame2voice.services.voice_resolver.resolve_explicit_audio_path", lambda p, pkg: None)

    async def run():
        # Cache hit within TTL
        c1 = await resolver.resolve_context(db_path="db1.sqlite", profile_id=1, character_name="A")
        c2 = await resolver.resolve_context(db_path="db1.sqlite", profile_id=1, character_name="A")
        assert c1 is c2
        assert calls["fetch"] == 1

        # Negative cache expires after negative_ttl_seconds (2s)
        n1 = await resolver.resolve_context(db_path="db1.sqlite", profile_id=2, character_name="missing")
        assert n1 is None
        assert calls["fetch"] == 2
        now[0] += 1.0
        await resolver.resolve_context(db_path="db1.sqlite", profile_id=2, character_name="missing")
        assert calls["fetch"] == 2
        now[0] += 2.0
        await resolver.resolve_context(db_path="db1.sqlite", profile_id=2, character_name="missing")
        assert calls["fetch"] == 3

        # LRU eviction when max_entries=2
        await resolver.resolve_context(db_path="db1.sqlite", profile_id=3, character_name="B")
        assert len(resolver._cache) == 2

        # Scoped invalidation only clears matching db_path
        resolver.invalidate(db_path="other.sqlite")
        assert len(resolver._cache) == 2
        resolver.invalidate(db_path="db1.sqlite")
        assert len(resolver._cache) == 0

    asyncio.run(run())


def test_voice_resolver_errors_and_generation_retry(monkeypatch):
    resolver = VoiceProfileResolver()

    async def raise_ambiguous(db_path, profile_id, character_name):
        raise AmbiguousProfileName("dup")

    monkeypatch.setattr(resolver, "_fetch_raw_profile", raise_ambiguous)
    with pytest.raises(AmbiguousProfileName):
        asyncio.run(resolver.resolve_context(db_path="db.sqlite", character_name="Dup"))

    async def raise_boom(db_path, profile_id, character_name):
        raise RuntimeError("db locked")

    monkeypatch.setattr(resolver, "_fetch_raw_profile", raise_boom)
    with pytest.raises(VoiceContextUnavailableError):
        asyncio.run(resolver.resolve_context(db_path="db.sqlite", character_name="Any"))

    # Generation changes on every fetch -> VoiceContextChangedError after 3 attempts
    async def mutating_fetch(db_path, profile_id, character_name):
        resolver.invalidate(db_path="db.sqlite")
        return None

    monkeypatch.setattr(resolver, "_fetch_raw_profile", mutating_fetch)
    with pytest.raises(VoiceContextChangedError):
        asyncio.run(resolver.resolve_context(db_path="db.sqlite", character_name="Any"))


def test_get_voice_resolver_singleton():
    assert get_voice_resolver() is get_voice_resolver()
