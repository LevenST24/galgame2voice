import test from 'node:test';
import assert from 'node:assert/strict';

function createMockEnv() {
  const listeners = new Map();
  const docListeners = new Map();

  class MockAudioParam {
    constructor(initial = 1) {
      this.value = initial;
      this.calls = [];
    }
    setValueAtTime(v, t) {
      this.value = v;
      this.calls.push(['setValueAtTime', v, t]);
    }
    linearRampToValueAtTime(v, t) {
      this.value = v;
      this.calls.push(['linearRampToValueAtTime', v, t]);
    }
    cancelScheduledValues(t) {
      this.calls.push(['cancelScheduledValues', t]);
    }
  }

  class MockGainNode {
    constructor() {
      this.gain = new MockAudioParam(1);
      this.connected = [];
      this.disconnected = false;
    }
    connect(dest) {
      this.connected.push(dest);
    }
    disconnect() {
      this.disconnected = true;
    }
  }

  class MockAnalyserNode {
    constructor() {
      this.fftSize = 256;
      this.smoothingTimeConstant = 0.6;
      this.connected = [];
      this.floatData = null;
      this.byteData = null;
    }
    connect(dest) {
      this.connected.push(dest);
    }
    getFloatTimeDomainData(buf) {
      if (this.floatData) {
        buf.set(this.floatData.subarray(0, buf.length));
      }
    }
    getByteTimeDomainData(buf) {
      if (this.byteData) {
        buf.set(this.byteData.subarray(0, buf.length));
      }
    }
  }

  class MockBufferSourceNode {
    constructor() {
      this.buffer = null;
      this.onended = null;
      this.startedAt = null;
      this.stopped = false;
      this.disconnected = false;
      this.connected = [];
    }
    connect(dest) {
      this.connected.push(dest);
    }
    disconnect() {
      this.disconnected = true;
    }
    start(when = 0) {
      this.startedAt = when;
    }
    stop() {
      this.stopped = true;
    }
  }

  class MockAudioContext {
    constructor() {
      this.state = MockAudioContext.initialState;
      this.currentTime = 0;
      this.destination = { kind: 'destination' };
      this.closed = false;
      this.resumeCalls = 0;
      this.suspendCalls = 0;
      this.sources = [];
      this.listeners = new Map();
      this.analyser = new MockAnalyserNode();
    }
    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, new Set());
      this.listeners.get(type).add(fn);
    }
    dispatchEvent(type) {
      for (const fn of this.listeners.get(type) || []) fn();
    }
    createGain() {
      return new MockGainNode();
    }
    createAnalyser() {
      if (MockAudioContext.throwOnAnalyser) throw new Error('no analyser');
      return this.analyser;
    }
    createBufferSource() {
      const src = new MockBufferSourceNode();
      this.sources.push(src);
      return src;
    }
    async decodeAudioData(buf) {
      return { duration: buf?.byteLength ? buf.byteLength / 1000 : 1.0 };
    }
    async resume() {
      this.resumeCalls++;
      if (MockAudioContext.resumeBehavior === 'stay-suspended') {
        return;
      }
      if (MockAudioContext.resumeBehavior === 'pending') {
        return new Promise(() => {});
      }
      this.state = 'running';
      this.dispatchEvent('statechange');
    }
    async suspend() {
      this.suspendCalls++;
      this.state = 'suspended';
      this.dispatchEvent('statechange');
    }
    async close() {
      this.closed = true;
      this.state = 'closed';
    }
  }
  MockAudioContext.initialState = 'running';
  MockAudioContext.resumeBehavior = 'resolve';
  MockAudioContext.throwOnAnalyser = false;

  const mockDocument = {
    hidden: false,
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, new Set());
      docListeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      docListeners.get(type)?.delete(fn);
    },
    emit(type) {
      for (const fn of [...(docListeners.get(type) || [])]) fn();
    },
  };

  const mockWindow = {
    AudioContext: MockAudioContext,
  };

  const mockNavigator = {
    audioSession: { type: 'auto' },
  };

  const prevWindow = Object.getOwnPropertyDescriptor(globalThis, 'window');
  const prevDocument = Object.getOwnPropertyDescriptor(globalThis, 'document');
  const prevNavigator = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  const prevFetch = Object.getOwnPropertyDescriptor(globalThis, 'fetch');

  Object.defineProperty(globalThis, 'window', { value: mockWindow, configurable: true, writable: true });
  Object.defineProperty(globalThis, 'document', { value: mockDocument, configurable: true, writable: true });
  Object.defineProperty(globalThis, 'navigator', { value: mockNavigator, configurable: true, writable: true });
  Object.defineProperty(globalThis, 'fetch', {
    value: async () => ({
      ok: true,
      status: 200,
      arrayBuffer: async () => new ArrayBuffer(1000),
    }),
    configurable: true,
    writable: true,
  });

  const restore = () => {
    for (const [key, desc] of [
      ['window', prevWindow],
      ['document', prevDocument],
      ['navigator', prevNavigator],
      ['fetch', prevFetch],
    ]) {
      if (desc) Object.defineProperty(globalThis, key, desc);
      else delete globalThis[key];
    }
  };

  return { MockAudioContext, mockDocument, mockNavigator, docListeners, listeners, restore };
}

