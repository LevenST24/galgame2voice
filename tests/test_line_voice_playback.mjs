// How a spoken line gets from the server or the browser cache to the speakers.
import assert from 'node:assert/strict';
import { afterEach, beforeEach, test } from 'node:test';
import { StreamAudioController } from '../frontend/src/audio_player.js';
import {
  clearGeneratedAudioCacheStorage, clearMemAudioCache, fetchAndCacheAudio, getCachedAudioBlob, loadAudioBlob,
  pruneUnreferencedRecordings, putCachedAudioBlob, setPrivacyMode,
} from '../frontend/src/cache.js';
import { createEngineSettingsController } from '../frontend/src/controllers/engine_settings.js';
import { initApp } from '../frontend/src/main.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

const HINT = /浏览器尚未允许播放语音.*记录.*语音/;
const turns = async (count = 30) => { for (let i = 0; i < count; i++) await new Promise(done => setImmediate(done)); };
const until = async (ready) => {
  for (let i = 0; i < 5000 && !ready(); i++) await turns(1);
  assert.ok(ready(), `never happened: ${ready}`);
};
const deferred = () => {
  const result = {};
  result.promise = new Promise((resolve, reject) => Object.assign(result, { resolve, reject }));
  return result;
};
const clip = text => new Blob([text], { type: 'audio/wav' });
const never = () => new Promise(() => {});

class AudioContextMock {
  state = 'running'; currentTime = 0; destination = {}; sources = []; gains = []; decoded = []; resumes = 0;
  addEventListener(type, listener) { this.onChange = listener; }
  setState(state) { this.state = state; this.onChange(); }
  createGain() {
    const node = { to: new Set(), ramps: [] };
    node.connect = target => node.to.add(target);
    node.disconnect = () => node.to.clear();
    node.gain = { value: 1, setValueAtTime(value) { this.value = value; }, cancelScheduledValues() {},
      linearRampToValueAtTime: (value, time) => node.ramps.push([value, time]) };
    this.gains.push(node);
    return node;
  }
  createAnalyser() {
    return Object.assign(this.createGain(), {
      getFloatTimeDomainData(buffer) { buffer.forEach((_, i) => { buffer[i] = i % 2 ? 0.5 : -0.5; }); },
    });
  }
  createDynamicsCompressor() {
    return Object.assign(this.createGain(), { threshold: {}, knee: {}, ratio: {}, attack: {}, release: {} });
  }
  createBufferSource() {
    const source = { start(at) { this.time = at; }, stop() { this.stopped = true; }, disconnect() {} };
    source.connect = target => { source.to = [target]; };
    this.sources.push(source);
    return source;
  }
  async decodeAudioData(buffer) {
    const text = new TextDecoder().decode(buffer);
    this.decoded.push(text);
    if (!text.startsWith('good')) throw new DOMException('bad audio', 'EncodingError');
    return { duration: 1, text };
  }
  async suspend() { this.state = 'suspended'; }
  resume() { this.resumes++; if (this.wake) return this.wake(); this.state = 'running'; return Promise.resolve(); }
  async close() { this.state = 'closed'; }
}

let stored, storage, fetched, respond, errors, player, ctx;
beforeEach(() => {
  stored = new Map();
  storage = {
    async match(request) { return stored.get(request.url)?.clone(); },
    async put(request, response) { stored.set(request.url, response.clone()); },
    async delete(request) { return stored.delete(request.url); },
    async keys() { return [...stored.keys()].map(url => new Request(url)); },
  };
  globalThis.caches = { open: async () => storage };
  globalThis.document = fakeDocument();
  const navigator = { audioSession: { type: 'auto' } };
  Object.defineProperty(globalThis, 'navigator', { value: navigator, configurable: true });
  globalThis.window = { AudioContext: AudioContextMock, caches: globalThis.caches };
  [fetched, errors] = [[], []];
  respond = url => new Response(clip(`good ${url}`));
  globalThis.fetch = async (url, options) => { fetched.push({ url, ...options }); return respond(url); };
  player = new StreamAudioController({ fetchTimeoutMs: 5000, onError: error => errors.push(error) });
  ctx = player.ensureContext();
});
afterEach(async () => {
  await player.close();
  setPrivacyMode(false);
  clearMemAudioCache();
  for (const name of ['caches', 'document', 'window', 'fetch', 'navigator']) delete globalThis[name];
});
const urls = () => fetched.map(request => request.url);
const played = () => ctx.sources.map(source => source.buffer.text);
const finish = () => ctx.sources.forEach(source => source.onended?.());
async function playToEnd(chunks) {
  const from = ctx.sources.length;
  const line = player.playLine(0, chunks);
  await until(() => ctx.sources.length > from);
  finish();
  return line;
}
const cachedText = async key => { clearMemAudioCache(); return (await getCachedAudioBlob(key))?.text(); };

