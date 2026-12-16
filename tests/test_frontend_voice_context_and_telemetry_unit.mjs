import assert from 'node:assert/strict';
import test from 'node:test';

import {
  MAX_AUDIO_STORE_ENTRIES,
  BoundedAudioStore,
  voiceSupported,
  recorderSupported,
  isListening,
  startListening,
} from '../frontend/src/voice.js';
import {
  MAX_TIMELINE_TURNS,
  formatTurnTimelineEntry,
  createTurnTelemetryTracker,
} from '../frontend/src/adv/turn_telemetry.js';

function withMockBrowser(fn) {
  const prevWindow = globalThis.window;
  const prevNavigatorDesc = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  const prevUrl = globalThis.URL;
  const revoked = [];

  globalThis.window = {};
  Object.defineProperty(globalThis, 'navigator', {
    value: {},
    configurable: true,
    writable: true,
  });
  globalThis.URL = {
    revokeObjectURL(url) {
      revoked.push(url);
    },
  };

  try {
    return fn({ revoked });
  } finally {
    globalThis.window = prevWindow;
    if (prevNavigatorDesc) {
      Object.defineProperty(globalThis, 'navigator', prevNavigatorDesc);
    } else {
      delete globalThis.navigator;
    }
    globalThis.URL = prevUrl;
  }
}

test('voiceSupported, recorderSupported, and startListening report unsupported cleanly', () => {
  withMockBrowser(() => {
    assert.equal(voiceSupported(), false);
    assert.equal(recorderSupported(), false);
    assert.equal(isListening(), false);
    const res = startListening({});
    assert.equal(res.ok, false);
    assert.equal(typeof res.reason, 'string');
    assert.ok(res.reason.length > 0);
  });
});

test('BoundedAudioStore enforces LRU capacity and revokes evicted/replaced/deleted/cleared URLs', () => {
  withMockBrowser(({ revoked }) => {
    const store = new BoundedAudioStore();
    assert.equal(MAX_AUDIO_STORE_ENTRIES, 30);

    for (let i = 0; i < MAX_AUDIO_STORE_ENTRIES; i += 1) {
      store.set(`k${i}`, { url: `blob:audio-${i}` });
    }
    assert.equal(store.size, MAX_AUDIO_STORE_ENTRIES);
    assert.equal(revoked.length, 0);

    // Promote k0 via get(), so k1 becomes the oldest entry to evict.
    assert.deepEqual(store.get('k0'), { url: 'blob:audio-0' });
    store.set('k_new', { url: 'blob:audio-new' });

    assert.equal(store.size, MAX_AUDIO_STORE_ENTRIES);
    assert.equal(store.has('k0'), true);
    assert.equal(store.has('k1'), false);
    assert.deepEqual(revoked, ['blob:audio-1']);

    // Overwriting with a new URL revokes the old URL.
    store.set('k0', { url: 'blob:audio-0-v2' });
    assert.deepEqual(revoked, ['blob:audio-1', 'blob:audio-0']);

    // Deleting revokes the entry URL.
    store.delete('k0');
    assert.deepEqual(revoked, ['blob:audio-1', 'blob:audio-0', 'blob:audio-0-v2']);

    // Clearing revokes all remaining URLs.
    const beforeClear = revoked.length;
    store.clear();
    assert.equal(store.size, 0);
    assert.equal(revoked.length, beforeClear + (MAX_AUDIO_STORE_ENTRIES - 1));
  });
});

test('createTurnTelemetryTracker enforces ring-buffer bound and non-negative rounding', () => {
  const summaryEl = { textContent: '' };
  const tracker = createTurnTelemetryTracker({ summaryEl, maxEntries: 3 });

  tracker.syncTelemetryPerfSummary();
  assert.equal(summaryEl.textContent, '等待对话数据...');

  for (let i = 1; i <= 5; i += 1) {
    const token = tracker.startTurn(1000 * i);
    tracker.recordAudioStart(token, 1000 * i + 250, { fetchDecodeMs: -12.4 });
    // Idempotent second call for the same turn should be ignored.
    assert.equal(tracker.recordAudioStart(token, 1000 * i + 999), null);
    tracker.recordTurnDone({
      t1_ttft_ms: 42.6,
      t2_first_sentence_ms: -5,
      t5_app_ttfa_ms: 180.2,
      first_tts_cached: true,
      total_ms: 500.4,
    }, null, token);
  }

  const entries = tracker.getEntries();
  assert.equal(entries.length, 3);
  assert.deepEqual(entries.map((e) => e.turn_seq), [3, 4, 5]);
  assert.equal(entries[0].llm_first_token_ms, 43);
  assert.equal(entries[0].first_sentence_parsed_ms, 0);
  assert.equal(entries[0].first_audio_fetch_decode_ms, 0);
  assert.equal(entries[0].first_audio_play_ms, 250);

  const lines = summaryEl.textContent.split('\n');
  assert.equal(lines.length, 3);
  assert.ok(lines[0].startsWith('#5 '));
  assert.ok(lines[2].startsWith('#3 '));
});

test('formatTurnTimelineEntry formats missing values as -- and includes granular cache tag', () => {
  assert.equal(MAX_TIMELINE_TURNS, 5);
  const basic = formatTurnTimelineEntry({
    turn_seq: 1,
    llm_first_token_ms: 100.4,
    first_sentence_parsed_ms: null,
    first_tts_ready_ms: Number.NaN,
    first_audio_play_ms: 250,
  });
  assert.equal(basic, '#1 首字: 100ms | 首句切出: -- | 首音就绪: -- | 首音播放: 250ms');

  const granular = formatTurnTimelineEntry({
    turn_seq: 2,
    llm_first_token_ms: 50,
    first_sentence_parsed_ms: 80,
    first_tts_ready_ms: 120,
    first_audio_play_ms: 150,
    first_tts_queue_wait_ms: 10,
    first_tts_synth_ms: 30,
    first_tts_cached: false,
    first_audio_fetch_decode_ms: 15,
  });
  assert.ok(granular.includes('语音生成: 30ms(合成)'));
  assert.ok(granular.includes('下载解码: 15ms'));
});
