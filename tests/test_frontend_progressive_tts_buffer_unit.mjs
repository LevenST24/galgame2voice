import test from 'node:test';
import assert from 'node:assert/strict';

function createMockEnv() {
  class MockAudioParam {
    constructor(initial = 1) {
      this.value = initial;
    }
    setValueAtTime(v) { this.value = v; }
    linearRampToValueAtTime(v) { this.value = v; }
    cancelScheduledValues() {}
  }

  class MockGainNode {
    constructor() { this.gain = new MockAudioParam(1); }
    connect() {}
    disconnect() {}
  }

  class MockBufferSourceNode {
    constructor() {
      this.buffer = null;
      this.onended = null;
      this.startedAt = null;
      this.stopped = false;
    }
    connect() {}
    disconnect() {}
    start(when = 0) { this.startedAt = when; }
    stop() { this.stopped = true; }
  }

  class MockAudioContext {
    constructor() {
      this.state = 'running';
      this.currentTime = 0;
      this.destination = {};
      this.sources = [];
    }
    addEventListener() {}
    createGain() { return new MockGainNode(); }
    createAnalyser() { return { fftSize: 256, smoothingTimeConstant: 0.6, connect() {} }; }
    createBufferSource() {
      const s = new MockBufferSourceNode();
      this.sources.push(s);
      return s;
    }
    async decodeAudioData(buf) {
      return { duration: buf?.byteLength ? buf.byteLength / 1000 : 1.0 };
    }
    async resume() { this.state = 'running'; }
    async suspend() { this.state = 'suspended'; }
    async close() { this.state = 'closed'; }
  }

  const prevWindow = Object.getOwnPropertyDescriptor(globalThis, 'window');
  const prevDocument = Object.getOwnPropertyDescriptor(globalThis, 'document');
  const prevNavigator = Object.getOwnPropertyDescriptor(globalThis, 'navigator');
  const prevFetch = Object.getOwnPropertyDescriptor(globalThis, 'fetch');

  const makeResp = (byteLength, ok = true, status = 200) => ({
    ok,
    status,
    headers: { get: () => null },
    clone() { return makeResp(byteLength, ok, status); },
    blob: async () => new Blob([new Uint8Array(byteLength)]),
    arrayBuffer: async () => new ArrayBuffer(byteLength),
  });

  let fetchImpl = async () => makeResp(1000);

  Object.defineProperty(globalThis, 'window', { value: { AudioContext: MockAudioContext }, configurable: true, writable: true });
  Object.defineProperty(globalThis, 'document', { value: { hidden: false, addEventListener() {}, removeEventListener() {} }, configurable: true, writable: true });
  Object.defineProperty(globalThis, 'navigator', { value: {}, configurable: true, writable: true });
  Object.defineProperty(globalThis, 'fetch', {
    value: (...args) => fetchImpl(...args),
    configurable: true,
    writable: true,
  });

  return {
    setFetch(fn) { fetchImpl = fn; },
    restore() {
      for (const [key, desc] of [
        ['window', prevWindow],
        ['document', prevDocument],
        ['navigator', prevNavigator],
        ['fetch', prevFetch],
      ]) {
        if (desc) Object.defineProperty(globalThis, key, desc);
        else delete globalThis[key];
      }
    },
  };
}

test('progressive queue preserves chunk order even when later chunk resolves first', async () => {
  const env = createMockEnv();
  try {
    const { StreamAudioController } = await import('../frontend/src/audio_player.js');
    const ctrl = new StreamAudioController();
    ctrl.ensureContext();

    let resolveFirst;
    const firstGate = new Promise((r) => { resolveFirst = r; });

    env.setFetch(async (url) => {
      if (String(url).includes('chunk0')) {
        await firstGate;
        return { ok: true, status: 200, headers: { get: () => null }, clone() { return this; }, blob: async () => new Blob([new Uint8Array(1000)]), arrayBuffer: async () => new ArrayBuffer(1000) };
      }
      return { ok: true, status: 200, headers: { get: () => null }, clone() { return this; }, blob: async () => new Blob([new Uint8Array(2000)]), arrayBuffer: async () => new ArrayBuffer(2000) };
    });

    const playPromise = ctrl.playLine(0, ['/audio/chunk0.wav', '/audio/chunk1.wav'], { cacheResult: false });
    await new Promise((r) => setTimeout(r, 15));
    // chunk1 resolved first, but chunk0 is still fetching so nothing is scheduled yet
    assert.equal(ctrl.ctx.sources.length, 0);

    resolveFirst();
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(ctrl.ctx.sources.length, 2);
    assert.equal(ctrl.ctx.sources[0].buffer.duration, 1.0);
    assert.equal(ctrl.ctx.sources[1].buffer.duration, 2.0);
    assert.ok(ctrl.ctx.sources[1].startedAt > ctrl.ctx.sources[0].startedAt);

    for (const src of ctrl.ctx.sources) src.onended?.();
    const outcome = await playPromise;
    assert.equal(outcome, 'ended');
    await ctrl.close();
  } finally {
    env.restore();
  }
});

