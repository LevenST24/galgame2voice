import assert from 'node:assert/strict';
import { test, afterEach } from 'node:test';
import { StreamAudioController, streamAudioController } from '../frontend/src/audio_player.js';
import { initAudioPlayerUi } from '../frontend/src/controllers/audio_player_ui.js';
import { mountAdv } from '../frontend/src/adv/adv_app.js';
import { createBacklog } from '../frontend/src/adv/backlog.js';
import { clearMemAudioCache, loadAudioBlob, putCachedAudioBlob } from '../frontend/src/cache.js';
import { streamChat } from '../frontend/src/ai.js';
import { startListening, stopListening } from '../frontend/src/voice.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

const tick = (ms = 0) => new Promise(resolve => setTimeout(resolve, ms));
const deferred = () => { let resolve; const promise = new Promise(r => { resolve = r; }); return { promise, resolve }; };
const blob = () => new Blob([new Uint8Array([1, 2, 3])], { type: 'audio/wav' });
class AudioContextMock {
  state = 'running'; currentTime = 0; destination = {}; sources = []; resumes = 0; listeners = [];
  addEventListener(type, fn) { if (type === 'statechange') this.listeners.push(fn); }
  setState(state) { this.state = state; this.listeners.forEach(fn => fn({ type: 'statechange' })); }
  createGain() { return { gain: { value: 1, setValueAtTime() {}, cancelScheduledValues() {}, linearRampToValueAtTime() {} }, connect() {}, disconnect() {} }; }
  createBufferSource() {
    const source = { connect() {}, disconnect() {}, start(time) { this.time = time; }, stop() {}, finish() { this.onended?.(); } };
    this.sources.push(source); return source;
  }
  async decodeAudioData() { return { duration: 1 }; }
  async suspend() { this.state = 'suspended'; }
  async resume() { this.resumes++; this.state = 'running'; }
  async close() { this.state = 'closed'; }
}
const players = [];
function player(options = {}) {
  globalThis.window = { AudioContext: AudioContextMock };
  globalThis.fetch = async () => new Response(blob());
  const p = new StreamAudioController({ fetchTimeoutMs: 40, ...options });
  players.push(p); p.ensureContext(); return p;
}
afterEach(async () => {
  for (const p of players.splice(0)) await p.close();
  clearMemAudioCache(); delete globalThis.caches;
});

test('line start notification waits for audio data and fires once for the first scheduled source', async () => {
  const p = player({ fetchTimeoutMs: 500 });
  const input = deferred();
  const started = deferred();
  let starts = 0;
  globalThis.fetch = async () => { await input.promise; return new Response(blob()); };
  const pending = p.playLine(0, ['/notify-0.wav', '/notify-1.wav'], { onStart: () => { starts++; started.resolve(); } });
  await tick();
  assert.equal(starts, 0);
  input.resolve();
  await tick();
  p.ctx.currentTime = 1;
  let deadline;
  try { await Promise.race([started.promise, new Promise((_, reject) => {
    deadline = setTimeout(() => reject(new Error('No line start notification')), 1000);
  })]); } finally { clearTimeout(deadline); }
  assert.equal(starts, 1);
  assert.equal(p.ctx.sources.length, 2);
  p.ctx.sources.forEach(source => source.finish());
  assert.equal(await pending, 'ended');
});

test('line progress follows the audio clock once every chunk is scheduled', async () => {
  const p = player();
  const pending = p.playLine(0, ['/progress-0.wav', '/progress-1.wav']);
  assert.equal(p.lineProgress(), null, 'the length is unknown before the chunks are decoded');
  await tick();
  const [first, second] = p.ctx.sources;
  p.ctx.currentTime = first.time + 0.5;
  assert.equal(p.lineProgress(), 0.25);
  p.ctx.currentTime = second.time + 1;
  assert.equal(p.lineProgress(), 1);
  p.ctx.sources.forEach(source => source.finish());
  assert.equal(await pending, 'ended');
  assert.equal(p.lineProgress(), null);
});

