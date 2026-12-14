import assert from 'node:assert/strict';
import { test, beforeEach, afterEach } from 'node:test';
import { StreamAudioController } from '../frontend/src/audio_player.js';
import { clearMemAudioCache, getCachedAudioBlob, putCachedAudioBlob } from '../frontend/src/cache.js';
import { createLinePlayer } from '../frontend/src/adv/line_player.js';

const tick = (ms = 0) => new Promise((resolve) => setTimeout(resolve, ms));
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
};
const wavBlob = (label = 'valid audio') => new Blob([label], { type: 'audio/wav' });

class AudioContextMock {
  state = 'running';
  currentTime = 0;
  destination = {};
  sources = [];
  decoded = [];
  createGain() {
    return {
      gain: { value: 1, setValueAtTime() {}, cancelScheduledValues() {}, linearRampToValueAtTime() {} },
      connect() {},
      disconnect() {},
    };
  }
  createBufferSource() {
    const source = {
      buffer: null,
      connect() {},
      disconnect() {},
      start() {},
      stop() {},
      finish() { this.onended?.(); },
    };
    this.sources.push(source);
    return source;
  }
  async decodeAudioData(buffer) {
    const text = new TextDecoder().decode(buffer);
    this.decoded.push(text);
    if (text.startsWith('corrupt')) throw new DOMException('bad audio', 'EncodingError');
    return { duration: 1, label: text };
  }
  async suspend() { this.state = 'suspended'; }
  async resume() { this.state = 'running'; }
  async close() { this.state = 'closed'; }
}

function createFakeClock() {
  let now = 0;
  let seq = 0;
  const timers = new Map();
  return {
    now: () => now,
    setTimeout(fn, ms) { const id = ++seq; timers.set(id, { fn, due: now + Math.max(0, ms) }); return id; },
    clearTimeout(id) { timers.delete(id); },
    tick(ms) {
      now += ms;
      for (;;) {
        let next = null;
        for (const [id, item] of timers) {
          if (item.due <= now && (!next || item.due < next.due)) next = { id, ...item };
        }
        if (!next) break;
        timers.delete(next.id);
        next.fn();
      }
    },
  };
}

let fetched;
const controllers = [];
const savedGlobals = {};

beforeEach(() => {
  savedGlobals.window = globalThis.window;
  savedGlobals.fetch = globalThis.fetch;
  savedGlobals.caches = globalThis.caches;
  clearMemAudioCache();
  fetched = [];
  globalThis.window = { AudioContext: AudioContextMock };
  globalThis.fetch = async (url, options = {}) => {
    fetched.push({ url, signal: options.signal });
    return new Response(wavBlob(`valid:${url}`));
  };
});

afterEach(async () => {
  for (const ctl of controllers.splice(0)) await ctl.close();
  clearMemAudioCache();
  globalThis.window = savedGlobals.window;
  globalThis.fetch = savedGlobals.fetch;
  globalThis.caches = savedGlobals.caches;
});

function makeAudio(options = {}) {
  const ctl = new StreamAudioController({ fetchTimeoutMs: 500, ...options });
  controllers.push(ctl);
  return ctl;
}

test('prefetchAudio skips offline demo URLs and skips when AudioContext is unavailable or closed', async () => {
  const ctl = makeAudio();
  // No AudioContext yet: must NOT implicitly construct one or fetch
  assert.equal(await ctl.prefetchAudio('/audio/cache/no-ctx.wav'), null);
  assert.equal(ctl.ctx, null);
  assert.equal(fetched.length, 0);

  ctl.ensureContext();
  // Demo audio URLs must always be bypassed
  assert.equal(await ctl.prefetchAudio('/static/demo/line_01.wav'), null);
  assert.equal(await ctl.prefetchAudio('http://localhost:8080/static/demo/line_02.wav'), null);
  assert.equal(await ctl.prefetchAudio(''), null);
  assert.equal(fetched.length, 0);

  // Closed AudioContext must be skipped
  await ctl.close();
  assert.equal(await ctl.prefetchAudio('/audio/cache/after-close.wav'), null);
  assert.equal(fetched.length, 0);
});

