"""
Stream run state, SSE keep-alive frame, and pure turn-choice helpers
extracted from ``stream_finalizer.py``.
"""

from __future__ import annotations

import asyncio
from typing import Any, Mapping

from galgame2voice.utils.profiler import ChatTurnProfiler

from .line_scanner import strip_speaker_label
from .line_validation import shown_text
from .llm_pipeline import LlmStreamPipeline
from .reply_contract import extract_reply_choices, normalize_reply_choices
from .text_pipeline import TextSegmentationPipeline
from .tts_pipeline import TtsStreamPipeline

__all__ = [
    "SseKeepAlive",
    "_StreamRun",
    "effective_partial_text",
    "hold_kept_reply_affection",
    "resolve_turn_choices",
    "stopped_reply_complete",
]


class SseKeepAlive(dict):
    """W3C Server-Sent Events keep-alive comment frame (: keep-alive\n\n)."""

    def __init__(self) -> None:
        super().__init__({"event": ":keep-alive", "data": {}, "comment": ": keep-alive\n\n"})

    def __str__(self) -> str:
        return ": keep-alive\n\n"

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, str) and other == ": keep-alive\n\n":
            return True
        return super().__eq__(other)


class _StreamRun:
    """Holds per-stream runtime state, pipelines, task handles, and telemetry."""

    def __init__(
        self,
        *,
        t_start: float,
        session_id: str,
        stream_gen_id: str,
        text_pipe: TextSegmentationPipeline,
        tts_pipe: TtsStreamPipeline,
        llm_pipe: LlmStreamPipeline,
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        self.t_start: float = t_start
        self.session_id: str = session_id
        self.stream_gen_id: str = stream_gen_id
        self.cancel_event: asyncio.Event | None = cancel_event
        self.shutdown_event = asyncio.Event()

        self.text_pipe: TextSegmentationPipeline = text_pipe
        self.parser = text_pipe.parser
        self.tts_pipe: TtsStreamPipeline = tts_pipe
        self.llm_pipe: LlmStreamPipeline = llm_pipe

        self.tts_queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        self.event_queue: asyncio.Queue = asyncio.Queue(maxsize=200)

        self.producer_task: asyncio.Task | None = None
        self.worker_task: asyncio.Task | None = None
        self.cancel_monitor: asyncio.Task | None = None
        self.cancel_requested: set[asyncio.Task] = set()

        self.final_result: dict[str, Any] = {}
        self.audio_chunks: list[dict[str, Any]] = []
        self.lines: list[dict[str, Any]] = []
        self.initial_pose: str | None = None
        self.current_pose: str | None = None
        self.current_scene: str | None = None
        self.move_added: bool = False
        self.pose_changes: int = 0
        self.pose_left: str | None = None
        self.motion_used: bool = False
        self.announced_lines: list[dict[str, Any]] = []
        # reply_generation of the lines in self.lines. An unmatched </think> bumps the parser
        # ahead of this; a later real reply then replaces these lines.
        self.line_generation: int = 0
        self.obsolete_before: int = 0
        self.fallback_speaker_checked_gen: int = -1
        self.line_audio_states: dict[int, dict[str, Any]] = {}
        self.line_audio_lock = asyncio.Lock()
        self.next_line_audio_index: int = 0
        self.chunk_counter: int = 0
        self.chunk_line_map: dict[int, int | None] = {}
        self.chunk_results: dict[int, dict[str, Any]] = {}
        self.lead_voice_queued: bool = False
        self.persisted_lines: list[dict[str, Any]] | None = None
        self.profiler: ChatTurnProfiler = ChatTurnProfiler(turn_id=str(session_id))

        self.ttft_ms: float = 0.0
        # What the provider says the reply took: prompt, completion and cached tokens.
        self.usage: dict[str, int] = {}
        self.last_progress_at: float = float("-inf")
        self.tts_first_chunk_ms: float = 0.0
        self.tts_cached_chunks: int = 0
        self.tts_generated_chunks: int = 0
        self.error_seen: bool = False
        self.truncation_error: BaseException | None = None
        # The model finished the reply text; only its voice may still be pending.
        self.reply_complete: bool = False
        # A cut-short reply's error, sent once the voice of the lines already shown is settled.
        self.held_error: dict[str, Any] | None = None


def effective_partial_text(
    run: _StreamRun,
    *,
    character_name: str | None = None,
) -> tuple[str, str]:
    """Resolves the best available partial (chinese, japanese) reply text for early exit or teardown."""
    final_result = getattr(run, "final_result", None) or {}
    parser = getattr(run, "parser", None)
    partial_ch = str(final_result.get("chinese") or getattr(parser, "chinese_extracted", "") or "")
    partial_ja = str(final_result.get("japanese") or getattr(parser, "japanese_extracted", "") or "")
    if (
        not (partial_ch or "").strip()
        and not (partial_ja or "").strip()
        and getattr(parser, "reply_generation", 0) != getattr(run, "line_generation", 0)
    ):
        kept = getattr(run, "announced_lines", None) or getattr(run, "lines", None) or ()
        if kept:
            partial_ch = "".join(shown_text(line.get("zh") or "", line.get("act")) for line in kept)
            partial_ja = "".join(line.get("ja") or "" for line in kept)
    elif (
        (partial_ch or partial_ja)
        and getattr(getattr(parser, "line_scanner", None), "format", None) != "lines"
        and not getattr(run, "lines", None)
        and not final_result.get("chinese")
        and not final_result.get("japanese")
    ):
        partial_ch, partial_ja = strip_speaker_label(
            partial_ch, partial_ja, character_name,
        )
    return partial_ch, partial_ja


def stopped_reply_complete(run: _StreamRun) -> bool:
    """True when a stop came while only the voice was pending, not mid-text or after an error."""
    return bool(
        getattr(run, "reply_complete", False)
        and not getattr(run, "error_seen", False)
        and getattr(run, "truncation_error", None) is None
    )


def resolve_turn_choices(
    parser: Any,
    *,
    story_event: Mapping[str, Any] | None,
    has_meaningful_content: bool,
    truncated: bool,
) -> list[str]:
    """Resolves optional player branch choices for a completed turn.

    Creator-authored story-event choices (>= 2 items) take precedence over optional
    LLM-emitted top-level ``choices`` extracted from the raw reply buffer.
    """
    if not has_meaningful_content or truncated:
        return []
    if isinstance(story_event, Mapping):
        story_choices = normalize_reply_choices(story_event.get("choices"))
        if len(story_choices) >= 2:
            return story_choices
    raw_buffer = getattr(parser, "buffer", "")
    if isinstance(raw_buffer, str) and raw_buffer:
        return extract_reply_choices(raw_buffer)
    return []


def hold_kept_reply_affection(coordinator: Any, policy: Mapping[str, Any]) -> None:
    """Leaves a just-kept finished reply's affection for the shielded teardown to settle once."""
    if policy.get("settle_affection") and coordinator.persisted_assistant:
        coordinator.affection.hold_kept_reply(policy["content_chinese"], policy["content_japanese"])
