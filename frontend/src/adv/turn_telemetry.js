// @ts-check
// Per-turn latency telemetry tracker for ADV stage playback & dashboard performance summary.

import { createThinkingTip } from './thinking_tip.js';

export const MAX_TIMELINE_TURNS = 5;

/**
 * Formats one turn's latency breakdown for the dashboard telemetry summary box.
 * @param {Record<string, any>} entry
 * @returns {string}
 */
export function formatTurnTimelineEntry(entry) {
  const fmt = (v) => (v != null && Number.isFinite(v) ? `${Math.round(v)}ms` : '--');
  const base = `#${entry.turn_seq} 首字: ${fmt(entry.llm_first_token_ms)} | 首句切出: ${fmt(entry.first_sentence_parsed_ms)} | 首音就绪: ${fmt(entry.first_tts_ready_ms)} | 首音播放: ${fmt(entry.first_audio_play_ms)}`;
  const hasGranular = (
    (entry.first_tts_queue_wait_ms != null && Number.isFinite(entry.first_tts_queue_wait_ms))
    || (entry.first_tts_synth_ms != null && Number.isFinite(entry.first_tts_synth_ms))
    || typeof entry.first_tts_cached === 'boolean'
    || (entry.first_audio_fetch_decode_ms != null && Number.isFinite(entry.first_audio_fetch_decode_ms))
  );
  if (!hasGranular) return base;
  const cacheTag = entry.first_tts_cached === true
    ? '(缓存)'
    : entry.first_tts_cached === false
      ? '(合成)'
      : '';
  return `${base} | 语音排队: ${fmt(entry.first_tts_queue_wait_ms)} | 语音生成: ${fmt(entry.first_tts_synth_ms)}${cacheTag} | 下载解码: ${fmt(entry.first_audio_fetch_decode_ms)}`;
}

/**
 * @param {unknown} value
 * @returns {number | null}
 */
function roundNonNegativeMs(value) {
  const num = Number(value);
  return value != null && Number.isFinite(num) ? Math.max(0, Math.round(num)) : null;
}

/**
 * Tracks a bounded ring buffer of recent dialogue turns' latency milestones and
 * keeps the optional `#g-dash-perf-summary` element synchronized.
 *
 * @param {{ summaryEl?: HTMLElement | null, maxEntries?: number, onModelSettings?: (() => void) | null }} [options]
 */
