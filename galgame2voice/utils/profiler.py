"""
Performance & Latency Profiler for Galgame2Voice.
Provides ASCII waterfall charts tracking TTFT, first sentence splitting,
TTS dispatch, TTS synthesis, and TTFA (Time To First Audio).
"""

from __future__ import annotations

import os
import time
from typing import Any


def is_profiling_enabled() -> bool:
    """Returns True if profiling mode is activated via env var or CLI flag."""
    val = os.environ.get("GALGAME2VOICE_PROFILE", "").strip().lower()
    return val in ("1", "true", "yes", "on")


class ChatTurnProfiler:
    """
    Tracks and visualizes latency checkpoints for a single chat turn (T0 ~ T7).
    T0: Request received
    T1: LLM first token (TTFT)
    T2: First sentence segmented
    T3: TTS scheduler dispatch
    T4: Upstream TTS engine first audio chunk arrived
    T5: Application first audio chunk yielded (TTFA)
    T6: Frontend delivery over SSE
    T7: Audio playback started
    """

    def __init__(self, turn_id: str | None = None, enabled: bool | None = None) -> None:
        self.turn_id = turn_id or str(int(time.time() * 1000) % 10000)
        self.enabled = is_profiling_enabled() if enabled is None else enabled
        self.t_start = time.perf_counter()

        self.t_thinking: float | None = None
        self.reasoning_effort: str | None = None
        self.t_llm_first_token: float | None = None
        self.t_first_sentence: float | None = None
        self.t_tts_dispatch: float | None = None
        self.t_upstream_first_byte: float | None = None
        self.t_tts_inference_done: float | None = None
        self.t_first_audio: float | None = None
        self.t_frontend_delivered: float | None = None
        self.t_playback_started: float | None = None

        self.cache_hits: list[int] = []
        self.cache_misses: list[int] = []
        self.chunk_count: int = 0
        self.first_tts_queue_wait_ms: float | None = None
        self.first_tts_synth_ms: float | None = None
        self.first_tts_cached: bool | None = None

    def record_thinking(self) -> None:
        if self.t_thinking is None:
            self.t_thinking = time.perf_counter()

    def _thinking_ms(self) -> float | None:
        """How long the model thought before the first reply text; None when it did not think first."""
        if self.t_thinking is None or self.t_llm_first_token is None or self.t_thinking > self.t_llm_first_token:
            return None
        return (self.t_llm_first_token - self.t_thinking) * 1000.0

    def record_llm_first_token(self) -> None:
        if self.t_llm_first_token is None:
            self.t_llm_first_token = time.perf_counter()

    def record_first_sentence(self) -> None:
        if self.t_first_sentence is None:
            self.t_first_sentence = time.perf_counter()

    def record_tts_dispatch(self, chunk_index: int = 0) -> None:
        if self.t_tts_dispatch is None:
            self.t_tts_dispatch = time.perf_counter()

    def record_upstream_first_byte(self) -> None:
        if self.t_upstream_first_byte is None:
            self.t_upstream_first_byte = time.perf_counter()

    def record_first_tts_timings(
        self,
        *,
        queue_wait_ms: float | None = None,
        synth_ms: float | None = None,
        cached: bool | None = None,
    ) -> None:
        """Records queue wait, synthesis/cache duration, and cache status for the first voiced chunk once."""
        if self.first_tts_queue_wait_ms is None and queue_wait_ms is not None:
            self.first_tts_queue_wait_ms = max(0.0, float(queue_wait_ms))
        if self.first_tts_synth_ms is None and synth_ms is not None:
            self.first_tts_synth_ms = max(0.0, float(synth_ms))
        if self.first_tts_cached is None and cached is not None:
            self.first_tts_cached = bool(cached)

    def record_tts_inference(
        self,
        chunk_index: int = 0,
        cached: bool = False,
        *,
        queue_wait_ms: float | None = None,
        synth_ms: float | None = None,
    ) -> None:
        now = time.perf_counter()
        is_first = self.t_tts_inference_done is None
        if is_first:
            self.t_tts_inference_done = now
            resolved_synth_ms = synth_ms
            if resolved_synth_ms is None and self.t_tts_dispatch is not None:
                resolved_synth_ms = max(0.0, (now - self.t_tts_dispatch) * 1000.0)
            self.record_first_tts_timings(
                queue_wait_ms=queue_wait_ms,
                synth_ms=resolved_synth_ms,
                cached=bool(cached),
            )
        if cached:
            self.cache_hits.append(chunk_index)
        else:
            self.cache_misses.append(chunk_index)
        self.chunk_count += 1

    def record_first_audio(self) -> None:
        if self.t_first_audio is None:
            self.t_first_audio = time.perf_counter()

    def record_app_first_chunk(self) -> None:
        self.record_first_audio()

    def record_frontend_delivered(self) -> None:
        if self.t_frontend_delivered is None:
            self.t_frontend_delivered = time.perf_counter()

    def record_playback_started(self) -> None:
        if self.t_playback_started is None:
            self.t_playback_started = time.perf_counter()

    def _diff_ms(self, t: float | None) -> float | None:
        """Milliseconds from t_start, or None when the checkpoint was never reached."""
        return (t - self.t_start) * 1000.0 if t is not None else None

    def _calculate_milestones(self) -> dict[str, float | None]:
        """Elapsed milliseconds for each checkpoint relative to t_start; None if it never happened."""
        return {
            "ttft_ms": self._diff_ms(self.t_llm_first_token),
            "sent_ms": self._diff_ms(self.t_first_sentence),
            "disp_ms": self._diff_ms(self.t_tts_dispatch),
            "upstream_ms": self._diff_ms(self.t_upstream_first_byte),
            "infer_ms": self._diff_ms(self.t_tts_inference_done),
            "ttfa_ms": self._diff_ms(self.t_first_audio),
            "delivered_ms": self._diff_ms(self.t_frontend_delivered),
            "playback_ms": self._diff_ms(self.t_playback_started),
        }

    @staticmethod
    def _round(ms: float | None) -> float | None:
        return round(ms, 1) if ms is not None else None

    def to_dict(self) -> dict[str, Any]:
        """Returns structured JSON-serializable telemetry data."""
        m = self._calculate_milestones()
        ttft_ms = m["ttft_ms"]
        sent_ms = m["sent_ms"]
        disp_ms = m["disp_ms"]
        upstream_ms = m["upstream_ms"]
        infer_ms = m["infer_ms"]
        ttfa_ms = m["ttfa_ms"]
        delivered_ms = m["delivered_ms"]
        playback_ms = m["playback_ms"]

        cached_count = len(self.cache_hits)
        generated_count = len(self.cache_misses)
        hit_rate = (cached_count / self.chunk_count) if self.chunk_count > 0 else 0.0

        return {
            "turn_id": self.turn_id,
            "t0_start_s": self.t_start,
            "t1_ttft_ms": self._round(ttft_ms),
            "llm_thinking_ms": self._round(self._thinking_ms()),
            "reasoning_effort": self.reasoning_effort,
            "t2_first_sentence_ms": self._round(sent_ms),
            "t3_tts_dispatch_ms": self._round(disp_ms),
            "t4_upstream_first_byte_ms": self._round(upstream_ms),
            "t5_app_ttfa_ms": self._round(ttfa_ms),
            "t6_frontend_delivered_ms": self._round(delivered_ms),
            "t7_playback_ms": self._round(playback_ms),
            "tts_infer_done_ms": self._round(infer_ms),
            "first_tts_queue_wait_ms": self._round(self.first_tts_queue_wait_ms),
            "first_tts_synth_ms": self._round(self.first_tts_synth_ms),
            "first_tts_cached": self.first_tts_cached,
            "cache_hits": list(self.cache_hits),
            "cache_misses": list(self.cache_misses),
            "cached_chunks": cached_count,
            "generated_chunks": generated_count,
            "cache_hit_rate": round(hit_rate, 2),
            "chunk_count": self.chunk_count,
            "passed_target": ttfa_ms < 1000.0 if ttfa_ms is not None else None,
        }

    def _format_bar(self, ms: float, max_ms: float, bar_width: int = 20) -> str:
        if max_ms <= 0:
            return ""
        fraction = min(1.0, max(0.05, ms / max_ms))
        count = int(round(fraction * bar_width))
        return "█" * count

    def render_ascii(self) -> str:
        """Renders the ASCII waterfall diagram regardless of enabled flag."""
        # The waterfall draws an unreached checkpoint at 0 ms, as it always has;
        # only the TTFA verdict depends on whether audio was produced at all.
        m = {key: value or 0.0 for key, value in self._calculate_milestones().items()}
        has_audio = self.t_first_audio is not None
        ttft_ms = m["ttft_ms"]
        sent_ms = m["sent_ms"]
        disp_ms = m["disp_ms"]
        upstream_ms = m["upstream_ms"]
        infer_ms = m["infer_ms"]
        ttfa_ms = m["ttfa_ms"]
        deliv_ms = m["delivered_ms"]
        play_ms = m["playback_ms"]

        max_metric = max(100.0, ttfa_ms, infer_ms, deliv_ms, play_ms)
        status = "PASS (<1000ms)" if ttfa_ms < 1000.0 else "WARN (>=1000ms)"
        ttfa_summary = f"{ttfa_ms:6.1f}ms (Target: <1000ms) -> {status}" if has_audio else "   n/a (no audio this turn)"

        lines = [
            f"\n┌── [Chat Turn #{self.turn_id} Profile Waterfall (T0~T7)] ──────────────────",
            "│  T0 Request Sent:        0.0ms",
            f"│  T1 LLM First Token / LLM TTFT: {ttft_ms:6.1f}ms  {self._format_bar(ttft_ms, max_metric)}",
            f"│  T2 First Sentence:    {sent_ms:6.1f}ms  {self._format_bar(sent_ms, max_metric)}",
            f"│  T3 TTS Dispatch:      {disp_ms:6.1f}ms  {self._format_bar(disp_ms, max_metric)}",
        ]
        if self.t_upstream_first_byte is not None:
            lines.append(f"│  T4 Upstream First Byte: {upstream_ms:6.1f}ms  {self._format_bar(upstream_ms, max_metric)}")
        lines.extend([
            f"│  T5 App Chunk 0 Emitted: {ttfa_ms:6.1f}ms  {self._format_bar(ttfa_ms, max_metric)}",
            f"│  TTS Inference:         {infer_ms:6.1f}ms  {self._format_bar(infer_ms, max_metric)}",
        ])
        if self.t_frontend_delivered is not None:
            lines.append(f"│  T6 SSE Delivered:       {deliv_ms:6.1f}ms  {self._format_bar(deliv_ms, max_metric)}")
        if self.t_playback_started is not None:
            lines.append(f"│  T7 Playback Start:      {play_ms:6.1f}ms  {self._format_bar(play_ms, max_metric)}")

        lines.extend([
            "├─────────────────────────────────────────────────────────────",
            f"│  TTFA:                 {ttfa_summary}",
        ])

        if self.cache_hits:
            saved_approx = len(self.cache_hits) * 350
            lines.append(f"│  Cache Hit:            Chunks {self.cache_hits} (saved ~{saved_approx}ms)")
        else:
            lines.append("│  Cache Hit:            None (full neural synthesis)")

        lines.append("└─────────────────────────────────────────────────────────────\n")
        return "\n".join(lines)

    def generate_report(self) -> str:
        if not self.enabled:
            return ""
        return self.render_ascii()

    def print_waterfall(self) -> None:
        if self.enabled:
            report = self.generate_report()
            if report:
                print(report, flush=True)


__all__ = [
    "is_profiling_enabled",
    "ChatTurnProfiler",
]
