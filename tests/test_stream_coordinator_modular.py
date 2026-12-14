"""Regression tests for modularized stream_coordinator / stream_finalizer / stream_workers."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

from galgame2voice.services.chat_pipelines import (
    stream_coordinator,
    stream_finalizer,
    stream_workers,
)
from galgame2voice.services.chat_pipelines.stream_coordinator import (
    REPLY_PROGRESS_MIN_INTERVAL_SECONDS,
    SseKeepAlive,
    StreamCoordinator,
    _StreamRun,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
PIPELINES_DIR = REPO_ROOT / "galgame2voice" / "services" / "chat_pipelines"


def _collect_import_targets(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                targets.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if base:
                targets.add(base)
            for alias in node.names:
                targets.add(f"{base}.{alias.name}" if base else alias.name)
    return targets


def test_stream_coordinator_line_count_under_budget():
    lines = (PIPELINES_DIR / "stream_coordinator.py").read_text(encoding="utf-8").splitlines()
    assert len(lines) <= 700, f"stream_coordinator.py is {len(lines)} lines (budget <= 700)"


def test_stream_modules_have_zero_circular_imports():
    finalizer_imports = _collect_import_targets(PIPELINES_DIR / "stream_finalizer.py")
    workers_imports = _collect_import_targets(PIPELINES_DIR / "stream_workers.py")

    assert not any("stream_coordinator" in mod for mod in finalizer_imports), finalizer_imports
    assert not any("stream_workers" in mod for mod in finalizer_imports), finalizer_imports
    assert not any("stream_coordinator" in mod for mod in workers_imports), workers_imports


def test_stream_coordinator_reexports_and_keepalive_compat():
    assert SseKeepAlive is stream_finalizer.SseKeepAlive
    assert _StreamRun is stream_finalizer._StreamRun
    assert REPLY_PROGRESS_MIN_INTERVAL_SECONDS == stream_workers.REPLY_PROGRESS_MIN_INTERVAL_SECONDS
    assert stream_coordinator.SseKeepAlive is SseKeepAlive
    assert stream_coordinator._StreamRun is _StreamRun

    frame = SseKeepAlive()
    assert str(frame) == ": keep-alive\n\n"
    assert frame == ": keep-alive\n\n"
    assert frame["event"] == ":keep-alive"
    assert frame["comment"] == ": keep-alive\n\n"


def test_effective_partial_text_and_stopped_reply_complete():
    run_announced = SimpleNamespace(
        final_result={},
        parser=SimpleNamespace(
            chinese_extracted="",
            japanese_extracted="",
            reply_generation=2,
            line_scanner=SimpleNamespace(format="lines"),
        ),
        line_generation=1,
        announced_lines=[{"zh": "你好", "ja": "こんにちは"}, {"zh": "世界", "ja": "世界"}],
        lines=[],
        reply_complete=True,
        error_seen=False,
        truncation_error=None,
    )
    assert stream_finalizer.effective_partial_text(run_announced) == ("你好世界", "こんにちは世界")
    assert stream_finalizer.stopped_reply_complete(run_announced) is True

    run_errored = SimpleNamespace(reply_complete=True, error_seen=True, truncation_error=None)
    assert stream_finalizer.stopped_reply_complete(run_errored) is False
    run_truncated = SimpleNamespace(reply_complete=True, error_seen=False, truncation_error=RuntimeError("cut"))
    assert stream_finalizer.stopped_reply_complete(run_truncated) is False

    coord = StreamCoordinator.__new__(StreamCoordinator)
    coord.character_name = "Alice"
    assert coord._effective_partial_text(run_announced) == ("你好世界", "こんにちは世界")
    assert StreamCoordinator._stopped_reply_complete(run_announced) is True


def test_resolve_turn_choices_precedence_and_guards():
    parser = SimpleNamespace(buffer='{"lines": [], "choices": ["LLM A", "LLM B"]}')

    # Creator story event choices take precedence when >= 2 valid choices exist.
    story_choices = stream_finalizer.resolve_turn_choices(
        parser,
        story_event={"id": "evt_1", "choices": ["Story 1", "Story 2"]},
        has_meaningful_content=True,
        truncated=False,
    )
    assert story_choices == ["Story 1", "Story 2"]

    # Falls back to LLM buffer choices when story_event has < 2 choices.
    llm_choices = stream_finalizer.resolve_turn_choices(
        parser,
        story_event={"id": "evt_1", "choices": ["Only one"]},
        has_meaningful_content=True,
        truncated=False,
    )
    assert llm_choices == ["LLM A", "LLM B"]

    # Truncated or empty turns never emit choices.
    assert stream_finalizer.resolve_turn_choices(
        parser, story_event={"choices": ["A", "B"]}, has_meaningful_content=True, truncated=True,
    ) == []
    assert stream_finalizer.resolve_turn_choices(
        parser, story_event={"choices": ["A", "B"]}, has_meaningful_content=False, truncated=False,
    ) == []


def test_settle_chunk_updates_line_audio_state():
    run = SimpleNamespace(
        chunk_results={0: {"settled": False, "chunk": None, "error": None, "generation": 0}},
        chunk_line_map={0: 0},
        line_audio_states={0: {"index": 0, "pending": 1, "sealed": True, "emitted": False, "chunks": [], "errors": []}},
    )
    line_idx = stream_workers.settle_chunk(
        run,
        0,
        chunk={"audio_url": "/audio/c0.wav", "sentence": "こんにちは"},
    )
    assert line_idx == 0
    assert run.chunk_results[0]["settled"] is True
    assert run.line_audio_states[0]["pending"] == 0
    assert run.line_audio_states[0]["chunks"] == [
        {"index": 0, "line": 0, "audio_url": "/audio/c0.wav", "sentence": "こんにちは"}
    ]
