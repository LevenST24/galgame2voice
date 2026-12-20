import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { fakeDocument, fakeClock, Element, microtasks } from './helpers/adv_dom.mjs';
import { startOfflineDemo } from '../frontend/src/adv/demo_runner.js';
import { clearMemAudioCache, loadAudioBuffer } from '../frontend/src/cache.js';
import { initApp } from '../frontend/src/main.js';
import { createTitleScreen } from '../frontend/src/adv/title.js';

const DEMO_SCRIPT = JSON.parse(
  readFileSync(new URL('../frontend/public/demo/script.json', import.meta.url), 'utf8'),
);

function textTree(node) {
  if (!node) return '';
  return node.textContent + node.children.map(textTree).join('');
}

function findActionBtn(container, action) {
  return container.querySelectorAll('button').find((b) => b.dataset.action === action) || null;
}

function createDemoEnv(t, {
  audioBehavior = 'manual',
  startNotification = true,
  auto = true,
} = {}) {
  const doc = fakeDocument();
  globalThis.document = doc;
  const clock = fakeClock();
  const viewport = doc.createElement('div');
  const root = doc.createElement('div');
  root.id = 'demoRoot';
  root.hidden = true;
  doc.body.appendChild(root);

  const trigger = doc.createElement('button');
  trigger.className = 'home-demo-start';
  doc.body.appendChild(trigger);
  trigger.focus();

  const storageWrites = [];
  const prevStorage = globalThis.localStorage;
  globalThis.localStorage = {
    getItem: () => null,
    setItem: (k, v) => storageWrites.push(['setItem', k, v]),
    removeItem: (k) => storageWrites.push(['removeItem', k]),
    clear: () => storageWrites.push(['clear']),
  };

  const cacheOps = [];
  const prevCaches = globalThis.caches;
  const prevWindow = globalThis.window;
  const fakeCaches = {
    open: async (name) => {
      cacheOps.push(['open', name]);
      return {
        match: async () => null,
        put: async (req) => cacheOps.push(['put', req?.url]),
        delete: async () => false,
        keys: async () => [],
      };
    },
  };
  globalThis.caches = fakeCaches;
  globalThis.window = { caches: fakeCaches };

  const fetchCalls = [];
  const fetchImpl = async (url) => {
    const u = String(url);
    fetchCalls.push(u);
    if (u === '/static/demo/script.json') {
      return Response.json(structuredClone(DEMO_SCRIPT));
    }
    return new Response('', { status: 404 });
  };

  class FakeImage extends Element {
    constructor() { super('img', doc); }
    decode() { return Promise.resolve(); }
  }

  let currentVoiceResolve = null;
  let ensureCalls = [];
  const played = [];
  const stopped = [];
  const originalOnError = () => {};
  const audio = {
    supportsStartNotification: startNotification,
    isPaused: false,
    ctx: { state: 'suspended', resume: () => Promise.resolve() },
    onError: originalOnError,
    ensureContext(opts) {
      ensureCalls.push(opts);
      this.ctx.state = 'running';
      return this.ctx;
    },
    playLine(index, chunks, opts = {}) {
      played.push({ index, chunks, opts });
      if (audioBehavior === 'blocked') {
        return Promise.resolve('blocked');
      }
      if (audioBehavior === 'failed') {
        return Promise.resolve('failed');
      }
      if (audioBehavior === 'instant') {
        opts.onStart?.();
        return Promise.resolve('ended');
      }
      return new Promise((resolve) => {
        currentVoiceResolve = resolve;
      });
    },
    stopLine(opts) {
      stopped.push(opts);
      const r = currentVoiceResolve;
      currentVoiceResolve = null;
      r?.('interrupted');
    },
    lineProgress: () => null,
    getRms: () => 0,
  };

  const events = [];
  const handle = startOfflineDemo({
    root,
    audio,
    documentObj: doc,
    fetchImpl,
    clock,
    raf: () => 1,
    cancelRaf: () => {},
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    ImageClass: FakeImage,
    viewport,
    auto,
    triggerElement: trigger,
    onImportCharacter: () => events.push('import'),
    onExit: () => events.push('exit'),
    onError: (msg) => events.push(['error', msg]),
  });

  t.after(() => {
    handle.stop();
    globalThis.localStorage = prevStorage;
    globalThis.caches = prevCaches;
    globalThis.window = prevWindow;
    delete globalThis.document;
  });

  return {
    doc,
    clock,
    root,
    trigger,
    audio,
    originalOnError,
    ensureCalls,
    played,
    stopped,
    fetchCalls,
    storageWrites,
    cacheOps,
    events,
    handle,
    startVoice() {
      played.at(-1)?.opts?.onStart?.();
    },
    finishVoice(outcome = 'ended') {
      const r = currentVoiceResolve;
      currentVoiceResolve = null;
      r?.(outcome);
    },
  };
}

