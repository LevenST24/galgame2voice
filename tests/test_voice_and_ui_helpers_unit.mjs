import assert from 'node:assert/strict';
import test from 'node:test';

// Minimal global stubs before importing browser modules.
const revokedUrls = [];
globalThis.URL = class extends URL {};
globalThis.URL.revokeObjectURL = (url) => {
  revokedUrls.push(url);
};

const origWindow = globalThis.window;
const origNavigator = globalThis.navigator;
const origDocument = globalThis.document;

function setNavigator(val) {
  Object.defineProperty(globalThis, 'navigator', {
    value: val,
    configurable: true,
    writable: true,
  });
}

function resetGlobals() {
  globalThis.window = {};
  setNavigator({});
  globalThis.document = undefined;
}

resetGlobals();

const {
  voiceSupported,
  recorderSupported,
  isListening,
  startListening,
  stopListening,
  MAX_AUDIO_STORE_ENTRIES,
  BoundedAudioStore,
} = await import('../frontend/src/voice.js');

const {
  voiceErrorGuidance,
  needsSessionSettings,
  needsModelSettings,
  showToast,
} = await import('../frontend/src/ui.js');

// ---------------------------------------------------------------------------
// voice.js: voiceSupported / recorderSupported
// ---------------------------------------------------------------------------

test('voiceSupported returns false when neither SpeechRecognition nor webkitSpeechRecognition exists', () => {
  globalThis.window = {};
  assert.equal(voiceSupported(), false);
  globalThis.window = { SpeechRecognition: function () {} };
  assert.equal(voiceSupported(), true);
  globalThis.window = { webkitSpeechRecognition: function () {} };
  assert.equal(voiceSupported(), true);
});

test('recorderSupported requires navigator.mediaDevices.getUserMedia and window.MediaRecorder', () => {
  globalThis.window = {};
  globalThis.navigator = {};
  assert.equal(recorderSupported(), false);

  globalThis.navigator = { mediaDevices: { getUserMedia: () => {} } };
  assert.equal(recorderSupported(), false);

  globalThis.window = { MediaRecorder: function () {} };
  assert.equal(recorderSupported(), true);

  globalThis.navigator = { mediaDevices: {} };
  assert.equal(recorderSupported(), false);
});

// ---------------------------------------------------------------------------
// voice.js: startListening / stopListening failure & boundary paths
// ---------------------------------------------------------------------------

test('startListening returns ok:false with reason when SpeechRecognition is unavailable', () => {
  resetGlobals();
  const res = startListening({});
  assert.equal(res.ok, false);
  assert.equal(typeof res.reason, 'string');
  assert.ok(res.reason.length > 0);
  assert.equal(isListening(), false);
});

test('stopListening is safe to call when not listening and leaves isListening() false', () => {
  resetGlobals();
  assert.doesNotThrow(() => stopListening());
  assert.equal(isListening(), false);
});

test('startListening starts recognition without recorder, delivers interim/final text, and cleans up on stopListening', () => {
  let instance = null;
  class FakeSpeechRecognition {
    constructor() {
      instance = this;
      this.lang = '';
      this.interimResults = false;
      this.continuous = false;
      this.stopped = false;
    }
    start() {
      this.onstart?.();
    }
    stop() {
      this.stopped = true;
      this.onend?.();
    }
  }
  globalThis.window = { SpeechRecognition: FakeSpeechRecognition };
  globalThis.navigator = {};

  const interims = [];
  const texts = [];
  let ended = 0;

  const res = startListening({
    onInterim: (t) => interims.push(t),
    onText: (t) => texts.push(t),
    onEnd: () => { ended += 1; },
  });
  assert.deepEqual(res, { ok: true });
  assert.equal(isListening(), true);
  assert.equal(instance.lang, 'zh-CN');
  assert.equal(instance.interimResults, true);

  // Calling startListening while already listening is a no-op returning ok:true
  assert.deepEqual(startListening({}), { ok: true });

  // Simulate interim and final results
  instance.onresult({
    resultIndex: 0,
    results: [
      { isFinal: false, 0: { transcript: '你好' } },
    ],
  });
  assert.deepEqual(interims, ['你好']);

  instance.onresult({
    resultIndex: 0,
    results: [
      { isFinal: true, 0: { transcript: '你好世界' } },
    ],
  });
  assert.deepEqual(texts, ['你好世界']);

  stopListening();
  assert.equal(isListening(), false);
  assert.equal(instance.stopped, true);
  assert.equal(ended, 1);
});

