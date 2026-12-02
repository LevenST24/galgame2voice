// Regression tests for the M19 frontend remediations (mic Blob URLs, audio store LRU, buffer lead, recorder races).
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { fakeDocument } from './helpers/adv_dom.mjs';

import { initAudioPlayerUi, toggleMic, cancelMic } from '../frontend/src/controllers/audio_player_ui.js';
import { BoundedAudioStore, startListening, stopListening } from '../frontend/src/voice.js';
import { StreamAudioController } from '../frontend/src/audio_player.js';

class FakeSpeechRecognition { start() {} stop() { this.onend?.(); } }
const KEYS = ['document', 'window', 'navigator', 'URL', 'MediaRecorder'];
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const setNavigator = (value) => Object.defineProperty(globalThis, 'navigator', { value, configurable: true, writable: true });
const track = (onStop = () => {}) => ({ getTracks: () => [{ stop: onStop }] });

// Runs body with the browser globals saved and restored; stopListening/cancelMic always run afterwards.
async function withGlobals(body) {
  const saved = Object.fromEntries(KEYS.map((key) => [key, globalThis[key]]));
  try { await body(); } finally {
    cancelMic(); stopListening();
    for (const key of KEYS) {
      if (key === 'navigator') setNavigator(saved.navigator); else globalThis[key] = saved[key];
    }
  }
}

function installRecorder(Ctor, windowValue, getUserMedia) {
  Ctor.isTypeSupported = () => true;
  globalThis.MediaRecorder = Ctor;
  globalThis.window = { MediaRecorder: Ctor, ...windowValue };
  setNavigator(getUserMedia ? { mediaDevices: { getUserMedia } } : {});
}

function mountMicControls() {
  globalThis.document = fakeDocument();
  const input = globalThis.document.createElement('textarea');
  const micBtn = globalThis.document.createElement('button');
  initAudioPlayerUi({ input }, { getInput: () => input, getMicButton: () => micBtn, isBusy: () => false, sendMessage: () => {} });
}

test('audio_player_ui: toggleMic revokes previously allocated pendingVoice.audio Blob URL', () => withGlobals(async () => {
  const revoked = [];
  const created = [];
  globalThis.URL = {
    createObjectURL: () => { const url = `blob:mock-uuid-${created.length + 1}`; created.push(url); return url; },
    revokeObjectURL: (url) => revoked.push(url),
  };
  let recorder = null;
  class FakeMediaRecorder {
    constructor(stream) { recorder = this; this.stream = stream; this.mimeType = 'audio/webm'; }
    start() {}
    stop() { this.onstop?.(); }
  }
  installRecorder(FakeMediaRecorder, { SpeechRecognition: FakeSpeechRecognition, URL: globalThis.URL }, async () => track());
  mountMicControls();

  toggleMic();
  await sleep(10);
  assert.ok(recorder, 'MediaRecorder must be started');
  recorder.ondataavailable?.({ data: new Blob(['audio_bytes'], { type: 'audio/webm' }) });
  toggleMic();
  await sleep(10);
  assert.equal(created.length, 1);
  assert.ok(!revoked.includes(created[0]), 'URL must not be revoked while pending');

  toggleMic();
  await sleep(10);
  assert.ok(revoked.includes(created[0]), `expected ${created[0]} revoked, got ${JSON.stringify(revoked)}`);
}));

test('BoundedAudioStore: accessing existing key via get() refreshes recency and evicts unaccessed older key', () => withGlobals(() => {
  const revoked = [];
  globalThis.URL = { ...globalThis.URL, revokeObjectURL: (url) => revoked.push(url) };
  const store = new BoundedAudioStore();
  for (let i = 1; i <= 30; i++) store.set(`k${i}`, { url: `blob:url_${i}` });
  assert.equal(store.size, 30);
  assert.equal(store.get('k1').url, 'blob:url_1');

  store.set('k31', { url: 'blob:url_31' });
  assert.equal(store.size, 30);
  assert.deepEqual(['k1', 'k2', 'k31'].map((key) => store.has(key)), [true, false, true]);
  assert.ok(revoked.includes('blob:url_2'));
  assert.ok(!revoked.includes('blob:url_1'));

  store.get('k3');
  store.set('k32', { url: 'blob:url_32' });
  assert.deepEqual(['k3', 'k4'].map((key) => store.has(key)), [true, false]);
  assert.ok(revoked.includes('blob:url_4'));
  store.delete('k32');
  assert.ok(revoked.includes('blob:url_32'));
}));

