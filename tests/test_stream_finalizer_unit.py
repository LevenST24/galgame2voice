"""Fast, deterministic unit tests for galgame2voice.services.chat_pipelines.stream_finalizer."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from galgame2voice.services.chat_pipelines import stream_finalizer as sf


def _make_run(
    *,
    chinese: str = "",
    japanese: str = "",
    emotion: str = "neutral",
    buffer: str = "",
    scanner_format: str = "json",
    reply_generation: int = 0,
    line_generation: int = 0,
    cancel_set: bool = False,
) -> SimpleNamespace:
    cancel_event = asyncio.Event()
    if cancel_set:
        cancel_event.set()
    parser = SimpleNamespace(
        chinese_extracted=chinese,
        japanese_extracted=japanese,
        emotion_extracted=emotion,
        buffer=buffer,
        reply_generation=reply_generation,
        lines_truncated=False,
        line_scanner=SimpleNamespace(format=scanner_format),
    )
    profiler = SimpleNamespace(
        first_tts_queue_wait_ms=0.0,
        first_tts_synth_ms=0.0,
        first_tts_cached=False,
        to_dict=lambda: {"turn": "ok"},
        print_waterfall=MagicMock(),
    )
    return SimpleNamespace(
        t_start=0.0,
        session_id="sess-1",
        stream_gen_id="gen-1",
        cancel_event=cancel_event,
        shutdown_event=asyncio.Event(),
        parser=parser,
        producer_task=None,
        worker_task=None,
        cancel_monitor=None,
        cancel_requested=set(),
        final_result={},
        audio_chunks=[],
        lines=[],
        announced_lines=[],
        line_generation=line_generation,
        line_audio_states={},
        persisted_lines=None,
        profiler=profiler,
        ttft_ms=12.0,
        tts_first_chunk_ms=0.0,
        tts_cached_chunks=0,
        tts_generated_chunks=0,
        error_seen=False,
        truncation_error=None,
        reply_complete=False,
        held_error=None,
    )


def _make_coordinator(
    *,
    persisted_assistant: bool = False,
    user_msg: object | None = object(),
    story_event: dict | None = None,
) -> SimpleNamespace:
    turn_store = SimpleNamespace(
        save_partial=AsyncMock(),
        save_full=AsyncMock(),
        withdraw_user_message=AsyncMock(),
    )
    affection = SimpleNamespace(
        held_reply=None,
        hold_kept_reply=MagicMock(),
        settle=AsyncMock(return_value=({"level": 1}, "happy")),
        fallback=MagicMock(return_value={"level": 1}),
        settle_held_reply=AsyncMock(),
    )
    metrics_collector = SimpleNamespace(record_chat_turn=AsyncMock(return_value={"ok": True}))
    coord = SimpleNamespace(
        session_id="sess-1",
        actual_provider_id="prov-1",
        model_name="model-1",
        messages=[],
        persisted_assistant=persisted_assistant,
        persisted_message_id=42,
        user_msg=user_msg,
        story_event=story_event,
        ai_adaptive_voice=False,
        adapter=SimpleNamespace(last_finish_reason="stop"),
        turn_store=turn_store,
        affection=affection,
        metrics_collector=metrics_collector,
        _concat_audio_chunks=AsyncMock(return_value="/audio/total.wav"),
        _clean_audio_chunks=MagicMock(return_value=[{"idx": 0}]),
        _build_final_tts_params=MagicMock(return_value={"speed": 1.0}),
    )
    coord._effective_partial_text = lambda r: sf.effective_partial_text(r)
    coord._stopped_reply_complete = lambda r: sf.stopped_reply_complete(r)
    coord._hold_kept_reply_affection = lambda p: sf.hold_kept_reply_affection(coord, p)
    coord._resolve_turn_choices = lambda p, **kw: sf.resolve_turn_choices(
        p, story_event=coord.story_event, **kw
    )
    coord._finish_teardown = lambda r: sf.finish_teardown(coord, r)
    coord._settle_unsaved_turn = lambda r: sf.settle_unsaved_turn(coord, r)
    return coord


# ---------------------------------------------------------------------------
# SseKeepAlive & pure helpers
# ---------------------------------------------------------------------------


def test_sse_keep_alive_str_and_equality() -> None:
    ka = sf.SseKeepAlive()
    assert str(ka) == ": keep-alive\n\n"
    assert ka == ": keep-alive\n\n"
    assert ka != "other"
    assert ka["event"] == ":keep-alive"


def test_effective_partial_text_fallbacks() -> None:
    # 1. Uses kept lines when parser bumped reply_generation past line_generation
    run = _make_run(reply_generation=2, line_generation=1)
    run.announced_lines = [{"zh": "你好", "ja": "こんにちは"}]
    assert sf.effective_partial_text(run) == ("你好", "こんにちは")

    # 2. Strips speaker label for non-lines format when no run.lines and no final_result
    run2 = _make_run(chinese="Alice: 你好", japanese="Alice: こんにちは", scanner_format="json")
    assert sf.effective_partial_text(run2, character_name="Alice") == ("你好", "こんにちは")

    # 3. final_result takes precedence
    run3 = _make_run(chinese="ignored", japanese="ignored")
    run3.final_result = {"chinese": "最终", "japanese": "さいしゅう"}
    assert sf.effective_partial_text(run3) == ("最终", "さいしゅう")


def test_stopped_reply_complete() -> None:
    run = _make_run()
    assert sf.stopped_reply_complete(run) is False
    run.reply_complete = True
    assert sf.stopped_reply_complete(run) is True
    run.error_seen = True
    assert sf.stopped_reply_complete(run) is False
    run.error_seen = False
    run.truncation_error = RuntimeError("cut")
    assert sf.stopped_reply_complete(run) is False


def test_resolve_turn_choices_precedence_and_guards() -> None:
    parser = SimpleNamespace(buffer='{"choices": ["A", "B"]}')
    assert sf.resolve_turn_choices(parser, story_event=None, has_meaningful_content=False, truncated=False) == []
    assert sf.resolve_turn_choices(parser, story_event=None, has_meaningful_content=True, truncated=True) == []

    # Story event >= 2 choices wins over parser buffer
    choices = sf.resolve_turn_choices(
        parser,
        story_event={"choices": ["X", "Y"]},
        has_meaningful_content=True,
        truncated=False,
    )
    assert choices == ["X", "Y"]

    # Story event with < 2 choices falls back to parser buffer
    choices2 = sf.resolve_turn_choices(
        parser,
        story_event={"choices": ["OnlyOne"]},
        has_meaningful_content=True,
        truncated=False,
    )
    assert choices2 == ["A", "B"]


def test_hold_kept_reply_affection() -> None:
    coord = _make_coordinator(persisted_assistant=True)
    sf.hold_kept_reply_affection(
        coord,
        {"settle_affection": True, "content_chinese": "中", "content_japanese": "日"},
    )
    coord.affection.hold_kept_reply.assert_called_once_with("中", "日")

    coord2 = _make_coordinator(persisted_assistant=False)
    sf.hold_kept_reply_affection(
        coord2,
        {"settle_affection": True, "content_chinese": "中", "content_japanese": "日"},
    )
    coord2.affection.hold_kept_reply.assert_not_called()


# ---------------------------------------------------------------------------
# Async finalizers & teardown
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_finalize_early_exit_persists_partial_and_emits_done() -> None:
    coord = _make_coordinator()
    run = _make_run(chinese="半句", japanese="はんく", cancel_set=True)
    run.reply_complete = True

    events = [ev async for ev in sf.finalize_early_exit(coord, run, error_seen=False)]
    assert len(events) == 1
    assert events[0]["event"] == "done"
    assert events[0]["data"]["truncated"] is False
    coord.turn_store.save_partial.assert_awaited_once()


@pytest.mark.asyncio
async def test_finalize_success_empty_reply_aborts_and_withdraws() -> None:
    coord = _make_coordinator()
    run = _make_run(chinese="", japanese="")

    events = [ev async for ev in sf.finalize_success(coord, run)]
    assert len(events) == 1
    assert events[0]["event"] == "error"
    assert run.error_seen is True
    coord.turn_store.withdraw_user_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_finalize_success_normal_turn_persists_and_emits_done() -> None:
    coord = _make_coordinator(story_event={"id": "ev1", "choices": ["Go", "Stay"]})
    run = _make_run(chinese="你好", japanese="こんにちは", emotion="happy")

    events = [ev async for ev in sf.finalize_success(coord, run)]
    assert len(events) == 1
    ev = events[0]
    assert ev["event"] == "done"
    assert ev["data"]["choices"] == ["Go", "Stay"]
    coord.turn_store.save_full.assert_awaited_once()
    coord.affection.settle.assert_awaited_once()


@pytest.mark.asyncio
async def test_settle_unsaved_turn_and_teardown(monkeypatch: pytest.MonkeyPatch) -> None:
    coord = _make_coordinator(persisted_assistant=False, user_msg=object())
    run = _make_run(chinese="", japanese="")
    coord.affection.held_reply = ("中", "日")

    reap_mock = AsyncMock()
    monkeypatch.setattr(sf, "reap_pipeline_tasks", reap_mock)

    await sf.teardown_stream(coord, run)
    reap_mock.assert_awaited_once_with(run)
    coord.turn_store.withdraw_user_message.assert_awaited_once()
    coord.affection.settle_held_reply.assert_awaited_once_with("neutral")
    run.profiler.print_waterfall.assert_called_once()