test('offline demo unlocks AudioContext synchronously in gesture, makes zero /api/ calls, zero localStorage writes, and exposes only demo toolbar & quickmenu controls', async (t) => {
  const env = createDemoEnv(t);

  // AudioContext must be unlocked synchronously before script.json resolves.
  assert.equal(env.ensureCalls.length, 1);
  assert.equal(env.ensureCalls[0]?.resumeIfSuspended, true);

  await env.handle.ready;
  await microtasks();

  // Only static demo assets are fetched; never /api/.
  assert.deepEqual(env.fetchCalls, ['/static/demo/script.json']);
  assert.equal(env.fetchCalls.some((u) => u.includes('/api/')), false);
  assert.equal(env.storageWrites.length, 0);
  assert.equal(env.cacheOps.length, 0);
  assert.equal(env.root.hidden, false);

  // Top-left toolbar: ONLY 语音开/关, 重播, 退出体验.
  const toolBtns = env.root.querySelector('.adv-app-tools').querySelectorAll('button');
  assert.deepEqual(
    toolBtns.map((b) => b.dataset.action),
    ['voice_mode', 'demo_replay', 'demo_exit'],
  );
  assert.match(toolBtns[0].textContent, /^语音：开$/);
  assert.equal(toolBtns[1].textContent, '重播');
  assert.equal(toolBtns[2].textContent, '退出体验');

  // Quick menu: ONLY 自动, 快进, 记录, 重播, 隐藏 (no 背景, 设置, or 模型 status).
  const qmBtns = env.root.querySelector('.adv-quick-menu').querySelectorAll('button');
  assert.deepEqual(
    qmBtns.map((b) => b.dataset.action),
    ['auto', 'skip', 'log', 'replay_voice', 'hide'],
  );
  assert.equal(env.root.querySelector('.adv-qm-status'), null);

  // Voice playLine passes cacheResult: false and targets static demo mp3.
  assert.equal(env.played.length, 1);
  assert.equal(env.played[0].opts.cacheResult, false);
  assert.equal(env.played[0].chunks[0].audio_url, '/static/demo/audio/00.mp3');

  // Toggling demo voice mode and swapping languages must never write localStorage.
  toolBtns[0].click();
  assert.match(toolBtns[0].textContent, /^语音：关$/);
  toolBtns[0].click();
  assert.match(toolBtns[0].textContent, /^语音：开$/);
  env.root.querySelector('.adv-stage').dispatchEvent({ type: 'keydown', key: 'x' });
  assert.equal(env.storageWrites.length, 0);
  assert.equal(env.fetchCalls.some((u) => u.includes('/api/')), false);
});