for (const state of ['running', 'suspended', 'interrupted']) {
  test(`line text waits for the audio clock while its context is ${state}`, async () => {
    const p = player({ fetchTimeoutMs: 500 });
    const started = deferred();
    let starts = 0;
    const pending = p.playLine(0, ['/clock-gated.wav'], { onStart: () => { starts++; started.resolve(); } });
    await tick();
    assert.equal(p.ctx.sources.length, 1);
    p.ctx.state = state;
    await tick(50);
    assert.equal(starts, 0, 'elapsed wall time is not evidence that sound has started');
    p.ctx.state = 'running';
    p.ctx.currentTime = p.ctx.sources[0].time / 2;
    await tick(30);
    assert.equal(starts, 0, 'resuming before the scheduled audio time cannot release text');
    p.ctx.currentTime = p.ctx.sources[0].time;
    let deadline;
    try {
      await Promise.race([started.promise, new Promise((_, reject) => {
        deadline = setTimeout(() => reject(new Error('Audio clock reached playback without a start notification')), 1000);
      })]);
    } finally { clearTimeout(deadline); }
    assert.equal(starts, 1);
    p.ctx.sources[0].finish();
    assert.equal(await pending, 'ended');
  });
}

for (const action of ['stopLine', 'interrupt', 'close']) {
  test(`${action} cancels line preparation before AudioContext resume completes`, async () => {
    const p = player({ fetchTimeoutMs: 500 });
    const context = p.ctx;
    const resumed = deferred();
    context.state = 'suspended';
    context.resume = async () => { await resumed.promise; if (context.state !== 'closed') context.state = 'running'; };
    const fetched = [];
    globalThis.fetch = async url => { fetched.push(url); return new Response(blob()); };
    const pending = p.playLine(0, ['/old-unlock.wav']);
    await tick();
    if (action === 'stopLine') p.stopLine({ fadeMs: 0 });
    else if (action === 'interrupt') p.interrupt(0);
    else await p.close();
    resumed.resolve(); await tick(5);
    context.sources.forEach(source => source.finish());
    assert.equal(await pending, 'interrupted');
    assert.deepEqual(fetched, [], 'a cancelled preparation must not start downloading after resume');
    assert.equal(context.sources.length, 0);
  });
}

test('a newer line wins when AudioContext resume calls complete out of order', async () => {
  const p = player({ fetchTimeoutMs: 500 });
  const firstResume = deferred(), nextResume = deferred();
  const context = p.ctx; context.state = 'suspended';
  let resumes = 0;
  context.resume = async () => {
    await (++resumes === 1 ? firstResume.promise : nextResume.promise);
    context.state = 'running';
  };
  const fetched = [];
  globalThis.fetch = async url => { fetched.push(url); return new Response(blob()); };
  const old = p.playLine(0, ['/old-unlock.wav']);
  const current = p.playLine(1, ['/current-unlock.wav']);
  nextResume.resolve(); await tick(5);
  firstResume.resolve(); await tick(5);
  context.sources.forEach(source => source.finish());
  assert.equal(await old, 'interrupted');
  assert.equal(await current, 'ended');
  assert.deepEqual(fetched, ['/current-unlock.wav']);
  assert.equal(resumes, 2, 'each owned preparation makes one bounded resume attempt');
});

test('stopping a line releases its caller even when AudioContext resume never resolves', async () => {
  const p = player(); p.ctx.state = 'suspended';
  p.ctx.resume = () => new Promise(() => {});
  let outcome;
  const pending = p.playLine(0, ['/never-unlocked.wav']).then(value => { outcome = value; });
  p.stopLine({ fadeMs: 0 }); await tick();
  assert.equal(outcome, 'interrupted');
  await pending;
  assert.equal(p._linePlayState, null);
  assert.equal(p.ctx.sources.length, 0);
});