test('the chunks of a line play in order without gap or overlap, and its text waits for the sound', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const slow = deferred();
  respond = async url => { if (url === '/0.wav') await slow.promise; return new Response(clip(`good ${url}`)); };
  let starts = 0;
  const line = player.playLine(0, ['/0.wav', { audio_url: '/1.wav' }], { onStart: () => { starts++; } });
  await until(() => ctx.decoded.length === 1);
  await turns();
  assert.deepEqual([ctx.sources.length, player.lineProgress(), player.isPlaying], [0, null, true]);
  slow.resolve();
  await until(() => ctx.sources.length === 2);
  assert.deepEqual(played(), ['good /0.wav', 'good /1.wav']);
  const [first, second] = ctx.sources;
  const heard = node => node === ctx.destination || [...node.to || []].some(heard);
  assert.deepEqual([first, second].map(heard), [true, true], 'connected to the speakers');
  assert.ok(first.time > 0 && Math.abs(second.time - (first.time + 1)) <= 0.012, `${first.time} then ${second.time}`);
  for (const [state, time, expected] of [['running', first.time / 2, 0], ['suspended', first.time, 0],
    ['running', first.time, 1], ['running', first.time + 0.5, 1]]) {
    Object.assign(ctx, { state, currentTime: time });
    for (let i = 0; i < 5; i++) t.mock.timers.tick(50);
    assert.equal(starts, expected, `${state} at ${time}`);
  }
  assert.equal(player.lineProgress(), 0.25);
  first.onended();
  assert.equal(player.isPlaying, true);
  second.onended();
  assert.equal(await line, 'ended');
  assert.deepEqual([player.lineProgress(), player.isPlaying], [null, false]);
  assert.ok(ctx.gains.slice(2).every(gain => gain.to.size === 0), 'its nodes are released');
});

test('a chunk that cannot play is skipped; when none can, the line says whether to try again', async t => {
  const reply = { missing: () => new Response('', { status: 404 }), down: () => new Response('', { status: 500 }),
    offline: () => { throw new TypeError('offline'); }, broken: () => new Response(clip('broken')), hangs: never };
  respond = url => (reply[url.split('/')[1]] || (() => new Response(clip('good'))))();
  for (const [chunks, outcome, reported] of [
    [['/missing/a', '/ok/a'], 'ended', 0], [[], 'failed', 0], [[{}], 'failed', 0], [['/missing/b'], 'failed', 0],
    [['/down/b'], 'network', 0], [['/offline/b'], 'network', 0],
    [['/broken/a', '/broken/b'], 'failed', 1], [['/broken/a'], 'failed', 1]]) {
    errors.length = 0;
    const line = player.playLine(0, chunks);
    if (outcome === 'ended') { await until(() => ctx.sources.length); finish(); }
    assert.equal(await line, outcome, `${chunks}`);
    assert.deepEqual(errors.map(error => error.code), Array(reported).fill('AUDIO_DECODE_FAILED'), `${chunks}`);
  }
  assert.match(errors[0].message, /语音无法解码.*文字聊天仍可继续/);
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const line = player.playLine(0, ['/hangs/a']);
  await until(() => urls().includes('/hangs/a'));
  t.mock.timers.tick(5000);
  assert.equal(await line, 'timeout');
  assert.equal(fetched.at(-1).signal.aborted, true);
});

for (const [action, act] of [
  ['a newer line', () => { player.playLine(1, ['/new.wav']); }], ['stop', () => player.stopLine({ fadeMs: 0 })],
  ['interrupt', () => player.interrupt(0)], ['close', () => player.close()]]) {
  test(`${action} ends the line whether it waits for permission, downloads or already speaks`, async () => {
    const mine = () => [urls(), played()].map(list => list.filter(text => /old/.test(text)).length);
    Object.assign(ctx, { state: 'suspended', wake: never });
    const waiting = player.playLine(0, ['/old.wav']);
    act();
    assert.equal(await waiting, 'interrupted');
    ctx = player.ensureContext();
    Object.assign(ctx, { state: 'running', wake: null });
    const download = deferred();
    respond = url => (url === '/old.wav' ? download.promise : new Response(clip('good new')));
    const loading = player.playLine(0, ['/old.wav']);
    await until(() => mine()[0] === 1);
    act();
    assert.equal(await loading, 'interrupted');
    assert.equal(fetched.find(request => request.url === '/old.wav').signal.aborted, true);
    download.resolve(new Response(clip('good old')));
    await turns();
    assert.equal(mine()[1], 0, 'a late download stays silent');
    if (action === 'close') return;
    respond = url => new Response(clip(`good ${url}`));
    const speaking = player.playLine(0, ['/old.wav']);
    await until(() => mine()[1] === 1);
    act();
    assert.equal(await speaking, 'interrupted');
    assert.equal(ctx.sources.find(source => /old/.test(source.buffer.text)).stopped, true);
  });
}