test('offline demo supports AUTO advance across all 8 lines, shows ending bar with 3 buttons, and replays cleanly', async (t) => {
  const env = createDemoEnv(t, { audioBehavior: 'manual', auto: true });
  await env.handle.ready;
  await microtasks();

  const stage = env.root.querySelector('.adv-stage');
  const primary = () => stage.querySelector('.adv-primary-text').textContent;
  const sub = () => stage.querySelector('.adv-subtitle-text').textContent;

  // Step through all 8 lines via voice start -> reveal -> voice end -> AUTO timer.
  for (let i = 0; i < DEMO_SCRIPT.lines.length; i++) {
    assert.equal(env.played.at(-1).index, i, `line ${i} should start audio`);
    env.startVoice();
    env.clock.tick(3000);
    assert.ok(primary().includes(DEMO_SCRIPT.lines[i].zh.slice(0, 6)), `line ${i} zh visible: ${primary()}`);
    assert.ok(sub().includes(DEMO_SCRIPT.lines[i].ja.slice(0, 6)), `line ${i} ja visible: ${sub()}`);
    env.finishVoice('ended');
    await microtasks();
    env.clock.tick(3000);
    await microtasks();
  }

  // Real player input textarea must remain hidden; ending bar must appear with 4 buttons.
  assert.equal(stage.querySelector('.adv-player-input-wrap').classList.contains('is-hidden'), true);
  const endBar = stage.querySelector('.adv-demo-end');
  assert.ok(endBar && !endBar.classList.contains('is-hidden'), 'ending bar should be visible');
  const endButtons = endBar.querySelectorAll('button');
  assert.deepEqual(
    endButtons.map((b) => b.textContent),
    ['和栞继续聊天', '再看一遍', '导入我的角色', '返回首页'],
  );

  // Clicking 「再看一遍」 restarts cleanly from line 0 without duplicating LOG history.
  endButtons[1].click();
  await microtasks();
  assert.equal(endBar.classList.contains('is-hidden'), true);
  assert.equal(env.played.at(-1).index, 0);
  env.startVoice();
  env.clock.tick(3000);
  assert.ok(primary().includes(DEMO_SCRIPT.lines[0].zh.slice(0, 6)));

  // Open LOG on line 0 after replay: must have only 1 entry (not 9).
  findActionBtn(stage, 'log').click();
  await microtasks();
  const entries = stage.querySelectorAll('.adv-log-entry');
  assert.equal(entries.length, 1);

  assert.equal(env.fetchCalls.some((u) => u.includes('/api/')), false);
  assert.equal(env.storageWrites.length, 0);
});

test('offline demo subtitles keep advancing when AudioContext is blocked or audio fails to start', async (t) => {
  for (const behavior of ['blocked', 'failed']) {
    const env = createDemoEnv(t, { audioBehavior: behavior, auto: true });
    await env.handle.ready;
    await microtasks();

    const stage = env.root.querySelector('.adv-stage');
    for (let i = 0; i < DEMO_SCRIPT.lines.length; i++) {
      env.clock.tick(5000);
      await microtasks();
    }
    const endBar = stage.querySelector('.adv-demo-end');
    assert.ok(endBar && !endBar.classList.contains('is-hidden'), `demo must reach end bar when audio is ${behavior}`);
    env.handle.stop();
  }
});