test('a later line still reports a decode error after an earlier line failed', async () => {
  const errors = [];
  const p = player({ onError: error => errors.push(error) });
  p.ctx.decodeAudioData = async () => { throw new DOMException('Unable to decode audio data', 'EncodingError'); };
  assert.equal(await p.playLine(0, ['/first-bad.wav']), 'failed');
  assert.equal(errors.length, 1);
  assert.equal(errors[0].code, 'AUDIO_DECODE_FAILED');
  assert.equal(await p.playLine(1, ['/second-bad.wav']), 'failed');
  assert.equal(errors.length, 2);
});
test('one line reports a decode error only once', async () => {
  const errors = [];
  const p = player({ onError: error => errors.push(error) });
  p.ctx.decodeAudioData = async () => { throw new DOMException('Unable to decode audio data', 'EncodingError'); };
  assert.equal(await p.playLine(0, ['/bad-a.wav', '/bad-b.wav']), 'failed');
  assert.equal(errors.length, 1);
  assert.equal(errors[0].code, 'AUDIO_DECODE_FAILED');
});
test('a refused line playback reports a browser recovery hint without fetching audio', async () => {
  const errors = [], fetched = [];
  const p = player({ onError: error => errors.push(error) }); p.ctx.state = 'suspended';
  p.ctx.resume = async () => { throw new Error('gesture required'); };
  globalThis.fetch = async url => { fetched.push(url); return new Response(blob()); };
  assert.equal(await p.playLine(0, ['/blocked-line.wav']), 'blocked');
  assert.equal(p._linePlayState, null);
  assert.equal(errors.length, 1);
  assert.match(errors[0].message, /浏览器.*记录.*语音/);
  assert.deepEqual(fetched, []);
});

test('playLine resumes an interrupted AudioContext before scheduling chunks', async () => {
  const p = player({ fetchTimeoutMs: 500 }); p.ctx.state = 'interrupted';
  const pending = p.playLine(0, ['/interrupted-line.wav']); await tick();
  assert.equal(p.ctx.resumes, 1); p.ctx.sources[0].finish(); assert.equal(await pending, 'ended');
});
test('returning to foreground resumes an interrupted AudioContext unless paused', () => {
  const prevDoc = globalThis.document, doc = globalThis.document = fakeDocument();
  try {
    const p = player(); p.ctx.state = 'interrupted'; p.isPaused = true;
    doc.dispatchEvent({ type: 'visibilitychange' }); assert.equal(p.ctx.resumes, 0);
    p.isPaused = false; doc.dispatchEvent({ type: 'visibilitychange' }); assert.equal(p.ctx.resumes, 1);
  } finally { if (prevDoc === undefined) delete globalThis.document; else globalThis.document = prevDoc; }
});
test('audioSession switches to playback in playLine and play-and-record only while recording', async () => {
  const prevNav = Object.getOwnPropertyDescriptor(globalThis, 'navigator'), audioSession = { type: 'auto' };
  let recog; Object.defineProperty(globalThis, 'navigator', { value: { audioSession }, configurable: true, writable: true });
  try {
    const p = player(); window.SpeechRecognition = class { constructor() { recog = this; } start() {} stop() {} };
    assert.equal(audioSession.type, 'auto');
    const pending = p.playLine(0, ['/silent-switch.wav']); await tick(); p.ctx.sources[0].finish(); await pending;
    assert.equal(audioSession.type, 'playback');
    assert.equal(startListening({ onText() {} }).ok, true); assert.equal(audioSession.type, 'play-and-record');
    stopListening(); assert.equal(audioSession.type, 'auto');
    assert.equal(startListening({ onText() {} }).ok, true); recog.onerror({ error: 'no-speech' }); assert.equal(audioSession.type, 'auto');
  } finally { stopListening(); if (prevNav) Object.defineProperty(globalThis, 'navigator', prevNav); else delete globalThis.navigator; }
});
test('stage capture touchend and stopPropagation child click unlock AudioContext unless running or paused', () => {
  const prevDoc = globalThis.document, doc = globalThis.document = fakeDocument(), root = doc.createElement('div');
  doc.body.appendChild(root); const p = player(); p.ctx.state = 'suspended';
  const app = mountAdv({ root }, {
    controller: { busy: false, on: () => () => {}, send: () => true, canRetry: () => false, retry() {}, stop() {} },
    audio: p, getSession: () => ({ id: 's', settings: {}, messages: [] }),
    fetchBackgrounds: async () => ({ backgrounds: [], works: [] }), raf: () => 1, cancelRaf() {}, matchMedia: () => ({ matches: false }),
  });
  try {
    const sendBtn = app.stage.stage.querySelector('.adv-player-send-btn');
    sendBtn.addEventListener('touchend', e => e.stopPropagation());
    sendBtn.click(); assert.equal(p.ctx.resumes, 1); sendBtn.click(); assert.equal(p.ctx.resumes, 1);
    p.ctx.state = 'interrupted'; p.isPaused = true; sendBtn.dispatchEvent({ type: 'touchend' }); assert.equal(p.ctx.resumes, 1);
    p.isPaused = false; sendBtn.dispatchEvent({ type: 'touchend' }); assert.equal(p.ctx.resumes, 2);
  } finally { app.unmount(); if (prevDoc === undefined) delete globalThis.document; else globalThis.document = prevDoc; }
});