test('a stop fades the voice out before it is cut, and the next line starts right away', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const line = player.playLine(0, ['/a.wav']);
  await until(() => ctx.sources.length === 1);
  const lineGain = ctx.gains.find(gain => gain.to.has(player.masterGain));
  ctx.currentTime = 0.5;
  player.stopLine();
  assert.equal(await line, 'interrupted');
  assert.deepEqual([lineGain.ramps, ctx.sources[0].stopped], [[[0.0001, 0.54]], undefined]);
  t.mock.timers.tick(50);
  assert.deepEqual([ctx.sources[0].stopped, lineGain.to.size], [true, 0]);
  player.playLine(1, ['/b.wav']);
  await until(() => ctx.sources.length === 2);
  assert.ok(ctx.sources[1].time >= 0.5 && ctx.sources[1].time < 0.6);
});

test('a browser that refuses to play gives the hint once and downloads nothing; a waking one plays', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  for (const wake of [() => Promise.reject(new Error('gesture required')), never]) {
    errors.length = 0;
    Object.assign(ctx, { state: 'suspended', wake });
    const line = player.playLine(0, ['/a.wav']);
    t.mock.timers.tick(1500);
    assert.equal(await line, 'blocked');
    assert.deepEqual([errors.length, urls(), player.isPlaying, player.paused], [1, [], false, true]);
    assert.match(errors[0].message, HINT);
  }
  ctx.state = 'interrupted';
  ctx.wake = null;
  assert.equal(await playToEnd(['/a.wav']), 'ended');
  ctx.state = 'suspended';
  assert.equal(player.ensureContext().state, 'running', 'a tap on the page wakes it');
});

test('a call or alarm in the middle of a line: the voice wakes once, or the line ends with the hint', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  let outcome;
  const speak = async () => {
    const from = ctx.sources.length;
    player.playLine(0, ['/a.wav']).then(result => { outcome = result; });
    await until(() => ctx.sources.length > from);
  };
  await speak();
  ctx.setState('interrupted');
  assert.equal(ctx.resumes, 0, 'refused while the call lasts');
  ctx.setState('suspended');
  await turns();
  assert.deepEqual([ctx.resumes, ctx.state, outcome], [1, 'running', undefined]);
  ctx.wake = () => { ctx.setState('interrupted'); return Promise.reject(new Error('another call')); };
  ctx.setState('suspended');
  await turns();
  assert.deepEqual([outcome, errors.length], [undefined, 0], 'a second call is no refusal');
  ctx.wake = never;
  ctx.setState('suspended');
  t.mock.timers.tick(1500);
  await until(() => outcome);
  assert.deepEqual([outcome, errors.length], ['blocked', 1]);
  assert.match(errors[0].message, HINT);
  Object.assign(ctx, { state: 'running', wake: null, resumes: 0 });
  await speak();
  player.pause();
  ctx.onChange();
  document.dispatchEvent({ type: 'visibilitychange' });
  assert.deepEqual([ctx.resumes, player.paused], [0, true], 'the player paused it');
  player.resume();
  assert.deepEqual([ctx.resumes, player.paused], [1, false]);
});

test('a line that starts while the phone is locked waits for the page to come back', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const show = hidden => { document.hidden = hidden; document.dispatchEvent({ type: 'visibilitychange' }); };
  show(true);
  ctx.setState('interrupted');
  const stopped = player.playLine(0, ['/a.wav']);
  player.stopLine();
  assert.equal(await stopped, 'interrupted');
  player.playLine(0, ['/a.wav']);
  t.mock.timers.tick(1500);
  await turns();
  assert.deepEqual([ctx.resumes, player.isPlaying, errors], [0, true, []]);
  show(false);
  await until(() => ctx.sources.length === 1);
  ctx.state = 'interrupted';
  show(false);
  assert.equal(ctx.state, 'running', 'also in the middle of a line');
});

