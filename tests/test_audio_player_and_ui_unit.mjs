import test from 'node:test';
import assert from 'node:assert/strict';

// Minimal browser globals before importing modules that touch them at load/call time.
if (typeof globalThis.window === 'undefined') {
  globalThis.window = globalThis;
}
if (typeof globalThis.localStorage === 'undefined') {
  const store = new Map();
  globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)); },
    removeItem: (k) => { store.delete(k); },
    clear: () => { store.clear(); },
  };
}
if (typeof globalThis.document === 'undefined') {
  globalThis.document = {
    hidden: false,
    addEventListener: () => {},
    removeEventListener: () => {},
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
  };
}

const { StreamAudioController, streamAudioController } = await import('../frontend/src/audio_player.js');
const {
  initAudioPlayerUi,
  getCurrentVoice,
  cancelMic,
  clearMicTimers,
  disarmMicAutoSend,
} = await import('../frontend/src/controllers/audio_player_ui.js');

function createMockAudioContext({ state = 'running', throwAnalyser = false } = {}) {
  const gainParam = {
    value: 1,
    setValueAtTime(v) { this.value = v; },
    linearRampToValueAtTime(v) { this.value = v; },
    cancelScheduledValues() {},
  };
  const ctx = {
    state,
    currentTime: 10,
    destination: { kind: 'destination' },
    createGain: () => ({
      gain: gainParam,
      connect() {},
      disconnect() {},
    }),
    createAnalyser: () => {
      if (throwAnalyser) throw new Error('analyser unsupported');
      return { fftSize: 0, smoothingTimeConstant: 0, connect() {} };
    },
    suspend: async () => { ctx.state = 'suspended'; },
    resume: async () => { ctx.state = 'running'; },
    addEventListener: () => {},
  };
  return ctx;
}

test('StreamAudioController.ensureContext handles missing AudioContext and analyser fallback', () => {
  const prevAC = globalThis.window.AudioContext;
  const prevWebkitAC = globalThis.window.webkitAudioContext;
  try {
    delete globalThis.window.AudioContext;
    delete globalThis.window.webkitAudioContext;
    const noAc = new StreamAudioController();
    assert.equal(noAc.ensureContext(), null);

    globalThis.window.AudioContext = function MockAC() {
      return createMockAudioContext({ throwAnalyser: true });
    };
    const withFallback = new StreamAudioController();
    const ctx = withFallback.ensureContext();
    assert.ok(ctx);
    assert.equal(withFallback.analyser, null);
    assert.ok(withFallback.masterGain);
  } finally {
    globalThis.window.AudioContext = prevAC;
    globalThis.window.webkitAudioContext = prevWebkitAC;
  }
});

test('StreamAudioController.lineProgress, pause, resume, and stopLine track playback state', async () => {
  const prevAC = globalThis.window.AudioContext;
  try {
    const mockCtx = createMockAudioContext();
    globalThis.window.AudioContext = function MockAC() { return mockCtx; };

    const ctrl = new StreamAudioController();
    ctrl.ensureContext();

    assert.equal(ctrl.isPlaying, false);
    assert.equal(ctrl.lineProgress(), null);

    ctrl._linePlayState = {
      settled: false,
      queue: [],
      timeline: [{ startTime: 10, duration: 4 }],
      sources: [],
      controller: new AbortController(),
      resolve: () => {},
    };
    assert.equal(ctrl.isPlaying, true);

    mockCtx.currentTime = 11;
    assert.equal(ctrl.lineProgress(), 0.25);

    ctrl.pause();
    assert.equal(ctrl.paused, true);

    ctrl.resume();
    assert.equal(ctrl.isPaused, false);

    mockCtx.currentTime = 20;
    assert.equal(ctrl.lineProgress(), 1);

    ctrl.stopLine();
    assert.equal(ctrl.lineProgress(), 1);
  } finally {
    globalThis.window.AudioContext = prevAC;
  }
});

test('StreamAudioController.playLine fails cleanly on empty URLs or missing AudioContext', async () => {
  const prevAC = globalThis.window.AudioContext;
  const prevWebkitAC = globalThis.window.webkitAudioContext;
  try {
    delete globalThis.window.AudioContext;
    delete globalThis.window.webkitAudioContext;

    const errors = [];
    const ctrl = new StreamAudioController({ onError: (e) => errors.push(e) });

    const emptyRes = await ctrl.playLine([]);
    assert.equal(emptyRes, 'failed');

    const noAcRes = await ctrl.playLine(['/api/audio/test.wav']);
    assert.equal(noAcRes, 'failed');
  } finally {
    globalThis.window.AudioContext = prevAC;
    globalThis.window.webkitAudioContext = prevWebkitAC;
  }
});

test('audio_player_ui initAudioPlayerUi wires streamAudioController.onError and mic helpers', () => {
  let engineStatusOpened = false;
  const inputEl = { placeholder: 'listening...' };
  initAudioPlayerUi(
    { input: inputEl, micBtn: null },
    { onOpenEngineStatus: () => { engineStatusOpened = true; } },
  );

  assert.equal(getCurrentVoice(), null);
  assert.equal(typeof streamAudioController.onError, 'function');

  // Calling onError with decode/browser/generic errors should not throw
  streamAudioController.onError(new Error('浏览器限制了自动播放'));
  const decodeErr = Object.assign(new Error('decode failed'), { code: 'AUDIO_DECODE_FAILED' });
  streamAudioController.onError(decodeErr);
  streamAudioController.onError(new Error('network error'));
  assert.equal(engineStatusOpened, false);

  clearMicTimers();
  disarmMicAutoSend();
  cancelMic();
  assert.equal(inputEl.placeholder, 'listening...');
});
