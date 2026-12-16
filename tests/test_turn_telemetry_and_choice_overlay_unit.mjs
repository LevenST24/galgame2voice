import assert from 'node:assert/strict';
import test from 'node:test';
import {
  MAX_TIMELINE_TURNS,
  createTurnTelemetryTracker,
  formatTurnTimelineEntry,
} from '../frontend/src/adv/turn_telemetry.js';
import {
  MAX_CHOICE_TEXT_LENGTH,
  MAX_TURN_CHOICES,
  createChoiceOverlay,
  normalizeTurnChoices,
} from '../frontend/src/adv/choice_overlay.js';

function createMockElement(tagName = 'div', ownerDocument = null) {
  const attrs = new Map();
  const listeners = new Map();
  const children = [];
  return {
    tagName: tagName.toUpperCase(),
    ownerDocument,
    className: '',
    hidden: false,
    textContent: '',
    dataset: {},
    children,
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    appendChild(child) {
      children.push(child);
      return child;
    },
    replaceChildren() {
      children.length = 0;
    },
    remove() {
      this.removed = true;
    },
  };
}

function createMockStage(activeElement = null) {
  const doc = {
    activeElement,
    createElement(tag) {
      return createMockElement(tag, doc);
    },
  };
  return { stageEl: createMockElement('div', doc), doc };
}

test('formatTurnTimelineEntry formats missing values as -- and renders granular cache tags', () => {
  const basic = formatTurnTimelineEntry({
    turn_seq: 1,
    llm_first_token_ms: 120.6,
    first_sentence_parsed_ms: NaN,
    first_tts_ready_ms: Infinity,
    first_audio_play_ms: null,
  });
  assert.equal(basic, '#1 首字: 121ms | 首句切出: -- | 首音就绪: -- | 首音播放: --');

  const cached = formatTurnTimelineEntry({
    turn_seq: 2,
    llm_first_token_ms: 100,
    first_tts_queue_wait_ms: 5,
    first_tts_synth_ms: 0,
    first_tts_cached: true,
    first_audio_fetch_decode_ms: 12.4,
  });
  assert.match(cached, /语音生成: 0ms\(缓存\)/);
  assert.match(cached, /下载解码: 12ms/);

  const synth = formatTurnTimelineEntry({
    turn_seq: 3,
    first_tts_cached: false,
  });
  assert.match(synth, /语音生成: --\(合成\)/);
});

test('createTurnTelemetryTracker enforces ring buffer, idempotency, late audio, and summary sync', () => {
  const summaryEl = { textContent: '' };
  const tracker = createTurnTelemetryTracker({ summaryEl, maxEntries: 2 });

  tracker.syncTelemetryPerfSummary();
  assert.equal(summaryEl.textContent, '等待对话数据...');

  const t1 = tracker.startTurn(1000);
  const t2 = tracker.startTurn(2000);
  const t3 = tracker.startTurn(3000);

  // Late audio start for t1, plus idempotent second call
  const e1 = tracker.recordAudioStart(t1, 950, { fetchDecodeMs: 14.6 });
  assert.equal(e1?.first_audio_play_ms, 0);
  assert.equal(e1?.first_audio_fetch_decode_ms, 15);
  assert.equal(tracker.recordAudioStart(t1, 1500), null);

  tracker.recordTurnDone({ marks: { llm_first_token: 80, first_tts_cached: true }, total_ms: 500 }, null, t2);
  tracker.recordTurnDone({ t1_ttft_ms: 60 }, 410.4, t3);

  const entries = tracker.getEntries();
  assert.equal(entries.length, 2);
  assert.deepEqual(entries.map((e) => e.turn_seq), [2, 3]);
  assert.equal(entries[1].total_ms, 410);
  assert.match(summaryEl.textContent, /^#3 .*\n#2 /);

  assert.equal(tracker.recordTurnDone(null, 100, t3), null);
  assert.equal(tracker.recordTurnDone({ total_ms: 100 }, 100, null), null);

  const defaultTracker = createTurnTelemetryTracker({ maxEntries: 0 });
  for (let i = 0; i < MAX_TIMELINE_TURNS + 2; i += 1) {
    const t = defaultTracker.startTurn(i * 100);
    defaultTracker.ensureActiveTurnEntry(t);
  }
  assert.equal(defaultTracker.getEntries().length, MAX_TIMELINE_TURNS);
});

test('normalizeTurnChoices deduplicates, trims, caps length and count, and requires >= 2', () => {
  assert.deepEqual(normalizeTurnChoices(null), []);
  assert.deepEqual(normalizeTurnChoices(['only one', 'only one', '   ', 123]), []);

  const longA = 'a'.repeat(MAX_CHOICE_TEXT_LENGTH + 10);
  const longB = 'a'.repeat(MAX_CHOICE_TEXT_LENGTH) + 'extra';
  const normalized = normalizeTurnChoices([` ${longA} `, longB, 'b', 'c', 'd', 'e']);
  assert.equal(normalized.length, MAX_TURN_CHOICES);
  assert.equal(normalized[0].length, MAX_CHOICE_TEXT_LENGTH);
  assert.deepEqual(normalized.slice(1), ['b', 'c', 'd']);
});

test('createChoiceOverlay handles show, click, queue/flush, keyboard guards, and dispose', () => {
  const { stageEl, doc } = createMockStage();
  const selected = [];
  const overlay = createChoiceOverlay(stageEl, { onSelect: (text) => selected.push(text) });

  assert.equal(overlay.show(['single']), false);
  assert.equal(overlay.isVisible(), false);

  assert.equal(overlay.queue(['Option A', 'Option B']), true);
  assert.equal(overlay.flush(false), false);
  assert.equal(overlay.isVisible(), false);

  assert.equal(overlay.queue(['First', 'Second']), true);
  assert.equal(overlay.flush(true), true);
  assert.equal(overlay.isVisible(), true);
  assert.deepEqual(overlay.choices, ['First', 'Second']);
  assert.equal(overlay.element?.hidden, false);
  assert.equal(overlay.element?.children.length, 2);
  assert.equal(overlay.element?.children[0].textContent, '1. First');

  // Click second button
  let clickStopped = false;
  overlay.element.children[1].onclick({ stopPropagation: () => { clickStopped = true; } });
  assert.equal(clickStopped, true);
  assert.deepEqual(selected, ['Second']);
  assert.equal(overlay.isVisible(), false);

  // Keyboard selection and guards
  overlay.show(['Alpha', 'Beta']);
  assert.equal(overlay.handleKey({ key: '1', ctrlKey: true }), false);
  assert.equal(overlay.handleKey({ key: '1', isComposing: true }), false);
  assert.equal(overlay.handleKey({ key: '3' }), false);
  assert.equal(overlay.handleKey({ key: '1', target: { tagName: 'INPUT' } }), false);

  doc.activeElement = { getAttribute: (k) => (k === 'contenteditable' ? 'true' : null) };
  assert.equal(overlay.handleKey({ key: '1' }), false);
  doc.activeElement = null;

  let prevented = false;
  let stopped = false;
  assert.equal(overlay.handleKey({
    key: '1',
    preventDefault: () => { prevented = true; },
    stopPropagation: () => { stopped = true; },
  }), true);
  assert.equal(prevented, true);
  assert.equal(stopped, true);
  assert.deepEqual(selected, ['Second', 'Alpha']);
  assert.equal(overlay.isVisible(), false);

  overlay.dispose();
  assert.equal(overlay.show(['X', 'Y']), false);
  assert.equal(overlay.queue(['X', 'Y']), false);
  assert.equal(overlay.handleKey({ key: '1' }), false);
});