test('the next line is prepared ahead: no second download, never a stale copy, silent when it fails', async () => {
  const ahead = [player.prefetchAudio('/next.wav'), player.prefetchAudio('/next.wav')];
  assert.equal(await ahead[0], await ahead[1]);
  assert.equal(await playToEnd(['/next.wav']), 'ended');
  assert.deepEqual([urls(), ctx.decoded.length], [['/next.wav'], 1]);
  await player.prefetchAudio('/next.wav');
  await putCachedAudioBlob('/next.wav', clip('good regenerated'));
  await playToEnd(['/next.wav']);
  assert.equal(played().at(-1), 'good regenerated');
  assert.equal(await player.prefetchAudio('/static/demo/line_01.wav'), null);
  respond = () => new Response(clip('broken'));
  assert.equal(await player.prefetchAudio('/bad.wav'), null);
  assert.deepEqual(errors, []);
  respond = never;
  const leaving = new AbortController();
  const names = ['/kept.wav', '/gone.wav', '/left.wav'];
  const loads = names.map((url, i) => player.prefetchAudio(url, i === 2 ? { signal: leaving.signal } : {}));
  await until(() => urls().includes('/left.wav'));
  const aborted = () => fetched.slice(-3).map(request => request.signal.aborted);
  leaving.abort();
  assert.deepEqual(aborted(), [false, false, true]);
  player.playLine(1, ['/kept.wav']);
  assert.deepEqual(aborted(), [false, true, true], 'the line that starts keeps its download');
  player.stopLine();
  assert.deepEqual([...aborted(), ...await Promise.all(loads)], [true, true, true, null, null, null]);
});

test('the mouth reads the voice before its volume, a loud volume is limited, no audio support is no crash', async t => {
  const route = node => [...node.to];
  assert.deepEqual([route(player.masterGain), route(player.analyser)], [[player.analyser], [ctx.destination]]);
  assert.equal(player.getRms(), 0.5);
  player.analyser.getFloatTimeDomainData = null;
  player.analyser.getByteTimeDomainData = bytes => bytes.fill(160);
  assert.equal(player.getRms(), 0.25, 'an older browser');
  player.playLine(0, ['/a.wav'], { volume: 2 });
  const [volume] = route(player.analyser);
  const [limiter] = route(volume);
  assert.deepEqual([volume.gain.value, limiter.ratio.value, route(limiter)], [2, 20, [ctx.destination]]);
  assert.equal(navigator.audioSession.type, 'playback', 'iOS plays it with the ringer switched off');
  await player.close();
  t.mock.method(AudioContextMock.prototype, 'createAnalyser', () => { throw new Error('unsupported'); });
  ctx = player.ensureContext();
  assert.deepEqual([player.getRms(), route(player.masterGain)], [0, [ctx.destination]]);
  window.AudioContext = undefined;
  await player.close();
  assert.equal(await player.playLine(0, ['/a.wav']), 'failed');
});

for (const tier of ['memory', 'disk', 'disk of an old version', 'provided']) {
  test(`a broken copy (${tier}) is replaced by one new download, and recordings are left alone`, async () => {
    const [url, broken] = ['/audio/cache/a.wav', clip('broken')];
    await putCachedAudioBlob(url, broken);
    await putCachedAudioBlob('user_recording', clip('my voice'));
    if (tier === 'disk of an old version') stored.set([...stored.keys()][0], new Response(broken));
    if (tier.startsWith('disk')) clearMemAudioCache();
    assert.equal(await playToEnd([tier === 'provided' ? { url, blob: broken } : url]), 'ended');
    assert.deepEqual([ctx.decoded, urls(), fetched[0].cache], [['broken', `good ${url}`], [url], 'no-store']);
    await turns();
    assert.deepEqual([await cachedText(url), await cachedText('user_recording')], [`good ${url}`, 'my voice']);
    assert.equal(await playToEnd([url]), 'ended');
    assert.equal(fetched.length, 1, 'the repaired copy is used');
    await putCachedAudioBlob(url, clip('broken'));
    respond = () => new Response(clip('broken again'));
    assert.equal(await player.playLine(0, [url]), 'failed');
    assert.deepEqual([fetched.length, await cachedText(url)], [2, undefined], 'no endless retries');
  });
}