test('chunk gaps and decode failures are skipped while remaining chunks play', async () => {
  const env = createMockEnv();
  try {
    const { StreamAudioController } = await import('../frontend/src/audio_player.js');
    const ctrl = new StreamAudioController();
    ctrl.ensureContext();

    env.setFetch(async (url) => {
      if (String(url).includes('bad')) {
        return { ok: false, status: 404, headers: { get: () => null }, clone() { return this; }, blob: async () => new Blob([]), arrayBuffer: async () => new ArrayBuffer(0) };
      }
      return { ok: true, status: 200, headers: { get: () => null }, clone() { return this; }, blob: async () => new Blob([new Uint8Array(1000)]), arrayBuffer: async () => new ArrayBuffer(1000) };
    });

    const playPromise = ctrl.playLine(0, ['', '/audio/bad.wav', '/audio/good.wav'], { cacheResult: false });
    await new Promise((r) => setTimeout(r, 20));
    assert.equal(ctrl.ctx.sources.length, 1);

    ctrl.ctx.sources[0].onended?.();
    const outcome = await playPromise;
    assert.equal(outcome, 'ended');
    await ctrl.close();
  } finally {
    env.restore();
  }
});

test('all-failed chunks return failed/timeout/network appropriately', async () => {
  const env = createMockEnv();
  try {
    const { StreamAudioController } = await import('../frontend/src/audio_player.js');
    const ctrl = new StreamAudioController();
    ctrl.ensureContext();

    env.setFetch(async () => ({ ok: false, status: 404, arrayBuffer: async () => new ArrayBuffer(0) }));
    assert.equal(await ctrl.playLine(0, ['/audio/missing.wav'], { cacheResult: false }), 'failed');
    assert.equal(await ctrl.playLine(0, [], { cacheResult: false }), 'failed');

    await ctrl.close();
  } finally {
    env.restore();
  }
});

test('prefetchAudio deduplicates, evicts LRU beyond 8, and playLine consumes prefetched buffer', async () => {
  const env = createMockEnv();
  try {
    const { StreamAudioController } = await import('../frontend/src/audio_player.js');
    const ctrl = new StreamAudioController();

    // Without ctx, prefetchAudio returns null
    assert.equal(await ctrl.prefetchAudio('/audio/a.wav'), null);

    ctrl.ensureContext();
    let fetchCount = 0;
    env.setFetch(async () => {
      fetchCount++;
      return { ok: true, status: 200, headers: { get: () => null }, clone() { return this; }, blob: async () => new Blob([new Uint8Array(1000)]), arrayBuffer: async () => new ArrayBuffer(1000) };
    });

    // Deduplicate concurrent prefetch
    const [b1, b2] = await Promise.all([
      ctrl.prefetchAudio('/audio/dup.wav'),
      ctrl.prefetchAudio('/audio/dup.wav'),
    ]);
    assert.ok(b1);
    assert.equal(b1, b2);
    assert.equal(fetchCount, 1);

    // LRU eviction beyond _maxPrefetchedBuffers (8)
    for (let i = 0; i < 9; i++) {
      await ctrl.prefetchAudio(`/audio/lru-${i}.wav`);
    }
    assert.equal(ctrl._prefetchedBuffers.size, 8);
    assert.equal(ctrl._prefetchedBuffers.has('/audio/dup.wav'), false);

    // playLine consumes prefetched buffer with fetchDecodeMs === 0
    let startInfo = null;
    const playPromise = ctrl.playLine(0, ['/audio/lru-8.wav'], {
      cacheResult: true,
      onStart: (info) => { startInfo = info; },
    });
    await new Promise((r) => setTimeout(r, 20));
    ctrl.ctx.currentTime = 1.0;
    await new Promise((r) => setTimeout(r, 40));
    assert.equal(startInfo?.fetchDecodeMs, 0);

    for (const src of ctrl.ctx.sources) src.onended?.();
    assert.equal(await playPromise, 'ended');

    ctrl.interrupt(0);
    assert.equal(ctrl._prefetchedBuffers.size, 0);
    assert.equal(ctrl.nextStartTime, 0);
    await ctrl.close();
  } finally {
    env.restore();
  }
});