test('an unresolved line resume reaches its deadline and clears playback ownership', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const p = player(); p.ctx.state = 'suspended';
  p.ctx.resume = () => new Promise(() => {});
  const pending = p.playLine(0, ['/never-unlocked.wav']);
  t.mock.timers.tick(1500);
  assert.equal(await pending, 'blocked');
  assert.equal(p._linePlayState, null);
  assert.equal(p.ctx.sources.length, 0);
});

test('an OS interruption that ends suspended mid-line resumes once and the line still ends', async () => {
  const p = player({ fetchTimeoutMs: 500 });
  const pending = p.playLine(0, ['/siri-midline.wav']); await tick();
  assert.equal(p.ctx.sources.length, 1);
  p.ctx.setState('interrupted');
  assert.equal(p.ctx.resumes, 0, 'resuming is refused while the interruption lasts');
  p.ctx.setState('suspended'); await tick();
  assert.equal(p.ctx.resumes, 1);
  assert.equal(p.ctx.state, 'running');
  p.ctx.sources[0].finish();
  assert.equal(await pending, 'ended');
});
test('a context still suspended after the interruption reports the hint and releases the line', async t => {
  const errors = [];
  const p = player({ fetchTimeoutMs: 500, onError: error => errors.push(error) });
  let outcome;
  p.playLine(0, ['/alarm-midline.wav']).then(value => { outcome = value; }); await tick();
  assert.equal(p.ctx.sources.length, 1);
  t.mock.timers.enable({ apis: ['setTimeout'] });
  p.ctx.resume = () => { p.ctx.resumes++; return new Promise(() => {}); };
  p.ctx.setState('suspended');
  t.mock.timers.tick(1500);
  for (let i = 0; i < 5; i++) await new Promise(resolve => setImmediate(resolve));
  assert.equal(p.ctx.resumes, 1);
  assert.equal(outcome, 'blocked', 'the line player shows the text and AUTO moves on');
  assert.equal(p._linePlayState, null);
  assert.equal(errors.length, 1);
  assert.match(errors[0].message, /浏览器尚未允许播放语音/);
});
test('statechange leaves a paused or replaced AudioContext alone', async () => {
  const p = player({ fetchTimeoutMs: 500 });
  const pending = p.playLine(0, ['/paused-midline.wav']); await tick();
  p.pause(); p.ctx.setState('suspended'); await tick();
  assert.equal(p.ctx.resumes, 0, 'a pause the player asked for is not undone');
  p.stopLine({ fadeMs: 0 }); assert.equal(await pending, 'interrupted');
  const old = p.ctx;
  await p.close(); p.ensureContext();
  const next = p.playLine(0, ['/replaced-context.wav']); await tick();
  old.setState('suspended'); await tick();
  assert.equal(old.resumes + p.ctx.resumes, 0, 'a closed context cannot wake the new one');
  p.ctx.sources[0].finish(); assert.equal(await next, 'ended');
});
test('a new interruption during resume does not mark the line blocked', async t => {
  const errors = [];
  const p = player({ fetchTimeoutMs: 500, onError: error => errors.push(error) });
  let outcome;
  const pending = p.playLine(0, ['/interrupted-again.wav']).then(value => (outcome = value)); await tick();
  t.mock.timers.enable({ apis: ['setTimeout'] });
  p.ctx.resume = () => { p.ctx.resumes++; p.ctx.setState('interrupted'); return Promise.reject(new Error('interrupted')); };
  p.ctx.setState('suspended');
  for (let i = 0; i < 5; i++) await new Promise(resolve => setImmediate(resolve));
  assert.equal(outcome, undefined, 'an active interruption is not a browser autoplay block');
  assert.notEqual(p._linePlayState, null);
  assert.equal(errors.length, 0);
  p.ctx.resume = async () => { p.ctx.resumes++; p.ctx.state = 'running'; };
  p.ctx.setState('suspended');
  for (let i = 0; i < 5; i++) await new Promise(resolve => setImmediate(resolve));
  assert.equal(p.ctx.state, 'running');
  p.ctx.sources[0].finish();
  assert.equal(await pending, 'ended');
});
test('a stale resume deadline cannot abort a newer resume attempt on the same line', async t => {
  const errors = [];
  const p = player({ fetchTimeoutMs: 500, onError: error => errors.push(error) });
  let outcome;
  const pending = p.playLine(0, ['/overlapping-resume.wav']).then(value => (outcome = value)); await tick();
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const first = deferred(), second = deferred();
  p.ctx.resume = () => { p.ctx.resumes++; return p.ctx.resumes === 1 ? first.promise : second.promise; };
  p.ctx.setState('suspended');
  t.mock.timers.tick(1000);
  p.ctx.setState('interrupted');
  t.mock.timers.tick(200);
  p.ctx.setState('suspended');
  t.mock.timers.tick(300);
  for (let i = 0; i < 5; i++) await new Promise(resolve => setImmediate(resolve));
  assert.equal(outcome, undefined, 'attempt #1 timing out at 1500 ms must not kill attempt #2');
  assert.notEqual(p._linePlayState, null);
  assert.equal(errors.length, 0);
  p.ctx.state = 'running'; second.resolve();
  for (let i = 0; i < 5; i++) await new Promise(resolve => setImmediate(resolve));
  p.ctx.sources[0].finish();
  assert.equal(await pending, 'ended');
});