test('startListening maps SpeechRecognition error codes to user-friendly messages', () => {
  let instance = null;
  class FakeSpeechRecognition {
    constructor() { instance = this; }
    start() {}
    stop() { this.onend?.(); }
  }
  globalThis.window = { SpeechRecognition: FakeSpeechRecognition };
  globalThis.navigator = {};

  const errors = [];
  let ended = 0;
  startListening({
    onError: (msg) => errors.push(msg),
    onEnd: () => { ended += 1; },
  });

  // 'aborted' should not emit an error message
  instance.onerror({ error: 'aborted' });
  assert.deepEqual(errors, []);

  // 'no-speech' emits specific message and ends recognition
  instance.onerror({ error: 'no-speech' });
  assert.equal(errors.length, 1);
  assert.ok(errors[0].includes('没有听到说话'));
  assert.equal(ended, 1);
  assert.equal(isListening(), false);

  // Re-start for 'not-allowed'
  startListening({ onError: (msg) => errors.push(msg), onEnd: () => { ended += 1; } });
  instance.onerror({ error: 'not-allowed' });
  assert.equal(errors.length, 2);
  assert.ok(errors[1].includes('麦克风权限'));

  // Re-start for 'network'
  startListening({ onError: (msg) => errors.push(msg), onEnd: () => { ended += 1; } });
  instance.onerror({ error: 'network' });
  assert.equal(errors.length, 3);
  assert.ok(errors[2].includes('语音识别服务连不上'));
});

test('startListening handles synchronous recog.start() throw', () => {
  class ThrowingSpeechRecognition {
    start() { throw new Error('boom'); }
    stop() {}
  }
  globalThis.window = { SpeechRecognition: ThrowingSpeechRecognition };
  globalThis.navigator = {};

  const errors = [];
  let ended = 0;
  const res = startListening({
    onError: (msg) => errors.push(msg),
    onEnd: () => { ended += 1; },
  });
  assert.equal(res.ok, false);
  assert.ok(res.reason.includes('不支持语音输入'));
  assert.equal(errors.length, 0);
  assert.equal(ended, 0);
  assert.equal(isListening(), false);
});

// ---------------------------------------------------------------------------
// voice.js: BoundedAudioStore LRU & Blob URL revocation
// ---------------------------------------------------------------------------

test('BoundedAudioStore enforces MAX_AUDIO_STORE_ENTRIES (30), evicts LRU, and revokes blob URLs', () => {
  revokedUrls.length = 0;
  const store = new BoundedAudioStore();
  assert.equal(MAX_AUDIO_STORE_ENTRIES, 30);

  for (let i = 0; i < MAX_AUDIO_STORE_ENTRIES; i++) {
    store.set(`k${i}`, { url: `blob:http://localhost/${i}` });
  }
  assert.equal(store.size, 30);
  assert.equal(revokedUrls.length, 0);

  // Touch k0 so k1 becomes the least recently used
  assert.deepEqual(store.get('k0'), { url: 'blob:http://localhost/0' });
  assert.equal(store.get('missing'), undefined);

  // Adding k30 should evict k1 and revoke its blob URL
  store.set('k30', { url: 'blob:http://localhost/30' });
  assert.equal(store.size, 30);
  assert.equal(store.has('k1'), false);
  assert.equal(store.has('k0'), true);
  assert.deepEqual(revokedUrls, ['blob:http://localhost/1']);

  // Overwriting k0 with a new URL revokes the old URL; overwriting with same URL does not
  store.set('k0', { url: 'blob:http://localhost/0' });
  assert.equal(revokedUrls.length, 1);
  store.set('k0', { url: 'blob:http://localhost/0-new' });
  assert.deepEqual(revokedUrls, ['blob:http://localhost/1', 'blob:http://localhost/0']);

  // Non-blob URLs are not revoked
  store.set('k0', { url: 'https://example.com/audio.mp3' });
  store.delete('k0');
  assert.equal(revokedUrls.length, 3); // revoked 0-new on overwrite, not https on delete

  // clear() revokes remaining blob URLs
  const beforeClear = revokedUrls.length;
  store.clear();
  assert.equal(store.size, 0);
  assert.ok(revokedUrls.length > beforeClear);
});