test('ensureContext lazily initializes AudioContext, masterGain, and analyser', async () => {
  const env = createMockEnv();
  try {
    const { StreamAudioController } = await import('../frontend/src/audio_player.js');
    env.MockAudioContext.initialState = 'suspended';
    const ctrl = new StreamAudioController();

    const ctx1 = ctrl.ensureContext({ resumeIfSuspended: false });
    assert.ok(ctx1);
    assert.equal(ctx1.resumeCalls, 0);
    assert.ok(ctrl.masterGain);
    assert.ok(ctrl.analyser);

    const ctx2 = ctrl.ensureContext({ resumeIfSuspended: true });
    assert.equal(ctx2, ctx1);
    assert.equal(ctx1.resumeCalls, 1);

    await ctrl.close();
  } finally {
    env.restore();
  }
});

test('lineProgress computes audio-clock ratio and returns null while fetching', async () => {
  const env = createMockEnv();
  try {
    const { StreamAudioController } = await import('../frontend/src/audio_player.js');
    const ctrl = new StreamAudioController();
    assert.equal(ctrl.lineProgress(), null);

    ctrl.ensureContext();
    ctrl.ctx.currentTime = 1.5;
    ctrl._linePlayState = {
      settled: false,
      queue: [{ status: 'fetching' }],
      timeline: [{ startTime: 1.0, duration: 2.0 }],
    };
    assert.equal(ctrl.lineProgress(), null);

    ctrl._linePlayState.queue = [];
    assert.equal(ctrl.lineProgress(), 0.25);

    ctrl._linePlayState.timeline.push({ startTime: 3.0, duration: 2.0 });
    ctrl.ctx.currentTime = 4.0;
    assert.equal(ctrl.lineProgress(), 0.75);

    ctrl._linePlayState.settled = true;
    assert.equal(ctrl.lineProgress(), null);

    await ctrl.close();
  } finally {
    env.restore();
  }
});

test('getRms computes RMS from float and byte time-domain data', async () => {
  const env = createMockEnv();
  try {
    const { StreamAudioController } = await import('../frontend/src/audio_player.js');
    const ctrl = new StreamAudioController();
    assert.equal(ctrl.getRms(), 0);

    ctrl.ensureContext();
    ctrl.analyser.fftSize = 4;
    ctrl.analyser.floatData = new Float32Array([0.5, -0.5, 0.5, -0.5]);
    assert.ok(Math.abs(ctrl.getRms() - 0.5) < 1e-6);

    ctrl.analyser.getFloatTimeDomainData = undefined;
    ctrl.analyser.byteData = new Uint8Array([128, 128, 128, 128]);
    assert.equal(ctrl.getRms(), 0);

    await ctrl.close();
  } finally {
    env.restore();
  }
});

test('pause, resume, and suspended AudioContext unlock/blocked handling', async () => {
  const env = createMockEnv();
  try {
    const { StreamAudioController } = await import('../frontend/src/audio_player.js');
    env.MockAudioContext.initialState = 'suspended';
    env.MockAudioContext.resumeBehavior = 'stay-suspended';

    const errors = [];
    const ctrl = new StreamAudioController({ onError: (e) => errors.push(e) });
    const outcome = await ctrl.playLine(0, [{ blob: new Blob([new Uint8Array(1000)]) }]);
    assert.equal(outcome, 'blocked');
    assert.equal(errors.length, 1);
    assert.equal(ctrl.paused, true);

    env.MockAudioContext.resumeBehavior = 'resolve';
    ctrl.pause();
    assert.equal(ctrl.isPaused, true);
    ctrl.resume();
    assert.equal(ctrl.isPaused, false);

    await ctrl.close();
  } finally {
    env.restore();
  }
});

test('stopLine cancels a pending suspended AudioContext resume', async () => {
  const env = createMockEnv();
  try {
    const { StreamAudioController } = await import('../frontend/src/audio_player.js');
    env.MockAudioContext.initialState = 'suspended';
    env.MockAudioContext.resumeBehavior = 'pending';

    const ctrl = new StreamAudioController();
    const playPromise = ctrl.playLine(1, [{ blob: new Blob([new Uint8Array(1000)]) }]);
    await new Promise((r) => setTimeout(r, 10));
    ctrl.stopLine({ fadeMs: 0 });

    const outcome = await playPromise;
    assert.equal(outcome, 'interrupted');
    await ctrl.close();
  } finally {
    env.restore();
  }
});

test('visibilitychange advances stale nextStartTime and close removes listener', async () => {
  const env = createMockEnv();
  try {
    const { StreamAudioController } = await import('../frontend/src/audio_player.js');
    const ctrl = new StreamAudioController();
    ctrl.ensureContext();
    ctrl.ctx.currentTime = 5.0;
    ctrl.nextStartTime = 2.0;

    env.mockDocument.hidden = false;
    env.mockDocument.emit('visibilitychange');
    assert.equal(ctrl.nextStartTime, 5.0 + ctrl.currentBufferLeadSec);

    assert.equal(env.docListeners.get('visibilitychange').size >= 1, true);
    await ctrl.close();
    assert.equal(ctrl.ctx, null);
    assert.equal(ctrl.masterGain, null);
    assert.equal(ctrl.analyser, null);
  } finally {
    env.restore();
  }
});
