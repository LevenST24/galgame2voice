"""
TTS Stream Pipeline for Galgame2Voice.
Encapsulates priority synthesis scheduling, profile options routing,
single-flight deduplication, and error isolation.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from galgame2voice.config import get_settings
from galgame2voice.services.tts_options import resolve_default_text_split_method
from galgame2voice.services.tts_service import TtsService
from galgame2voice.utils.audio_spec import describe_silent_audio_error
from galgame2voice.utils.japanese_phonetics import has_vocal_text, normalize_chinese_for_tts, normalize_japanese_for_tts
from galgame2voice.utils.logger import sanitize_error_detail
from galgame2voice.services.gpt_sovits_client import SWITCH_TIMEOUT, TTS_TIMEOUT, describe_tts_synthesis_error
from galgame2voice.utils.async_tasks import cancel_and_drain
from galgame2voice.utils.profiler import ChatTurnProfiler

logger = logging.getLogger("galgame2voice.services.chat_pipelines.tts_pipeline")

# Two model-weight switches, inference, and a minute for queue/IO overhead.
# The same bound is advertised over HTTP; it is an end-to-end sentence budget.
_SWITCH_READ_TIMEOUT = SWITCH_TIMEOUT.read if SWITCH_TIMEOUT.read is not None else 120.0
_TTS_READ_TIMEOUT = TTS_TIMEOUT.read if TTS_TIMEOUT.read is not None else 300.0
TTS_JOB_TIMEOUT_SECONDS = 2 * _SWITCH_READ_TIMEOUT + _TTS_READ_TIMEOUT + 60.0


def _get_profile_attr(profile: Any, key: str, default: Any = None) -> Any:
    """Safely retrieves a key or attribute from a voice profile dict or model."""
    if isinstance(profile, dict):
        return profile.get(key, default)
    return getattr(profile, key, default)


class _EarlyVoice:
    """The lead line's synthesis, started while the model is still writing the rest of that line."""

    def __init__(self, sentence: str, options: dict[str, Any], task: asyncio.Task, outcome: dict[str, Any]) -> None:
        self.sentence = sentence
        self.options = options
        self.task = task
        self.outcome = outcome
        self.started_at = time.perf_counter()
        self.finished_at: float | None = None
        task.add_done_callback(self._on_done)

    def _on_done(self, task: asyncio.Task) -> None:
        self.finished_at = time.perf_counter()
        if not task.cancelled():
            task.exception()  # The line may be dropped without anyone awaiting this task.


