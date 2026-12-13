import assert from 'node:assert/strict';
import test from 'node:test';
import { mountAdv } from '../frontend/src/adv/adv_app.js';
import { DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { fakeDocument, fakeClock, microtasks } from './helpers/adv_dom.mjs';

// A line's voice that is still being made when the player previews its text, and
// arrives while LOG is open, must still be heard once LOG closes, as it would be
// had LOG stayed shut. Voice-priority AUTO must not move past it unheard.
function setup(t) {
  const doc = fakeDocument(); globalThis.document = doc;
  const clock = fakeClock(), listeners = new Map();
  const session = { id: 's_0', settings: { ...DEFAULT_SESSION_SETTINGS, advEnabled: true, advTextIntervalMs: 0 }, messages: [] };
  let voiceEnd;
  const controller = {
    busy: false,
    on(type, fn) { if (!listeners.has(type)) listeners.set(type, new Set()); listeners.get(type).add(fn); return () => listeners.get(type).delete(fn); },
    send() { return false; }, canRetry() { return false; }, retry() {}, stop() {},
  };
  const audio = { played: [], stopped: [],
    playLine(index, chunks, opts) { this.played.push({ index }); return new Promise(resolve => { voiceEnd = resolve; }); },
    stopLine(opts) { this.stopped.push(opts); voiceEnd?.('interrupted'); },
  };
  const dom = Object.fromEntries(['root', 'sidebar', 'messages', 'input', 'micBtn'].map(key => [key, doc.createElement(key === 'input' ? 'textarea' : 'div')]));
  for (const el of Object.values(dom)) doc.body.appendChild(el);
  const mql = { matches: false, addEventListener() {}, removeEventListener() {} };
  const app = mountAdv(dom, { controller, audio, clock, getSession: () => session, voiceEnabled: () => true,
    getCharacter: () => ({ id: 1, name: '测试角色' }), loadPortrait: async () => null,
    raf: () => 0, cancelRaf: () => {}, matchMedia: () => mql, viewport: doc.createElement('div') });
  t.after(() => app.unmount());
  const emit = (type, event) => { for (const fn of [...listeners.get(type) || []]) fn(event); };
  controller.busy = true;
  emit('turnstart', { originId: session.id, assistantMessage: { id: 'turn_0' }, userMessage: { id: 'u', role: 'user', content: '问' } });
  for (const index of [0, 1]) {
    emit('line', { messageId: 'turn_0', line: { index, zh: '你好世界。', ja: 'こんにちは。', emotion: 'gentle', act: {}, audio: { status: 'pending', chunks: [] } } });
  }
  const voiceReady = index => emit('line_audio', { messageId: 'turn_0', line: index, status: 'ready',
    chunks: [{ index: 0, line: index, audio_url: `/audio/${index}.wav` }] });
  return { app, clock, audio, voiceReady, endVoice: outcome => voiceEnd?.(outcome) };
}

test('a line voice that arrives while LOG is open plays when LOG closes', async t => {
  const h = setup(t);
  assert.equal(h.app.player.state, 'waiting_audio');
  h.app.action('advance');
  assert.equal(h.app.player.state, 'waiting_advance', 'the text is previewed before its voice');
  h.app.action('log');
  h.voiceReady(0);
  assert.equal(h.audio.played.length, 0, 'nothing plays behind LOG');
  h.app.action('close_overlay');
  assert.equal(h.app.player.currentIndex, 0);
  assert.deepEqual(h.audio.played.map(p => p.index), [0], 'the voice that arrived behind LOG is heard on return');
});

test('voice-priority AUTO does not move past a line whose voice arrived while LOG was open', async t => {
  const h = setup(t);
  h.app.action('auto');
  h.app.action('advance');
  assert.equal(h.app.player.state, 'waiting_advance');
  h.app.action('log');
  h.voiceReady(0);
  h.app.action('close_overlay');
  h.clock.tick(6000);
  assert.equal(h.app.player.currentIndex, 0, 'AUTO waits for the line voice instead of skipping it');
  h.endVoice('ended'); await microtasks();
  h.clock.tick(6000);
  assert.equal(h.app.player.currentIndex, 1);
});