export function createTurnTelemetryTracker({ summaryEl = null, maxEntries = MAX_TIMELINE_TURNS, onModelSettings = null } = {}) {
  const noteThinking = createThinkingTip(onModelSettings);
  const limit = Number.isInteger(maxEntries) && maxEntries > 0 ? maxEntries : MAX_TIMELINE_TURNS;
  let turnSeq = 0;
  /** @type {{ turn_seq: number, startedAtMs: number, first_audio_play_ms: number | null, entry: Record<string, any> | null } | null} */
  let activeTurnTimeline = null;
  /** @type {Array<Record<string, any>>} */
  const recentTurnTimelines = [];

  /**
   * Starts tracking a new turn and returns its token (passed to `recordAudioStart`
   * so late audio starts still update the right turn even after `done` arrives).
   * @param {number} startedAtMs
   */
  function startTurn(startedAtMs) {
    turnSeq += 1;
    activeTurnTimeline = {
      turn_seq: turnSeq,
      startedAtMs,
      first_audio_play_ms: null,
      entry: null,
    };
    return activeTurnTimeline;
  }

  /**
   * Lazily allocates and registers the ring-buffer entry for `turn`.
   * @param {{ turn_seq: number, startedAtMs: number, first_audio_play_ms: number | null, entry: Record<string, any> | null } | null} [turn]
   */
  function ensureActiveTurnEntry(turn = activeTurnTimeline) {
    if (!turn) return null;
    if (!turn.entry) {
      turn.entry = {
        turn_seq: turn.turn_seq,
        request_start_ms: 0,
        llm_first_token_ms: null,
        first_sentence_parsed_ms: null,
        first_tts_ready_ms: null,
        first_tts_queue_wait_ms: null,
        first_tts_synth_ms: null,
        first_tts_cached: null,
        first_audio_fetch_decode_ms: null,
        first_audio_play_ms: null,
        total_ms: null,
      };
      recentTurnTimelines.push(turn.entry);
      if (recentTurnTimelines.length > limit) {
        recentTurnTimelines.shift();
      }
    }
    return turn.entry;
  }

  function syncTelemetryPerfSummary() {
    if (!summaryEl) return;
    if (recentTurnTimelines.length === 0) {
      summaryEl.textContent = '等待对话数据...';
      return;
    }
    summaryEl.textContent = [...recentTurnTimelines]
      .reverse()
      .map(formatTurnTimelineEntry)
      .join('\n');
  }

  /**
   * Records the first audio playback onset for a turn (idempotent per turn).
   * @param {{ turn_seq: number, startedAtMs: number, first_audio_play_ms: number | null, entry: Record<string, any> | null } | null} turnToken
   * @param {number} nowMs
   * @param {{ fetchDecodeMs?: number } | null} [info]
   */
  function recordAudioStart(turnToken, nowMs, info = null) {
    const turn = turnToken || activeTurnTimeline;
    if (!turn || turn.first_audio_play_ms !== null) return null;
    const playMs = Math.max(0, Math.round(nowMs - turn.startedAtMs));
    turn.first_audio_play_ms = playMs;
    const entry = ensureActiveTurnEntry(turn);
    if (!entry) return null;
    entry.first_audio_play_ms = playMs;
    if (info && typeof info.fetchDecodeMs === 'number' && Number.isFinite(info.fetchDecodeMs)) {
      entry.first_audio_fetch_decode_ms = Math.max(0, Math.round(info.fetchDecodeMs));
    }
    syncTelemetryPerfSummary();
    return entry;
  }

  /**
   * Records backend telemetry metrics delivered on the SSE `done` event.
   * @param {Record<string, any> | null | undefined} telemetry
   * @param {number | null} [latencyMs]
   * @param {{ turn_seq: number, startedAtMs: number, first_audio_play_ms: number | null, entry: Record<string, any> | null } | null} [turnToken]
   */
  function recordTurnDone(telemetry, latencyMs = null, turnToken = activeTurnTimeline) {
    if (!turnToken || !telemetry) return null;
    noteThinking(telemetry);
    const marks = telemetry.marks || telemetry;
    const entry = ensureActiveTurnEntry(turnToken);
    if (!entry) return null;
    const ttft = marks.llm_first_token ?? telemetry.t1_ttft_ms;
    const firstSentence = marks.first_sentence_parsed ?? telemetry.t2_first_sentence_ms;
    const firstTtsReady = marks.first_tts_ready ?? telemetry.t5_app_ttfa_ms;
    const queueWait = marks.first_tts_queue_wait_ms ?? telemetry.first_tts_queue_wait_ms;
    const ttsSynth = marks.first_tts_synth_ms ?? telemetry.first_tts_synth_ms;
    const ttsCached = typeof telemetry.first_tts_cached === 'boolean'
      ? telemetry.first_tts_cached
      : (typeof marks.first_tts_cached === 'boolean' ? marks.first_tts_cached : null);
    const total = telemetry.total_ms ?? latencyMs;
    if (ttft != null) entry.llm_first_token_ms = roundNonNegativeMs(ttft);
    if (firstSentence != null) entry.first_sentence_parsed_ms = roundNonNegativeMs(firstSentence);
    if (firstTtsReady != null) entry.first_tts_ready_ms = roundNonNegativeMs(firstTtsReady);
    if (queueWait != null) entry.first_tts_queue_wait_ms = roundNonNegativeMs(queueWait);
    if (ttsSynth != null) entry.first_tts_synth_ms = roundNonNegativeMs(ttsSynth);
    if (ttsCached !== null) entry.first_tts_cached = ttsCached;
    if (total != null) entry.total_ms = roundNonNegativeMs(total);
    syncTelemetryPerfSummary();
    return entry;
  }

  function getEntries() {
    return recentTurnTimelines.map((item) => ({ ...item }));
  }

  return {
    get recentTurnTimelines() { return recentTurnTimelines; },
    get activeTurnTimeline() { return activeTurnTimeline; },
    startTurn,
    ensureActiveTurnEntry,
    recordAudioStart,
    recordTurnDone,
    syncTelemetryPerfSummary,
    getEntries,
  };
}