// ---------------------------------------------------------------------------
// ui.js: voiceErrorGuidance, needsSessionSettings, needsModelSettings
// ---------------------------------------------------------------------------

test('voiceErrorGuidance routes based on message keywords and handles non-strings', () => {
  assert.deepEqual(voiceErrorGuidance(null), { page: 'dashboard', actionLabel: '检查运行状态' });
  assert.deepEqual(voiceErrorGuidance(123), { page: 'dashboard', actionLabel: '检查运行状态' });
  assert.deepEqual(voiceErrorGuidance(''), { page: 'dashboard', actionLabel: '检查运行状态' });
  assert.deepEqual(voiceErrorGuidance('请检查语音服务配置'), { page: 'inference', actionLabel: '去语音服务' });
  assert.deepEqual(voiceErrorGuidance('请检查角色与会话设置'), { page: 'session', actionLabel: '去选择角色' });
  // 运行状态 takes precedence over 语音服务 and 角色与会话
  assert.deepEqual(voiceErrorGuidance('语音服务异常，请检查运行状态'), { page: 'dashboard', actionLabel: '检查运行状态' });
  assert.deepEqual(voiceErrorGuidance('角色与会话异常，请检查运行状态'), { page: 'dashboard', actionLabel: '检查运行状态' });
});

test('needsSessionSettings checks normalized error codes', () => {
  assert.equal(needsSessionSettings(), false);
  assert.equal(needsSessionSettings(null), false);
  assert.equal(needsSessionSettings(''), false);
  assert.equal(needsSessionSettings('  context_length_exceeded  '), true);
  assert.equal(needsSessionSettings('MAX_TOKENS_TOO_LARGE'), true);
  assert.equal(needsSessionSettings('AUTH_FAILED'), false);
});

test('needsModelSettings excludes voice profile, session, turn, transient, and rate-limit codes', () => {
  assert.equal(needsModelSettings(null, null), false);
  assert.equal(needsModelSettings(null, ''), false);
  assert.equal(needsModelSettings(null, 'VOICE_PROFILE_MISSING'), false);
  assert.equal(needsModelSettings(null, 'context_length_exceeded'), false);
  assert.equal(needsModelSettings(null, 'TURN_UNAVAILABLE'), false);
  assert.equal(needsModelSettings(null, 'NETWORK_TIMEOUT'), false);
  assert.equal(needsModelSettings(null, 'REQUEST_TIMEOUT'), false);
  assert.equal(needsModelSettings(null, 'CUSTOM_RATE_LIMIT'), false);
  assert.equal(needsModelSettings(null, 'AUTH_FAILED'), true);
  assert.equal(needsModelSettings(null, '  model_not_found  '), true);
});

test('showToast is a safe no-op when document has no #toastRoot', () => {
  globalThis.document = { getElementById: () => null };
  assert.doesNotThrow(() => showToast('hello', 'info'));
  globalThis.document = origDocument;
  globalThis.window = origWindow;
  globalThis.navigator = origNavigator;
});