test('cache storage failures cannot hang playback or caching', async () => {
  player(); const original = globalThis.setTimeout;
  globalThis.setTimeout = (fn, ms, ...args) => original(fn, ms === 1500 ? 10 : ms, ...args);
  try {
    window.caches = globalThis.caches = { open: () => new Promise(() => {}) };
    assert.ok((await loadAudioBlob('/fallback.wav', { timeoutMs: 100 })).size > 0);
    await putCachedAudioBlob('recording', blob());
  } finally { globalThis.setTimeout = original; }
});
test('stream HTTP errors cannot hang forever while reading their error body', async () => {
  let signal;
  globalThis.fetch = async (_url, options) => {
    signal = options.signal;
    return { ok: false, status: 500, json: () => new Promise(() => {}) };
  };
  const result = await new Promise(resolve => streamChat({ prompt: 'test', idleTimeoutMs: 10,
    onChunk() {}, onEnd: (_text, meta) => resolve(meta) }));
  assert.match(result.error, /超时/); assert.equal(signal.aborted, true);
});
test('final stream metadata retains repeated sentence URLs in order', async () => {
  const events = 'event: audio_chunk\ndata: {"audio_url":"/repeat.wav","sentence":"はい"}\n\n'
    + 'event: done\ndata: {"chinese":"好的好的","chunks":[{"audio_url":"/repeat.wav","sentence":"はい"},{"audio_url":"/repeat.wav","sentence":"はい"}]}\n\n';
  globalThis.fetch = async () => new Response(events);
  const result = await new Promise(resolve => streamChat({ prompt: 'test', onChunk() {},
    onEnd: (_text, meta) => resolve(meta) }));
  assert.deepEqual(result.audioUrls, ['/repeat.wav', '/repeat.wav']);
  assert.equal(result.chunks.length, 2);
});
test('voice spoken before an unmatched think close is not kept for replay', async () => {
  const events = 'event: audio_chunk\ndata: {"audio_url":"/draft.wav","sentence":"考え中"}\n\n'
    + 'event: line\ndata: {"index":0,"zh":"你好。","ja":"こんにちは。"}\n\n'
    + 'event: audio_chunk\ndata: {"audio_url":"/reply.wav","sentence":"こんにちは。","line":0}\n\n'
    + 'event: done\ndata: {"chinese":"你好。","chunks":[{"audio_url":"/reply.wav","sentence":"こんにちは。","line":0}]}\n\n';
  globalThis.fetch = async () => new Response(events);
  const result = await new Promise(resolve => streamChat({ prompt: 'test', onChunk() {},
    onEnd: (_text, meta) => resolve(meta) }));
  assert.deepEqual(result.audioUrls, ['/reply.wav']);
  assert.deepEqual(result.chunks.map(c => c.url), ['/reply.wav']);
});
test('the saved reply replaces streamed text the server did not keep', async () => {
  const events = 'event: text\ndata: {"delta_chinese":"好的，我会按照格式回复：\\n"}\n\n'
    + 'event: text\ndata: {"delta_chinese":"你好呀"}\n\n'
    + 'event: done\ndata: {"chinese":"你好呀","chunks":[]}\n\n';
  globalThis.fetch = async () => new Response(events);
  const shown = [];
  const text = await new Promise(resolve => streamChat({ prompt: 'test', onChunk: full => shown.push(full),
    onEnd: finalText => resolve(finalText) }));
  assert.equal(text, '你好呀');
  assert.equal(shown.at(-1), '你好呀');
});