test('prefetchAudio deduplicates in-flight fetches per URL and warms playLine with zero extra fetch/decode', async () => {
  const gate = deferred();
  globalThis.fetch = async (url, options = {}) => {
    fetched.push({ url, signal: options.signal });
    await gate.promise;
    return new Response(wavBlob(`valid:${url}`));
  };

  const ctl = makeAudio();
  ctl.ensureContext();
  const url = '/audio/cache/next-line.wav';

  const p1 = ctl.prefetchAudio(url);
  const p2 = ctl.prefetchAudio(url);
  assert.equal(p1, p2, 'concurrent prefetchAudio calls for the same URL share one promise');
  await tick();
  assert.equal(fetched.length, 1, 'only one network fetch started');

  gate.resolve();
  const buf = await p1;
  assert.equal(buf?.label, `valid:${url}`);
  assert.equal(ctl.ctx.decoded.length, 1);
  // cache.js L1 LRU is also populated
  assert.equal(await (await getCachedAudioBlob(url))?.text(), `valid:${url}`);

  // Playing the prefetched line reuses the pre-decoded AudioBuffer immediately (0 fetch, 0 decode)
  const playPromise = ctl.playLine(1, [url]);
  await tick();
  assert.equal(fetched.length, 1, 'playLine did not re-fetch prefetched URL');
  assert.equal(ctl.ctx.decoded.length, 1, 'playLine did not re-decode prefetched URL');
  assert.equal(ctl.ctx.sources.length, 1);
  assert.equal(ctl.ctx.sources[0].buffer.label, `valid:${url}`);
  ctl.ctx.sources[0].finish();
  assert.equal(await playPromise, 'ended');
});

test('prefetchAudio invalidates its pre-decoded buffer when cache.js is cleared or overwritten', async () => {
  const ctl = makeAudio();
  ctl.ensureContext();
  const url = '/audio/cache/stale-check.wav';
  await ctl.prefetchAudio(url);
  assert.equal(ctl.ctx.decoded.length, 1);

  await putCachedAudioBlob(url, wavBlob('valid:repaired'));
  const playPromise = ctl.playLine(0, [url]);
  await tick();
  assert.equal(ctl.ctx.decoded.length, 2, 'overwritten cache entry triggers fresh decode');
  assert.equal(ctl.ctx.sources[0].buffer.label, 'valid:repaired');
  ctl.ctx.sources[0].finish();
  assert.equal(await playPromise, 'ended');
});

test('prefetchAudio silently swallows network, HTTP, and decode failures without invoking onError', async () => {
  const errors = [];
  const ctl = makeAudio({ onError: (err) => errors.push(err) });
  ctl.ensureContext();

  globalThis.fetch = async () => new Response('not found', { status: 404 });
  assert.equal(await ctl.prefetchAudio('/audio/cache/missing.wav'), null);

  globalThis.fetch = async () => { throw new Error('network down'); };
  assert.equal(await ctl.prefetchAudio('/audio/cache/offline.wav'), null);

  globalThis.fetch = async () => new Response(wavBlob('corrupt bytes'));
  assert.equal(await ctl.prefetchAudio('/audio/cache/corrupt.wav'), null);

  assert.deepEqual(errors, [], 'prefetch errors must never surface to onError');
});

test('prefetchAudio aborts cleanly on external signal, stopLine, and interrupt', async () => {
  globalThis.fetch = (url, options = {}) => {
    fetched.push({ url, signal: options.signal });
    return new Promise(() => {});
  };
  const ctl = makeAudio();
  ctl.ensureContext();

  // 1. External AbortSignal
  const ac = new AbortController();
  const pExt = ctl.prefetchAudio('/audio/cache/ext-abort.wav', { signal: ac.signal });
  await tick();
  assert.equal(fetched.at(-1).signal.aborted, false);
  ac.abort();
  assert.equal(await pExt, null);
  assert.equal(fetched.at(-1).signal.aborted, true);

  // 2. stopLine() aborts in-flight prefetch even when no line is actively playing
  const pStop = ctl.prefetchAudio('/audio/cache/stop-abort.wav');
  await tick();
  assert.equal(fetched.at(-1).signal.aborted, false);
  ctl.stopLine({ fadeMs: 0 });
  assert.equal(await pStop, null);
  assert.equal(fetched.at(-1).signal.aborted, true);

  // 3. interrupt() aborts in-flight prefetch and clears decoded cache
  const pInt = ctl.prefetchAudio('/audio/cache/int-abort.wav');
  await tick();
  ctl.interrupt(0);
  assert.equal(await pInt, null);
  assert.equal(fetched.at(-1).signal.aborted, true);
});