test('audio_player: nextStartTime <= now applies adaptive buffer lead margin', () => withGlobals(async () => {
  class MockAudioContext {
    state = 'running'; currentTime = 5.0; destination = {}; starts = [];
    createGain() {
      return { gain: { value: 1.0, setValueAtTime() {}, cancelScheduledValues() {}, linearRampToValueAtTime() {} }, connect() {}, disconnect() {} };
    }
    createBufferSource() {
      return { buffer: null, connect() {}, disconnect() {}, start: (time) => this.starts.push(time), stop() {} };
    }
    async decodeAudioData() { return { duration: 1 }; }
    async resume() { this.state = 'running'; }
    async close() { this.state = 'closed'; }
  }
  globalThis.window = { AudioContext: MockAudioContext };
  const controller = new StreamAudioController();
  controller.ensureContext();
  assert.ok(controller.ctx);
  const lead = controller.currentBufferLeadSec;
  assert.ok(lead > 0);

  const playAt = async (nextStartTime) => {
    controller.ctx.starts = [];
    controller.ctx.currentTime = 5.0;
    controller.nextStartTime = nextStartTime;
    const pending = controller.playLine(0, [{ blob: new Blob(['tone']) }]);
    for (let i = 0; i < 20 && controller.ctx.starts.length === 0; i++) await sleep(0);
    const startedAt = controller.ctx.starts[0];
    controller.stopLine({ fadeMs: 0 });
    await pending;
    return startedAt;
  };
  assert.equal(await playAt(5.0), 5.0 + lead);
  assert.equal(await playAt(4.9), 5.0 + lead);
  assert.equal(await playAt(6.0), 6.0);
  await controller.close();
}));

test('voice.js: recorder.onstop does not throw TypeError when cancelMic() executes before onstop', () => withGlobals(async () => {
  globalThis.URL = { createObjectURL: () => 'blob:mock-audio', revokeObjectURL: () => {} };
  class FakeMediaRecorder {
    constructor(stream) { this.stream = stream; this.mimeType = 'audio/webm'; this.state = 'recording'; }
    start() {}
    stop() {
      this.state = 'inactive';
      setTimeout(() => { this.ondataavailable?.({ data: new Blob(['bytes']) }); this.onstop?.(); }, 10);
    }
  }
  installRecorder(FakeMediaRecorder, { SpeechRecognition: FakeSpeechRecognition, URL: globalThis.URL }, async () => track());
  mountMicControls();
  toggleMic();
  await sleep(5);
  toggleMic();
  cancelMic();
  // Without the null guard the late onstop throws an unhandled TypeError here.
  await sleep(30);
}));

test('voice.js: startListening reports unsupported with MediaRecorder but no SpeechRecognition (nothing could be sent)', () => withGlobals(async () => {
  let recorderStarted = false;
  let gumCalls = 0;
  class FakeMediaRecorder {
    constructor(stream) { this.stream = stream; this.mimeType = 'audio/webm'; }
    start() { recorderStarted = true; }
    stop() { this.onstop?.(); }
  }
  installRecorder(FakeMediaRecorder, {}, async () => { gumCalls++; return track(); });
  const res = startListening({});
  assert.equal(res.ok, false);
  assert.ok(res.reason.includes('不支持语音输入'));
  await sleep(10);
  assert.equal(gumCalls, 0, 'the microphone must not be requested');
  assert.equal(recorderStarted, false, 'no MediaRecorder may start');
}));

test('voice.js: startListening returns ok: false when neither MediaRecorder nor SpeechRecognition is supported', () => withGlobals(() => {
  delete globalThis.MediaRecorder;
  globalThis.window = {};
  setNavigator({});
  const res = startListening({});
  assert.equal(res.ok, false);
  assert.ok(res.reason.includes('不支持语音输入'));
}));

test('voice.js: rapid startListening -> stopListening -> startListening stops stale stream tracks and preserves active recorder', () => withGlobals(async () => {
  let resolveFirst;
  let calls = 0;
  const stopped = { first: false, second: false };
  const recorded = [];
  class FakeMediaRecorder {
    constructor(stream) { this.stream = stream; this.mimeType = 'audio/webm'; this.state = 'inactive'; }
    start() { this.state = 'recording'; }
    stop() {
      this.state = 'inactive';
      this.ondataavailable?.({ data: new Blob(['second_session_audio']) });
      this.onstop?.();
    }
  }
  class FakeRecognition { start() {} stop() {} }
  installRecorder(FakeMediaRecorder, { SpeechRecognition: FakeRecognition }, () => {
    calls++;
    if (calls === 1) return new Promise((resolve) => { resolveFirst = () => resolve(track(() => { stopped.first = true; })); });
    return Promise.resolve(track(() => { stopped.second = true; }));
  });

  startListening({ onRecorded: () => recorded.push('session1') });
  stopListening();
  startListening({ onRecorded: () => recorded.push('session2') });
  await sleep(10);
  resolveFirst();
  await sleep(10);
  assert.equal(stopped.first, true, 'stale stream tracks must be stopped immediately');
  assert.equal(stopped.second, false, 'active stream must stay open while recording');
  stopListening();
  assert.deepEqual(recorded, ['session2']);
  assert.equal(stopped.second, true);
}));