test('offline demo supports SKIP fast-forward, LOG viewing & per-line replay, F9 replay, and Esc layering', async (t) => {
  const env = createDemoEnv(t, { audioBehavior: 'manual', auto: false });
  await env.handle.ready;
  await microtasks();

  const stage = env.root.querySelector('.adv-stage');
  env.startVoice();
  env.clock.tick(3000);
  env.finishVoice('ended');
  await microtasks();

  // F9 single-line stage replay on line 0.
  const playedBeforeF9 = env.played.length;
  stage.dispatchEvent({ type: 'keydown', key: 'F9' });
  await microtasks();
  assert.equal(env.played.length, playedBeforeF9 + 1);
  assert.equal(env.played.at(-1).index, 0);
  assert.equal(env.played.at(-1).opts.cacheResult, false);
  env.finishVoice('ended');
  await microtasks();

  // Advance to line 1, then open LOG.
  stage.dispatchEvent({ type: 'keydown', key: 'Enter' });
  await microtasks();
  env.startVoice();
  env.clock.tick(3000);
  findActionBtn(stage, 'log').click();
  await microtasks();

  const logOverlay = stage.querySelector('.adv-log-overlay');
  assert.ok(logOverlay, 'LOG overlay opens');
  const logEntries = logOverlay.querySelectorAll('.adv-log-entry');
  assert.equal(logEntries.length, 2, 'LOG shows lines 0..1 without spoiling future lines');
  assert.equal(logOverlay.querySelector('.adv-log-more-btn'), null, 'no load-older button in demo');
  assert.ok(
    logOverlay.querySelectorAll('.adv-log-regenerate-btn').every((b) => b.hidden),
    'regenerate button stays hidden in demo',
  );

  // Per-line replay inside LOG.
  const replayBtns = logOverlay.querySelectorAll('.adv-log-replay-btn');
  assert.equal(replayBtns.length, 2);
  const playedBeforeLog = env.played.length;
  replayBtns[0].click();
  await microtasks();
  assert.equal(env.played.length, playedBeforeLog + 1);
  assert.equal(env.played.at(-1).index, 0);
  assert.equal(env.played.at(-1).opts.cacheResult, false);
  env.finishVoice('ended');
  await microtasks();

  // Esc closes LOG first without exiting demo.
  logOverlay.dispatchEvent({ type: 'keydown', key: 'Escape' });
  await microtasks();
  assert.equal(stage.querySelector('.adv-log-overlay'), null);
  assert.equal(env.events.length, 0, 'Esc inside LOG must not exit demo');

  // Enable SKIP to fast-forward straight to the ending bar.
  findActionBtn(stage, 'skip').click();
  env.clock.tick(3000);
  await microtasks();
  const endBar = stage.querySelector('.adv-demo-end');
  assert.ok(endBar && !endBar.classList.contains('is-hidden'), 'SKIP reaches ending bar');

  // Opening LOG at the ending bar shows all 8 lines.
  findActionBtn(stage, 'log').click();
  await microtasks();
  assert.equal(stage.querySelectorAll('.adv-log-entry').length, DEMO_SCRIPT.lines.length);
  stage.querySelector('.adv-log-close-btn').click();
  await microtasks();
  assert.ok(!endBar.classList.contains('is-hidden'), 'closing LOG keeps ending bar visible');

  // Clicking 「导入我的角色」 stops audio, unmounts demo, and calls onImportCharacter.
  const importBtn = endBar.querySelectorAll('button')[2];
  assert.equal(importBtn.textContent, '导入我的角色');
  importBtn.click();
  assert.deepEqual(env.events, ['import']);
  assert.equal(env.root.hidden, true);
  assert.equal(env.root.children.length, 0);
  assert.equal(env.audio.onError, env.originalOnError);
});

test('offline demo exits cleanly via top-left button, ending bar home button, and Esc with focus restored', async (t) => {
  // 1) Exit via top-left 「退出体验」
  const env1 = createDemoEnv(t, { audioBehavior: 'manual', auto: false });
  await env1.handle.ready;
  await microtasks();
  findActionBtn(env1.root, 'demo_exit').click();
  assert.deepEqual(env1.events, ['exit']);
  assert.equal(env1.root.hidden, true);
  assert.equal(env1.root.children.length, 0);
  assert.ok(env1.stopped.length > 0);
  assert.equal(env1.doc.activeElement, env1.trigger);
  assert.equal(env1.audio.onError, env1.originalOnError);

  // 2) Exit via Esc when no overlay is open
  const env2 = createDemoEnv(t, { audioBehavior: 'manual', auto: false });
  await env2.handle.ready;
  await microtasks();
  env2.root.querySelector('.adv-stage').dispatchEvent({ type: 'keydown', key: 'Escape' });
  assert.deepEqual(env2.events, ['exit']);
  assert.equal(env2.root.hidden, true);
  assert.equal(env2.root.children.length, 0);
  assert.equal(env2.doc.activeElement, env2.trigger);

  // 3) Exit via ending bar 「返回首页」
  const env3 = createDemoEnv(t, { audioBehavior: 'instant', auto: true });
  await env3.handle.ready;
  await microtasks();
  for (let i = 0; i < DEMO_SCRIPT.lines.length; i++) {
    env3.clock.tick(5000);
    await microtasks();
  }
  const homeBtn = env3.root.querySelector('.adv-demo-end').querySelectorAll('button')[3];
  assert.equal(homeBtn.textContent, '返回首页');
  homeBtn.click();
  assert.deepEqual(env3.events, ['exit']);
  assert.equal(env3.root.hidden, true);
  assert.equal(env3.root.children.length, 0);
  assert.equal(env3.doc.activeElement, env3.trigger);
});