test('line_player prefetches next-line ready audio once and aborts cleanly on reset / turn switch', async () => {
  const clock = createFakeClock();
  const prefetches = [];
  let cancelCalls = 0;
  const stops = [];
  let resolvePlay = null;
  const voice = {
    play(_idx, _chunks) {
      return new Promise((r) => { resolvePlay = r; });
    },
    stop(opts) {
      stops.push(opts);
      resolvePlay?.('interrupted');
      resolvePlay = null;
    },
    prefetchAudio(url, { signal } = {}) {
      prefetches.push({ url, signal });
      return Promise.resolve(null);
    },
    cancelPrefetch() {
      cancelCalls += 1;
    },
  };

  const player = createLinePlayer({ clock, voice });
  const line0 = { index: 0, zh: '第一句', ja: '一', emotion: 'gentle', act: {} };
  const line1 = { index: 1, zh: '第二句', ja: '二', emotion: 'happy', act: {} };
  const line2 = { index: 2, zh: '第三句', ja: '三', emotion: 'happy', act: {} };

  player.startTurn('t1');
  cancelCalls = 0;
  player.setLineAudio('t1', 0, { status: 'ready', chunks: [{ audio_url: '/audio/l0.wav' }] });
  player.pushLine('t1', line0);
  player.pushLine('t1', line1);
  player.pushLine('t1', line2);
  assert.equal(prefetches.length, 0, 'no prefetch until line 1 audio is ready');

  // Line 2 arriving early must NOT trigger prefetch while still on line 0
  player.setLineAudio('t1', 2, { status: 'ready', chunks: [{ audio_url: '/audio/l2.wav' }] });
  assert.equal(prefetches.length, 0, 'only cursor + 1 is prefetched');

  // Line 1 arriving while line 0 plays triggers prefetch ONCE
  player.setLineAudio('t1', 1, { status: 'ready', chunks: [{ audio_url: '/audio/l1.wav' }] });
  assert.deepEqual(prefetches.map((p) => p.url), ['/audio/l1.wav']);
  assert.equal(prefetches[0].signal.aborted, false);

  // Duplicate setLineAudio for line 1 does not prefetch again
  player.setLineAudio('t1', 1, { status: 'ready', chunks: [{ audio_url: '/audio/l1.wav' }] });
  assert.equal(prefetches.length, 1);

  // Advancing early from line 0 -> line 1 preserves line 1's prefetch and starts prefetching line 2
  clock.tick(200);
  player.advance();
  assert.equal(stops.at(-1)?.keepPrefetch, true);
  assert.equal(prefetches[0].signal.aborted, false);
  assert.deepEqual(prefetches.map((p) => p.url), ['/audio/l1.wav', '/audio/l2.wav']);

  // Reset (e.g., session switch) aborts active prefetch signal and calls cancelPrefetch
  player.reset();
  assert.equal(prefetches[1].signal.aborted, true);
  assert.equal(cancelCalls, 1);
});

test('line_player skips prefetch when voiceEnabled is false or skip is active', () => {
  const clock = createFakeClock();
  const prefetches = [];
  const voice = {
    play() { return new Promise(() => {}); },
    stop() {},
    prefetchAudio(url) { prefetches.push(url); return Promise.resolve(null); },
  };
  const player = createLinePlayer({ clock, voice, settings: { voiceEnabled: false } });
  player.startTurn('t-muted');
  player.setLineAudio('t-muted', 0, { status: 'ready', chunks: [{ audio_url: '/audio/m0.wav' }] });
  player.setLineAudio('t-muted', 1, { status: 'ready', chunks: [{ audio_url: '/audio/m1.wav' }] });
  player.pushLine('t-muted', { index: 0, zh: '静音句', ja: '', emotion: 'gentle', act: {} });
  player.pushLine('t-muted', { index: 1, zh: '下一句', ja: '', emotion: 'gentle', act: {} });
  assert.deepEqual(prefetches, []);
});