test('a line and its warm-up share one download, which stops when nobody waits for it any more', async () => {
  const replies = [];
  respond = () => { replies.push(deferred()); return replies.at(-1).promise; };
  const callers = [new AbortController(), new AbortController()];
  const loads = callers.map(({ signal }) => loadAudioBlob('/audio/a.wav', { signal }));
  await until(() => fetched.length === 1);
  for (const [i, stopped] of [[0, false], [1, true]]) {
    await turns();
    callers[i].abort();
    await assert.rejects(loads[i], { name: 'AbortError' });
    assert.deepEqual([fetched.length, fetched[0].signal.aborted], [1, stopped]);
  }
  const outdated = loadAudioBlob('/audio/a.wav');
  await until(() => fetched.length === 2);
  await putCachedAudioBlob('/audio/a.wav', clip('good fresh'));
  replies[1].resolve(new Response(clip('good outdated')));
  await outdated;
  assert.equal(await cachedText('/audio/a.wav'), 'good fresh', 'the older one is not kept');
});

test('a browser storage that hangs or fails delays neither the voice nor the next line', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  caches.open = never;
  const line = player.playLine(0, ['/audio/never-stored.wav']);
  await turns();
  t.mock.timers.tick(1500);
  await until(() => ctx.sources.length === 1);
  finish();
  assert.equal(await line, 'ended');
  caches.open = async () => { throw new Error('storage is broken'); };
  assert.equal(await playToEnd(['/audio/b.wav']), 'ended');
  delete window.caches;
  await clearGeneratedAudioCacheStorage();
  assert.equal(await playToEnd(['/audio/d.wav']), 'ended', 'an address without storage, like http on a LAN');
});

test('generated voice is kept to the 100 newest clips; recordings go only when no chat uses them', async () => {
  for (const key of ['user_a', 'user_b', 'unknown']) await putCachedAudioBlob(key, clip(key));
  await Promise.all(Array.from({ length: 120 }, (_, i) => putCachedAudioBlob(`/audio/${i}.wav`, clip(`${i}`))));
  const generated = () => [...stored.keys()].filter(url => /audio%2F/.test(url)).length;
  await until(() => generated() <= 100);
  await turns();
  assert.deepEqual([generated(), stored.size], [100, 103]);
  assert.deepEqual([await cachedText('/audio/19.wav'), await cachedText('/audio/20.wav')], [undefined, '20']);
  await pruneUnreferencedRecordings(new Set(['user_a']));
  assert.deepEqual([await cachedText('user_a'), await cachedText('user_b')], ['user_a', undefined]);
  respond = () => Response.json({ deleted_files: 2, freed_mb: 1 });
  window.confirm = globalThis.confirm = () => true;
  const settings = createEngineSettingsController({ gBtnClearCache: {} },
    { showToast() {}, revokeAllCachedAudioUrls() {} });
  await settings.handleClearCache();
  assert.deepEqual([generated(), await cachedText('user_a'), await cachedText('unknown')], [0, 'user_a', 'unknown']);
});

test('privacy mode keeps generated voice off the disk and unread from it, but not the player recordings', async () => {
  const url = '/audio/chunk.wav';
  await fetchAndCacheAudio(url);
  await turns();
  assert.deepEqual([await cachedText(url), fetched[0].cache], [`good ${url}`, undefined]);
  setPrivacyMode(true);
  assert.equal(await cachedText(url), undefined, 'stored before it was turned on');
  stored.clear();
  assert.ok(await fetchAndCacheAudio(url), 'still plays in this session');
  await putCachedAudioBlob('user_m1', clip('my voice'));
  await turns();
  assert.deepEqual([fetched[1].cache, stored.size, await cachedText('user_m1')], ['no-store', 1, 'my voice']);
});

test('a server in privacy mode tells the page at start, before any voice is stored', async t => {
  const advRoot = document.body.appendChild(document.createElement('div'));
  document.querySelectorAll = selector => document.body.querySelectorAll(selector);
  const answer = { privacy_mode: true, settings: {}, sessions: [], profiles: [], providers: [], backgrounds: [] };
  respond = url => (url.startsWith('/audio/') ? new Response(clip('good')) : Response.json(answer));
  Object.assign(window, { innerWidth: 1280, fetch, sessionStorage: { getItem: () => null, setItem() {} } });
  globalThis.localStorage = window.sessionStorage;
  globalThis.location = window.location = { search: '', hash: '', origin: 'http://127.0.0.1' };
  const app = initApp({ dom: { advRoot }, renderSessionList() {}, showTitle: () => ({ destroy() {} }) });
  t.after(() => app.adv?.unmount());
  await app.ready;
  await until(() => urls().includes('/api/config'));
  await turns();
  await fetchAndCacheAudio('/audio/a.wav');
  await turns();
  assert.deepEqual([urls().at(-1), stored.size], ['/audio/a.wav', 0]);
});