class TtsStreamPipeline:
    """
    Manages audio synthesis for sentence chunks produced by the chat parser.
    """

    def __init__(self, tts_service: TtsService, generation_id: str) -> None:
        self.tts_service = tts_service
        self.generation_id = generation_id
        # Silent lines (“……”, stage cues) never reach the engine, so the
        # reply's first voiced line may not be chunk 0; it is still on stage.
        self._lead_line_prepared = False
        self._early: _EarlyVoice | None = None

    @staticmethod
    def normalize_vocal_sentence(sentence: str | None, *, chinese: bool = False) -> str | None:
        """Normalizes a sentence once and returns it if speakable, otherwise None."""
        if not sentence or not sentence.strip():
            return None
        cleaned = normalize_chinese_for_tts(sentence) if chinese else normalize_japanese_for_tts(sentence)
        return cleaned if has_vocal_text(cleaned) else None

    @staticmethod
    def is_vocal_sentence(sentence: str | None) -> bool:
        """Determines if a sentence contains speakable phonetic content."""
        return TtsStreamPipeline.normalize_vocal_sentence(sentence) is not None

    def reset_lead_line(self) -> None:
        """Resets lead-line priority tracking when an obsolete draft generation is replaced."""
        self._lead_line_prepared = False
        self.drop_early_voice()

    def start_early_voice(self, sentence: str, chunk_index: int, options: dict[str, Any]) -> None:
        """Starts one line's synthesis now; synthesize_chunk takes it over if the line stays the same."""
        if self._early is not None or get_settings().privacy_mode:
            # In privacy mode a file nobody takes over would have no owner to delete it.
            return
        outcome: dict[str, Any] = {}
        task = asyncio.create_task(self.tts_service.synthesize_to_file(
            sentence,
            options={**options, "_cache_outcome": outcome},
            filename_prefix=f"chunk_{chunk_index}",
        ))
        self._early = _EarlyVoice(sentence, options, task, outcome)

    def _take_early_voice(self, sentence: str, options: dict[str, Any]) -> _EarlyVoice | None:
        early = self._early
        if early is None:
            return None
        if early.sentence != sentence or early.options != options:
            self.drop_early_voice()
            return None
        self._early = None
        return early

    def drop_early_voice(self) -> asyncio.Task | None:
        """Cancels an early synthesis that no line will use; returns its task so a caller can wait for it."""
        early, self._early = self._early, None
        if early is None:
            return None
        early.task.cancel()
        return early.task

    def prepare_chunk_options(
        self,
        base_options: dict[str, Any] | None,
        active_profile: Any | None,
        chunk_index: int,
        sentence: str,
        *,
        normalized_text: str | None = None,
        is_lead_line: bool | None = None,
    ) -> dict[str, Any]:
        """Prepares options dictionary for a specific sentence chunk."""
        opts = dict(base_options) if base_options else {}
        if active_profile:
            prof_id = _get_profile_attr(active_profile, "id")
            if prof_id is not None:
                opts.setdefault("voice_profile_id", prof_id)

            char_name = _get_profile_attr(active_profile, "name")
            if char_name:
                opts.setdefault("character_name", char_name)

            # The turn's profile may predate an edit. The TTS resolver supplies
            # reference, transcript, languages and weights from one snapshot.

        if normalized_text is None:
            cached = opts.get("_normalized_text")
            if isinstance(cached, str) and (
                "_normalized_source_text" not in opts or opts["_normalized_source_text"] == sentence
            ):
                normalized_text = cached

        has_explicit_split = any(
            isinstance(opts.get(k), str) and opts[k].strip()
            for k in ("text_split_method", "cut_option", "how_to_cut")
        )
        if has_explicit_split:
            opts["text_split_method"] = resolve_default_text_split_method(None, opts)
            if normalized_text is not None:
                opts["_normalized_text"] = normalized_text
                opts["_normalized_source_text"] = sentence
        else:
            if normalized_text is None:
                normalized_text = normalize_japanese_for_tts(sentence)
            clean = normalized_text.strip()
            opts["_normalized_text"] = clean
            opts["_normalized_source_text"] = sentence
            opts["text_split_method"] = "cut0" if len(clean) <= 80 else "cut2"

        opts["_generation_id"] = self.generation_id
        if is_lead_line is None:
            effective_lead = chunk_index == 0 or not self._lead_line_prepared
        else:
            effective_lead = bool(is_lead_line)
        self._lead_line_prepared = True
        opts["_priority"] = 0 if effective_lead else 1
        return opts

    async def synthesize_chunk(
        self,
        sentence: str,
        chunk_index: int,
        options: dict[str, Any],
        profiler: ChatTurnProfiler | None = None,
        *,
        enqueued_at: float | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """
        Synthesizes a single vocal sentence chunk.
        Returns:
            (chunk_data, None) on success
            (None, error_str) on failure
        """
        t_dispatch = time.perf_counter()
        early = self._take_early_voice(sentence, options)
        if profiler:
            profiler.record_tts_dispatch(chunk_index)
            options["profiler"] = profiler

        cache_outcome: dict[str, Any] = early.outcome if early else {}
        try:
            synthesis = early.task if early else asyncio.create_task(self.tts_service.synthesize_to_file(
                sentence,
                options={**options, "_cache_outcome": cache_outcome},
                filename_prefix=f"chunk_{chunk_index}",
            ))
            try:
                done, _ = await asyncio.wait({synthesis}, timeout=TTS_JOB_TIMEOUT_SECONDS)
                if synthesis not in done:
                    raise asyncio.TimeoutError()
                audio_url, local_path, _ = synthesis.result()
            finally:
                await cancel_and_drain((synthesis,))
            t_done = (early.finished_at if early else None) or time.perf_counter()
            is_cached = cache_outcome.get("cached") is True
            raw_synth_start = cache_outcome.get("synth_started_at")
            t_requested = early.started_at if early else t_dispatch
            t_synth_start = (
                float(raw_synth_start)
                if isinstance(raw_synth_start, (int, float)) and raw_synth_start >= t_requested
                else t_requested
            )
            queue_wait_ms = (
                max(0.0, (t_synth_start - enqueued_at) * 1000.0)
                if enqueued_at is not None
                else max(0.0, (t_synth_start - t_dispatch) * 1000.0)
            )
            synth_ms = max(0.0, (t_done - t_synth_start) * 1000.0)
            if profiler:
                profiler.record_tts_inference(
                    chunk_index,
                    cached=is_cached,
                    queue_wait_ms=queue_wait_ms,
                    synth_ms=synth_ms,
                )
                profiler.record_first_audio()

            chunk_data = {
                "index": chunk_index,
                "audio_url": audio_url,
                "sentence": sentence,
                "local_path": str(local_path),
                "is_cached": is_cached,
            }
            return chunk_data, None
        except asyncio.CancelledError:
            logger.info("TTS synthesis cancelled for chunk %d (generation %s)", chunk_index, self.generation_id)
            raise
        except asyncio.TimeoutError:
            logger.warning("Voice job exceeded its budget (chunk %d, generation %s).", chunk_index, self.generation_id)
            return None, "本句等待语音超时，文字已保留；请检查语音引擎，稍后可在「对话记录」里重新生成。"
        except Exception as exc:
            logger.warning(
                "Failed to synthesize audio chunk %d (%d chars): %s",
                chunk_index, len(sentence), exc,
            )
            client_base_url = getattr(getattr(self.tts_service, "client", None), "base_url", None)
            guidance = describe_silent_audio_error(exc, base_url=client_base_url) or describe_tts_synthesis_error(exc)
            if guidance:
                return None, guidance
            safe_err = sanitize_error_detail(str(exc)[:200])
            return None, safe_err or "TTS synthesis failed"