test('loadAudioBuffer never opens or writes Cache Storage for /static/demo/ audio or cacheResult: false', async (t) => {
  clearMemAudioCache();
  const cacheOps = [];
  const prevCaches = globalThis.caches;
  const prevWindow = globalThis.window;
  const prevFetch = globalThis.fetch;
  globalThis.caches = {
    open: async (name) => {
      cacheOps.push(['open', name]);
      return {
        match: async () => null,
        put: async (req) => cacheOps.push(['put', req?.url]),
      };
    },
  };
  globalThis.window = { caches: globalThis.caches };
  globalThis.fetch = async () => new Response(new Blob(['ID3 demo mp3'], { type: 'audio/mpeg' }));

  t.after(() => {
    clearMemAudioCache();
    globalThis.caches = prevCaches;
    globalThis.window = prevWindow;
    globalThis.fetch = prevFetch;
  });

  const decoded = await loadAudioBuffer(async (buf) => ({ byteLength: buf.byteLength }), {
    url: '/static/demo/audio/00.mp3',
    cacheResult: false,
  });
  assert.ok(decoded.byteLength > 0);
  await new Promise((r) => setTimeout(r, 20));
  assert.deepEqual(cacheOps, [], 'demo audio must never touch Cache Storage');
});

test('starting demo via app actions aborts an in-flight engine-status probe so follow-up /api/ calls never fire during demo', async (t) => {
  const doc = fakeDocument();
  doc.querySelectorAll = (s) => doc.body.querySelectorAll(s);
  const advRoot = doc.body.appendChild(doc.createElement('div'));
  advRoot.id = 'advRoot';
  const demoRoot = doc.body.appendChild(doc.createElement('div'));
  demoRoot.id = 'demoRoot';
  demoRoot.hidden = true;

  const prevDoc = globalThis.document;
  const prevWin = globalThis.window;
  const prevFetch = globalThis.fetch;
  const prevStorage = globalThis.localStorage;
  const prevLocation = globalThis.location;

  let releaseEngineStatus = null;
  let engineSignal = null;
  let inDemo = false;
  const apiDuringDemo = [];

  const mockFetch = async (url, init = {}) => {
    const u = String(url);
    if (inDemo && u.includes('/api/')) apiDuringDemo.push(u);
    if (u === '/static/demo/script.json') return Response.json(structuredClone(DEMO_SCRIPT));
    if (u === '/api/system/engine-status') {
      engineSignal = init.signal;
      return new Promise((resolve) => {
        releaseEngineStatus = () => resolve(Response.json({ state: 'unavailable', base_url: 'http://127.0.0.1:9880' }));
      });
    }
    if (u === '/api/system/sovits-directory') return Response.json({ valid: false });
    return Response.json({ providers: [], presets: [], profiles: [], backgrounds: [], sessions: [] });
  };

  globalThis.document = doc;
  globalThis.location = { origin: 'http://127.0.0.1:18765' };
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
  globalThis.window = { innerWidth: 1280, location: { search: '', hash: '' }, sessionStorage: { getItem: () => '', setItem() {} }, fetch: mockFetch };
  globalThis.fetch = mockFetch;

  const app = initApp({
    dom: { advRoot, demoRoot },
    initialize: false,
    fetch: mockFetch,
    haveProvidersLoaded: () => true,
    getCurrentActiveProvider: () => null,
    getVoiceProfiles: () => [],
    streamAudioController: {
      supportsStartNotification: false,
      ensureContext: () => ({ state: 'running' }),
      playLine: async () => 'ended',
      stopLine: () => {},
    },
  });

  t.after(() => {
    app.conversation.stop();
    app.adv?.unmount();
    globalThis.document = prevDoc;
    globalThis.window = prevWin;
    globalThis.fetch = prevFetch;
    globalThis.localStorage = prevStorage;
    globalThis.location = prevLocation;
  });

  const statusPromise = app.actions.getStatus();
  await microtasks();
  assert.ok(releaseEngineStatus, 'engine-status request started');

  inDemo = true;
  const handle = app.actions.startDemo({});
  assert.equal(engineSignal?.aborted, true, 'starting demo must abort in-flight engine-status probe');
  releaseEngineStatus();
  await statusPromise;
  await handle.ready;
  await microtasks();

  assert.deepEqual(apiDuringDemo, [], 'no follow-up /api/ requests may fire once demo has started');
  handle.exit();
  assert.equal(demoRoot.hidden, true);
  assert.equal(advRoot.inert, false);
});

