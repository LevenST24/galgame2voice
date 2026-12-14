import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import {
  formatTurnTimelineEntry as advFormatTurnTimelineEntry,
  mountAdv,
} from '../frontend/src/adv/adv_app.js';
import {
  createTurnTelemetryTracker,
  formatTurnTimelineEntry,
} from '../frontend/src/adv/turn_telemetry.js';
import {
  createBackgroundController,
  earliestExpiry,
} from '../frontend/src/adv/bg_controller.js';
import { Element, fakeDocument, microtasks } from './helpers/adv_dom.mjs';

test('adv_app.js re-exports formatTurnTimelineEntry with strict identity and stays modularized under LOC budget', () => {
  assert.equal(typeof mountAdv, 'function');
  assert.strictEqual(advFormatTurnTimelineEntry, formatTurnTimelineEntry);

  const src = fs.readFileSync(new URL('../frontend/src/adv/adv_app.js', import.meta.url), 'utf8');
  const lines = src.replace(/\r?\n$/, '').split(/\r?\n/).length;
  assert.ok(lines <= 1350, `expected modularized adv_app.js <= 1350 LOC (down from 1527), got ${lines}`);
});

test('turn_telemetry.js tracks audio-first, done-first, granular fields, and ring buffer eviction cleanly', () => {
  const doc = fakeDocument();
  const summaryEl = doc.createElement('pre');
  const tracker = createTurnTelemetryTracker({ summaryEl, maxEntries: 3 });

  tracker.syncTelemetryPerfSummary();
  assert.equal(summaryEl.textContent, '等待对话数据...');

  // Turn 1: audio starts before done, duplicate recordAudioStart ignored
  const t1 = tracker.startTurn(1000);
  tracker.recordAudioStart(t1, 1420, { fetchDecodeMs: 25.4 });
  tracker.recordAudioStart(t1, 1999, { fetchDecodeMs: 99 });
  tracker.recordTurnDone({
    t1_ttft_ms: 100.4,
    t2_first_sentence_ms: 180.6,
    t5_app_ttfa_ms: 360.2,
    first_tts_queue_wait_ms: 8.2,
    first_tts_synth_ms: 150.7,
    first_tts_cached: false,
    total_ms: 600,
  });

  // Turn 2: done arrives before audio starts (late audio start still updates Turn 2)
  const t2 = tracker.startTurn(3000);
  tracker.recordTurnDone({ marks: { llm_first_token: 90, first_sentence_parsed: 140, first_tts_ready: 210 } }, 410);
  assert.equal(tracker.getEntries()[1].first_audio_play_ms, null);
  tracker.recordAudioStart(t2, 3260);

  // Turns 3 & 4 push Turn 1 out of maxEntries=3 ring buffer
  for (let i = 3; i <= 4; i++) {
    const token = tracker.startTurn(i * 1000);
    tracker.recordAudioStart(token, i * 1000 + 200);
    tracker.recordTurnDone({ t1_ttft_ms: 50 + i, t2_first_sentence_ms: 100 + i, t5_app_ttfa_ms: 150 + i });
  }

  const entries = tracker.getEntries();
  assert.equal(entries.length, 3);
  assert.deepEqual(entries.map((e) => e.turn_seq), [2, 3, 4]);
  assert.equal(entries[0].first_audio_play_ms, 260);
  assert.equal(entries[0].total_ms, 410);

  // Defensive copy check
  entries[0].total_ms = 99999;
  assert.equal(tracker.getEntries()[0].total_ms, 410);

  // Summary renders newest-first
  const lines = summaryEl.textContent.split('\n');
  assert.equal(lines.length, 3);
  assert.match(lines[0], /^#4 /);
  assert.match(lines[2], /^#2 .*首音播放: 260ms$/);

  // Formatting check for cached granular turn
  assert.equal(
    formatTurnTimelineEntry({
      turn_seq: 9,
      llm_first_token_ms: 110,
      first_sentence_parsed_ms: 150,
      first_tts_ready_ms: 165,
      first_audio_play_ms: 180,
      first_tts_queue_wait_ms: 2,
      first_tts_synth_ms: 5,
      first_tts_cached: true,
      first_audio_fetch_decode_ms: 10,
    }),
    '#9 首字: 110ms | 首句切出: 150ms | 首音就绪: 165ms | 首音播放: 180ms | 语音排队: 2ms | 语音生成: 5ms(缓存) | 下载解码: 10ms',
  );
});

test('bg_controller.js handles earliestExpiry, dynamic act.scene, expiring URL renewal, and clean dispose', async (t) => {
  assert.equal(earliestExpiry(['/bg/a.png', '/bg/b.png?exp=2000', '/bg/c.png?exp=1500']), 1500);
  assert.equal(earliestExpiry(['/bg/plain.png', null, '']), 0);

  const doc = fakeDocument();
  const prevDoc = globalThis.document;
  globalThis.document = doc;
  const layer = doc.createElement('div');
  const overlay = doc.createElement('div');
  doc.body.append(layer, overlay);

  const loads = [];
  class FakeImage extends Element {
    constructor() { super('img', doc); }
    decode() {
      const rec = { img: this, src: this.src };
      rec.promise = new Promise((resolve) => { rec.resolve = resolve; });
      loads.push(rec);
      return rec.promise;
    }
  }

  let fetchCount = 0;
  let wallMs = 1_000_000;
  let settings = { advBackground: '', advBgTime: 'day' };
  const character = { id: 1, name: '澄川 栞', work: 'cafe' };

  const makeList = (expSec, sig) => ({
    works: [{ id: 'cafe', name: 'Cafe', default: 'cafe/stella' }],
    backgrounds: [
      { key: 'cafe/stella', id: 'stella', name: '咖啡馆', work: 'cafe', variants: { day: `/bg/stella.webp?exp=${expSec}&sig=${sig}` } },
      { key: 'cafe/park', id: 'park', name: '公园', work: 'cafe', variants: { day: `/bg/park.webp?exp=${expSec}&sig=${sig}` } },
    ],
  });

  let openCount = 0;
  let closeCount = 0;
  const bg = createBackgroundController({
    layer,
    overlay,
    doc,
    ImageClass: FakeImage,
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    getSettings: () => settings,
    getCharacter: () => character,
    fetchBackgrounds: async () => {
      fetchCount += 1;
      return fetchCount === 1 ? makeList(1100, 'v1') : makeList(5000, 'v2');
    },
    saveSettings: (patch) => { settings = { ...settings, ...patch }; },
    onSettingsSaved: () => { bg.syncBackground(); },
    onPanelOpen: () => { openCount += 1; },
    onPanelClose: () => { closeCount += 1; },
    wallNow: () => wallMs,
  });
  t.after(() => {
    bg.dispose();
    globalThis.document = prevDoc;
  });

  // Queue a scene before backgrounds finish loading -> applied once loaded
  bg.applyLineScene({ act: { scene: 'park' } });
  await bg.loadBackgrounds();
  for (const item of loads.splice(0)) item.resolve();
  await microtasks();
  assert.equal(fetchCount, 1);
  assert.match(layer.querySelector('.adv-bg-image.is-visible').src, /park\.webp\?exp=1100&sig=v1$/);
  assert.deepEqual(bg.listBackgrounds().map((b) => b.key), ['cafe/stella', 'cafe/park']);

  // Draft replacement restores turn-start scene
  bg.captureTurnStartScene();
  bg.applyLineScene({ act: { scene: 'cafe/stella' } });
  for (const item of loads.splice(0)) item.resolve();
  await microtasks();
  assert.match(layer.querySelector('.adv-bg-image.is-visible').src, /stella\.webp/);
  bg.restoreTurnStartSceneIfDraftReplaced();
  for (const item of loads.splice(0)) item.resolve();
  await microtasks();
  assert.match(layer.querySelector('.adv-bg-image.is-visible').src, /park\.webp/);

  // Advance wall clock within 60 s of exp=1100 -> openBgPanel renews signed URLs before opening
  wallMs = 1050 * 1000;
  bg.openBgPanel();
  await microtasks();
  assert.equal(fetchCount, 2);
  assert.equal(bg.isOpen, true);
  assert.equal(openCount, 1);
  assert.match(bg.backgroundUrl('cafe/stella', 'day', 'cafe'), /sig=v2$/);

  bg.closeBgPanel();
  assert.equal(bg.isOpen, false);
  assert.equal(closeCount, 1);

  // Visibility listener removed on dispose
  const listenersBefore = doc.listeners.get('visibilitychange')?.size || 0;
  assert.equal(listenersBefore, 1);
  bg.dispose();
  assert.equal(doc.listeners.get('visibilitychange')?.size || 0, 0);
});