const DECODE_FAILURE_TOAST = '这句语音无法解码，原有内容已保留。请检查语音服务后重试，文字聊天仍可继续。';

function gainNode() {
  return {
    gain: { value: 1, setValueAtTime() {}, cancelScheduledValues() {}, linearRampToValueAtTime() {} },
    connect() {},
    disconnect() {},
  };
}

function audioContextClass({ failDecode }) {
  return class {
    state = 'running';
    currentTime = 0;
    destination = {};
    createGain() { return gainNode(); }
    createAnalyser() {
      return { fftSize: 256, smoothingTimeConstant: 0.6, frequencyBinCount: 128, connect() {}, disconnect() {} };
    }
    createBufferSource() {
      const source = { buffer: null, connect() {}, disconnect() {}, start() {}, stop() {}, onended: null };
      return source;
    }
    async decodeAudioData() {
      if (failDecode) throw new DOMException('Unable to decode audio data', 'EncodingError');
      return { duration: 1 };
    }
    async resume() { this.state = 'running'; }
    async suspend() { this.state = 'suspended'; }
    async close() { this.state = 'closed'; }
  };
}

test('decode failure shows its own notice and does not offer a LOG retry', async () => {
  const previous = {
    window: globalThis.window,
    fetch: globalThis.fetch,
    document: globalThis.document,
  };
  const doc = fakeDocument();
  globalThis.document = doc;
  const toastRoot = doc.createElement('div');
  toastRoot.id = 'toastRoot';
  doc.body.appendChild(toastRoot);
  const fetches = [];
  globalThis.fetch = async url => {
    fetches.push(String(url));
    if (String(url).includes('down.wav')) return new Response('unavailable', { status: 500 });
    return new Response(new Uint8Array([0, 1, 2, 3]), { status: 200, headers: { 'Content-Type': 'audio/wav' } });
  };
  globalThis.window = { AudioContext: audioContextClass({ failDecode: true }) };
  clearMemAudioCache();
  initAudioPlayerUi({}, {});

  const root = doc.createElement('div');
  doc.body.appendChild(root);
  const session = {
    id: 's_decode',
    messages: [{
      id: 'm_decode',
      role: 'assistant',
      ts: Date.now(),
      lines: [{
        index: 0,
        zh: '你好',
        ja: 'こんにちは',
        audio: {
          status: 'ready',
          generated_at: Date.now(),
          chunks: [{ index: 0, line: 0, audio_url: '/audio/corrupt.wav', sentence: 'こんにちは' }],
        },
      }],
    }],
  };
  const log = createBacklog(root, {
    getSession: () => session,
    getSettings: () => ({}),
    voiceEnabled: () => true,
    audio: streamAudioController,
    regenerateLineAudio: async () => {},
  });

  const clearToasts = () => {
    for (const toast of toastRoot.querySelectorAll('.toast')) {
      clearTimeout(toast._timer);
      toast.remove();
    }
  };

  try {
    const replayBtn = log.element.querySelector('.adv-log-replay-btn');
    assert.equal(replayBtn.disabled, false);
    await replayBtn.onclick({ stopPropagation() {} });
    const decodeToast = toastRoot.querySelector('.toast')?.dataset?.msg || '';
    assert.equal(fetches.filter(url => url.includes('corrupt.wav')).length, 2);
    assert.equal(replayBtn.disabled, true);
    assert.equal(log.element.querySelector('.adv-log-audio-status').textContent, '语音已过期或不可用');
    assert.equal(decodeToast, DECODE_FAILURE_TOAST);
    assert.doesNotMatch(decodeToast, /再点「语音」重试/);
    assert.equal(toastRoot.querySelectorAll('.toast').length, 1);
  } finally {
    clearToasts();
    log.destroy();
    streamAudioController.onError = null;
    await streamAudioController.close();
    clearMemAudioCache();
    globalThis.window = previous.window;
    globalThis.fetch = previous.fetch;
    if (previous.document === undefined) delete globalThis.document;
    else globalThis.document = previous.document;
  }
});