test('demo started from the home 「体验 30 秒演示」 button keeps its LOG away from real history and favorites', async (t) => {
  const doc = fakeDocument();
  doc.querySelectorAll = (s) => doc.body.querySelectorAll(s);
  const advRoot = doc.body.appendChild(doc.createElement('div'));
  advRoot.id = 'advRoot';
  const demoRoot = doc.body.appendChild(doc.createElement('div'));
  demoRoot.id = 'demoRoot';
  demoRoot.hidden = true;

  const prevDoc = globalThis.document;
  const prevWin = globalThis.window;
  const prevFetch = globalThis.fetch;
  const prevStorage = globalThis.localStorage;
  const prevLocation = globalThis.location;

  // 200 saved favorites from real chats: the cap, so one more would evict the oldest.
  const realFavorites = Array.from({ length: 200 }, (_, i) => `msg:real_session:${i + 1}:0`);
  const storage = new Map([['g2v.lineFavorites.v1', JSON.stringify(realFavorites)]]);
  const favoriteWrites = [];
  globalThis.localStorage = {
    getItem: (key) => storage.get(key) ?? null,
    setItem: (key, value) => {
      if (key === 'g2v.lineFavorites.v1') favoriteWrites.push(value);
      storage.set(key, String(value));
    },
    removeItem: (key) => storage.delete(key),
  };

  let inDemo = false;
  const apiDuringDemo = [];
  const mockFetch = async (url) => {
    const u = String(url);
    if (inDemo && u.includes('/api/')) apiDuringDemo.push(u);
    if (u === '/static/demo/script.json') return Response.json(structuredClone(DEMO_SCRIPT));
    if (u.startsWith('/api/chat/search')) {
      return Response.json({ query: '私密', total: 1, limit: 30, offset: 0, has_more: false, next_cursor: null, results: [
        { message_id: 9, session_id: 'real_session', session_title: '私人聊天', role: 'assistant', snippet: '只属于正式记录的私密台词' },
      ] });
    }
    return Response.json({ providers: [], presets: [], profiles: [], backgrounds: [], sessions: [] });
  };
  globalThis.document = doc;
  globalThis.location = { origin: 'http://127.0.0.1:18765' };
  globalThis.window = { innerWidth: 1280, location: { search: '', hash: '' }, sessionStorage: { getItem: () => '', setItem() {} }, fetch: mockFetch };
  globalThis.fetch = mockFetch;

  let home = null;
  const app = initApp({
    dom: { advRoot, demoRoot },
    fetch: mockFetch,
    haveProvidersLoaded: () => true,
    getCurrentActiveProvider: () => null,
    getVoiceProfiles: () => [],
    streamAudioController: {
      supportsStartNotification: false,
      ensureContext: () => ({ state: 'running' }),
      playLine: async () => 'ended',
      stopLine: () => {},
    },
    showTitle: (actions) => {
      home = createTitleScreen(doc.querySelector('.adv-layer-overlay'), { actions, documentObj: doc, clock: fakeClock() });
      home.open();
    },
  });
  t.after(() => {
    home?.destroy();
    app.conversation.stop();
    app.adv?.unmount();
    globalThis.document = prevDoc;
    globalThis.window = prevWin;
    globalThis.fetch = prevFetch;
    globalThis.localStorage = prevStorage;
    globalThis.location = prevLocation;
  });
  await app.ready;
  await microtasks();
  if (!home) app.returnHome();
  await microtasks();

  async function startDemoFromHome() {
    const startBtn = home.element.querySelector('.home-demo-start');
    assert.ok(startBtn, 'home shows the 「体验 30 秒演示」 button');
    inDemo = true;
    startBtn.click();
    for (let i = 0; i < 5 && !demoRoot.querySelector('.adv-stage'); i += 1) await microtasks();
    const stage = demoRoot.querySelector('.adv-stage');
    assert.ok(stage, 'demo stage mounted');
    findActionBtn(stage, 'log').click();
    await microtasks();
    const overlay = stage.querySelector('.adv-log-overlay');
    assert.ok(overlay, 'LOG opens inside the demo');
    return { stage, overlay };
  }

  const first = await startDemoFromHome();
  assert.equal(first.overlay.querySelector('[data-log-filter="global"]'), null, 'demo LOG has no 「跨会话」 search');
  const searchInput = first.overlay.querySelector('input');
  if (searchInput) {
    searchInput.value = '私密';
    searchInput.dispatchEvent({ type: 'input' });
    await new Promise((resolve) => setTimeout(resolve, 400));
    await microtasks();
  }
  assert.ok(!textTree(first.overlay).includes('只属于正式记录的私密台词'), 'real history never shows up in the demo LOG');

  const favBtn = first.overlay.querySelector('.adv-log-fav');
  assert.ok(favBtn, 'demo lines can be starred');
  favBtn.click();
  await microtasks();
  assert.equal(favBtn.getAttribute('aria-pressed'), 'true');
  assert.deepEqual(favoriteWrites, [], 'starring a demo line never writes the saved favorites');
  assert.deepEqual(JSON.parse(storage.get('g2v.lineFavorites.v1')), realFavorites, 'the oldest real favorite is kept');

  // The star survives closing and reopening the LOG within the same demo run.
  first.stage.querySelector('.adv-log-close-btn').click();
  await microtasks();
  findActionBtn(first.stage, 'log').click();
  await microtasks();
  assert.equal(first.stage.querySelector('.adv-log-fav').getAttribute('aria-pressed'), 'true');
  first.stage.querySelector('.adv-log-close-btn').click();
  await microtasks();

  // Leaving the demo releases its favorites: a second run starts clean.
  demoRoot.querySelector('.adv-stage').dispatchEvent({ type: 'keydown', key: 'Escape' });
  doc.dispatchEvent?.({ type: 'keydown', key: 'Escape' });
  await microtasks();
  assert.equal(demoRoot.hidden, true, 'demo exited');
  inDemo = false;
  home.open?.();
  await microtasks();
  const second = await startDemoFromHome();
  assert.equal(second.overlay.querySelector('.adv-log-fav').getAttribute('aria-pressed'), 'false');

  assert.deepEqual(apiDuringDemo, [], 'demo LOG makes no /api/ requests');
});