test('runtime cache storage pruning keeps generated audio bounded to 100 entries and preserves user recordings', async () => {
  const entries = new Map();
  const storage = {
    entries,
    async match(req) { return entries.get(typeof req === 'string' ? req : req.url)?.clone(); },
    async put(req, response) { entries.set(typeof req === 'string' ? req : req.url, response.clone()); },
    async delete(req) { return entries.delete(typeof req === 'string' ? req : req.url); },
    async keys() { return [...entries.keys()].map(key => new Request(key)); },
  };
  globalThis.caches = { open: async () => storage };
  const previousWindow = globalThis.window;
  globalThis.window = { ...(previousWindow || {}), caches: globalThis.caches };

  try {
    for (let i = 1; i <= 110; i++) {
      await putCachedAudioBlob(`/audio/cache/line_${i}.wav`, blob());
    }
    await putCachedAudioBlob('user_rec_1', blob());

    // 等待异步清理完成
    const deadline = Date.now() + 500;
    while (Date.now() < deadline) {
      const allKeys = await storage.keys();
      const generated = allKeys.filter(req => req.url.includes('/audio_cache/audio%2Fcache%2Fline_'));
      if (generated.length <= 100) break;
      await tick(10);
    }

    const allKeys = await storage.keys();
    const generated = allKeys.filter(req => req.url.includes('/audio_cache/audio%2Fcache%2Fline_'));
    const userRecs = allKeys.filter(req => req.url.includes('user_rec_1'));

    assert.ok(generated.length <= 100, `generated audio entries must not exceed 100, got ${generated.length}`);
    assert.equal(generated.length, 100);

    // 最早写入的生成语音被淘汰
    const line1 = await storage.match('https://gal2voice.local/audio_cache/audio%2Fcache%2Fline_1.wav');
    assert.equal(line1, undefined, 'earliest generated audio line_1.wav should have been pruned');
    const line10 = await storage.match('https://gal2voice.local/audio_cache/audio%2Fcache%2Fline_10.wav');
    assert.equal(line10, undefined, 'earliest generated audio line_10.wav should have been pruned');

    // 较晚写入的生成语音保留
    const line11 = await storage.match('https://gal2voice.local/audio_cache/audio%2Fcache%2Fline_11.wav');
    assert.ok(line11, 'retained generated audio line_11.wav must exist');
    const line110 = await storage.match('https://gal2voice.local/audio_cache/audio%2Fcache%2Fline_110.wav');
    assert.ok(line110, 'latest generated audio line_110.wav must exist');

    // 用户录音条目完整保留
    assert.equal(userRecs.length, 1, 'user recording entry must be preserved');
    const userRec = await storage.match('https://gal2voice.local/audio_cache/user_rec_1');
    assert.ok(userRec, 'user recording entry user_rec_1 must exist');
  } finally {
    clearMemAudioCache();
    delete globalThis.caches;
    globalThis.window = previousWindow;
  }
});

test('runtime cache pruning coalesces overlapping prune requests and recovers from storage errors', async () => {
  const entries = new Map();
  let failDeleteOnce = true;

  const storage = {
    entries,
    async match(req) { return entries.get(typeof req === 'string' ? req : req.url)?.clone(); },
    async put(req, response) {
      entries.set(typeof req === 'string' ? req : req.url, response.clone());
    },
    async delete(req) {
      if (failDeleteOnce) {
        failDeleteOnce = false;
        throw new Error('Simulated CacheStorage delete failure');
      }
      return entries.delete(typeof req === 'string' ? req : req.url);
    },
    async keys() {
      // Simulate artificial delay during prune keys traversal to force concurrency overlap
      await tick(10);
      return [...entries.keys()].map(key => new Request(key));
    },
  };

  globalThis.caches = {
    open: async () => storage,
  };
  const previousWindow = globalThis.window;
  globalThis.window = { ...(previousWindow || {}), caches: globalThis.caches };

  try {
    // Concurrently write 105 entries to verify overlapping writes coalesce into subsequent passes
    // and that a transient delete error in an earlier pass recovers without deadlocking the scheduler.
    await Promise.all(
      Array.from({ length: 105 }, (_, i) => putCachedAudioBlob(`/audio/cache/coalesce_${i}.wav`, blob()))
    );

    const deadline = Date.now() + 1000;
    while (Date.now() < deadline) {
      const allKeys = await storage.keys();
      const generated = allKeys.filter(req => req.url.includes('/audio_cache/audio%2Fcache%2Fcoalesce_'));
      if (generated.length <= 100) break;
      await tick(10);
    }

    const allKeys = await storage.keys();
    const generated = allKeys.filter(req => req.url.includes('/audio_cache/audio%2Fcache%2Fcoalesce_'));
    assert.ok(generated.length <= 100, `concurrent burst must be coalesced and pruned to <= 100, got ${generated.length}`);
    assert.equal(generated.length, 100);
    assert.equal(failDeleteOnce, false, 'transient storage failure must have been encountered and recovered from');
  } finally {
    clearMemAudioCache();
    delete globalThis.caches;
    globalThis.window = previousWindow;
  }
});

