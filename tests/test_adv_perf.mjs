import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { paginate, pairSubtitle } from '../frontend/src/adv/paginate.js';
import { countGraphemes } from '../frontend/src/adv/graphemes.js';
import { createSpriteView, planLayers } from '../frontend/src/adv/sprite.js';
import { normalizePortrait } from '../frontend/src/sprite_state.js';
import { createPortraitCache } from '../frontend/src/adv/portrait_cache.js';
import { createBacklog } from '../frontend/src/adv/backlog.js';
import { mountAdv } from '../frontend/src/adv/adv_app.js';
import { DEFAULT_SESSION_SETTINGS, state as storeState, loadState, saveState } from '../frontend/src/store.js';
import { StreamAudioController } from '../frontend/src/audio_player.js';
import { clearMemAudioCache, putCachedAudioBlob } from '../frontend/src/cache.js';
import { initGlobalSettings, openGlobalSettings } from '../frontend/src/controllers/global_settings.js';
import { openModal, closeModal } from '../frontend/src/settings_ui.js';
import { Element, fakeDocument, fakeClock, microtasks } from './helpers/adv_dom.mjs';

const settle = () => new Promise(resolve => setImmediate(resolve));

test('paginate binary search calls fits() O(log N) times and preserves punctuation breaks', () => {
  const clauseA = '今天放学以后我们一起去车站前面那家新开的甜品店吃草莓蛋糕吧听说味道很好而且价格也非常实惠，';
  const clauseB = '如果时间还够的话还可以顺便去河边看看夕阳再慢慢走回家肯定会很开心的。';
  const text = clauseA + clauseB; // ~80 chars
  const longText = '一二三四五六七八九十'.repeat(6) + '，' + '甲乙丙丁戊己庚辛壬癸'.repeat(5) + '。'; // 112 chars

  let calls = 0;
  const pages = paginate(longText, candidate => {
    calls++;
    return countGraphemes(candidate) <= 65;
  });
  assert.equal(pages.join(''), longText);
  assert.deepEqual(pages, ['一二三四五六七八九十'.repeat(6) + '，', '甲乙丙丁戊己庚辛壬癸'.repeat(5) + '。']);
  assert.ok(calls <= 15, `expected O(log N) <= 15 fits() calls for 112-char line, got ${calls}`);

  calls = 0;
  const clausePages = paginate(text, candidate => {
    calls++;
    return countGraphemes(candidate) <= 50;
  });
  assert.equal(clausePages.join(''), text);
  assert.deepEqual(clausePages, [clauseA, clauseB]);
  assert.ok(calls <= 15, `expected <= 15 fits() calls, got ${calls}`);

  // pairSubtitle with fits also caps cuts in O(log N) calls.
  calls = 0;
  const subPages = pairSubtitle(longText, 2, candidate => {
    calls++;
    return countGraphemes(candidate) <= 65;
  });
  assert.equal(subPages.join(''), longText);
  assert.equal(subPages.length, 2);
  assert.ok(calls <= 15, `expected O(log N) <= 15 fits() calls in pairSubtitle, got ${calls}`);
});

test('textbox reads column width once per paginate and adv_app avoids redundant relayout/swap pagination', t => {
  const doc = fakeDocument();
  globalThis.document = doc;
  const clock = fakeClock();
  const frames = new Map();
  let frameId = 0;
  const listeners = new Map();
  const viewport = doc.createElement('div');
  const session = {
    id: 's_perf',
    settings: { ...DEFAULT_SESSION_SETTINGS, advTextIntervalMs: 0 },
    messages: [],
  };
  const dom = Object.fromEntries(['root', 'sidebar'].map(k => [k, doc.createElement('div')]));
  doc.body.appendChild(dom.root);
  doc.body.appendChild(dom.sidebar);

  const controller = {
    busy: false,
    on(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
      return () => listeners.get(type)?.delete(fn);
    },
    send: () => true,
    canRetry: () => false,
    stop() {},
  };
  const audio = { playLine: async () => 'ended', stopLine() {} };
  const app = mountAdv(dom, {
    controller,
    audio,
    clock,
    getSession: () => session,
    voiceEnabled: () => false,
    getCharacter: () => ({ id: 1, name: '角色' }),
    loadPortrait: async () => null,
    raf: fn => { frames.set(++frameId, fn); return frameId; },
    cancelRaf: id => frames.delete(id),
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    viewport,
    saveSettings: patch => Object.assign(session.settings, patch),
  });
  t.after(() => app.unmount());

  const stage = app.stage.stage;
  const col = stage.querySelector('.adv-text-column');
  let colReads = 0;
  let colWidth = 17;
  col.getBoundingClientRect = () => { colReads++; return { width: colWidth, height: 100 }; };
  for (const name of ['.adv-text-measurer', '.adv-subtitle-measurer']) {
    const el = stage.querySelector(name);
    el.getBoundingClientRect = () => ({ width: el.textContent.length, height: 100 });
  }

  const emit = (type, event) => { for (const fn of [...(listeners.get(type) || [])]) fn(event); };
  emit('turnstart', { originId: session.id, assistantMessage: { id: 'm1', lines: [] }, userMessage: { id: 'u1' } });
  const line = { index: 0, zh: '短中文第一句。第二句。', ja: 'とても長い日本語の文章です。分割が必要です。', emotion: 'gentle', act: {} };

  colReads = 0;
  emit('line', { messageId: 'm1', line });
  assert.equal(colReads, 1, 'initial line activation should read column width once');

  // swap_languages must repaginate once (not 4x).
  colReads = 0;
  app.action('swap_languages');
  assert.equal(colReads, 1, 'swap_languages must paginate exactly once');

  // Rapid burst of 10 resize events in the same frame triggers 1 leading + 1 trailing relayout (not 20).
  colReads = 0;
  colWidth = 22;
  for (let i = 0; i < 10; i++) viewport.dispatchEvent({ type: 'resize' });
  assert.equal(colReads, 1, 'leading resize relayout runs once per frame');
  assert.equal(frames.size, 1, 'cooldown rAF scheduled');

  const pending = [...frames.entries()];
  frames.clear();
  for (const [, fn] of pending) fn();
  assert.equal(colReads, 2, 'trailing resize runs once on next animation frame');

  // Unmount cancels any pending resize rAF cleanly.
  viewport.dispatchEvent({ type: 'resize' });
  assert.equal(frames.size, 1);
  app.unmount();
  assert.equal(frames.size, 0, 'unmount must cancel pending resize rAF');
});

test('sprite.js decodes whole-image once, skips v3 faceBack when faceStyle is null, and skips idle lip-sync polling', async t => {
  const doc = fakeDocument();
  const clock = fakeClock();
  const frames = new Map();
  let frameId = 0;
  const loads = [];
  class TrackedImage extends Element {
    constructor() { super('img', doc); }
    decode() {
      loads.push(this.src);
      return Promise.resolve();
    }
  }
  const spriteLayer = doc.createElement('div');
  const fxLayer = doc.createElement('div');
  const faceSlot = doc.createElement('div');
  const view = createSpriteView({
    spriteLayer, fxLayer, faceSlot,
    documentObj: doc, ImageClass: TrackedImage,
    now: clock.now, clock,
    raf: fn => { frames.set(++frameId, fn); return frameId; },
    cancelRaf: id => frames.delete(id),
  });
  t.after(() => view.destroy());

  const flush = () => {
    const q = [...frames.values()];
    frames.clear();
    q.forEach(fn => fn());
  };

  // 1. Whole-image model: decodes faceUrl once (not twice) and does not poll getRms().
  const v2Model = {
    defaultCostume: 'uniform',
    costumes: [{ id: 'uniform', faceRect: { x: 10, y: 10, width: 300, height: 320 }, headAnchor: { x: 160, y: 10 } }],
    sprites: { uniform: { smile: { file: '/whole/smile.webp' } } },
  };
  view.setModel(v2Model);
  const p1 = view.apply({ state: { outfit: 'uniform', face: 'smile' }, faceUrl: '/whole/smile.webp' });
  await microtasks(); flush(); await p1;
  assert.equal(loads.filter(u => u === '/whole/smile.webp').length, 1, 'whole-image should decode Image once');

  const voice = { rms: 0.08, calls: 0, getRms() { this.calls++; return this.rms; } };
  view.startLipSync({ audioPlayer: voice, characterVoice: true });
  clock.tick(500);
  assert.equal(voice.calls, 0, 'whole-image model must not poll getRms() at 30Hz');
  assert.equal(clock.timers.size, 0, 'no lip-sync timer should be scheduled for whole-image model');
  view.stopLipSync();

  // 2. v3 model without faceRect (faceStyle === null) and without mouth frames:
  // decodes only 1 copy per layer (stage only) and does not poll getRms().
  const v3NoFaceNoMouth = normalizePortrait({
    enabled: true, version: 3, defaultOutfit: 'uniform', defaultPose: 'a',
    canvases: { A: { width: 1000, height: 2000 } },
    outfits: { uniform: { name: '校服' } },
    poses: { a: { name: '站姿', canvas: 'A' } },
    faces: { plain: { label: 'plain', emotion: 'gentle' } },
    expression_sets: { gentle: [{ id: 'plain', strength: 3 }] },
    looks: {
      'a/uniform': {
        pose: 'a', outfit: 'uniform',
        crop: { left: 0, top: 0, width: 800, height: 1600 },
        defaultFace: 'plain',
        body: ['body'],
        faces: { plain: { layers: ['face_plain'], eyesClosed: false } },
      },
    },
    layers: {
      body: { canvas: 'A', rect: { x: 0, y: 0, width: 800, height: 1600 }, z: 0, opacity: 1, file: '/l/body.webp' },
      face_plain: { canvas: 'A', rect: { x: 200, y: 100, width: 300, height: 300 }, z: 2, opacity: 1, file: '/l/plain.webp' },
    },
  });
  loads.length = 0;
  view.setModel(v3NoFaceNoMouth);
  const plan = planLayers(v3NoFaceNoMouth, 'a/uniform', { face: 'plain' });
  const p2 = view.apply({ isV3: true, lookKey: 'a/uniform', state: { outfit: 'uniform', pose: 'a', face: 'plain' } });
  await microtasks(); flush(); await p2;
  assert.equal(loads.length, plan.items.length, 'v3 with faceStyle === null should decode only 1 copy per layer');

  view.startLipSync({ audioPlayer: voice, characterVoice: true });
  clock.tick(500);
  assert.equal(voice.calls, 0, 'v3 model without mouth frames must not poll getRms()');
  assert.equal(clock.timers.size, 0);
  view.stopLipSync();
});

test('adv.css .adv-voice-bar and @keyframes adv-voice-wave animate transform: scaleY instead of height', () => {
  const css = readFileSync(new URL('../frontend/src/adv/adv.css', import.meta.url), 'utf8');
  const barBlock = css.match(/\.adv-voice-bar\s*\{([^}]*)\}/)?.[1] || '';
  const keyframeBlock = css.match(/@keyframes\s+adv-voice-wave\s*\{([\s\S]*?)\r?\n\}/)?.[1] || '';

  assert.match(barBlock, /height:\s*calc\(16 \* var\(--u\)\)/);
  assert.match(barBlock, /transform-origin:\s*bottom/);
  assert.match(barBlock, /transform:\s*scaleY\(0\.1875\)/);
  assert.doesNotMatch(barBlock, /transition:\s*height/);

  assert.match(keyframeBlock, /transform:\s*scaleY\(0\.1875\)/);
  assert.match(keyframeBlock, /transform:\s*scaleY\(1\)/);
  assert.doesNotMatch(keyframeBlock, /\bheight\s*:/);
});

test('portrait_cache memoizes normalized portrait for identical cached raw manifests', async () => {
  let costumeReads = 0;
  let loadCalls = 0;
  const makeRaw = () => {
    const raw = {
      enabled: true,
      defaultCostume: 'uniform',
      sprites: { uniform: { smile: { file: '/art.webp', width: 800, height: 1600 } } },
      faces: { smile: { primary: 'gentle' } },
      expressionSets: { gentle: [{ id: 'smile' }] },
    };
    Object.defineProperty(raw, 'costumes', {
      enumerable: true,
      get() {
        costumeReads++;
        return [{ id: 'uniform', faceRect: { x: 0, y: 0, width: 400, height: 400 }, headAnchor: { x: 200, y: 0 } }];
      },
    });
    return raw;
  };

  let now = 1000;
  const cache = createPortraitCache(async () => { loadCalls++; return makeRaw(); }, () => now);
  const session = { settings: { voiceProfileId: 7, advOutfit: 'uniform' } };

  for (let i = 0; i < 5; i++) {
    const av = await cache.avatar(session);
    assert.ok(av && av.layers[0].file === '/art.webp');
  }
  assert.equal(loadCalls, 1);
  // JSON.stringify during expiry scan reads costumes once + normalizePortrait reads costumes once = 2 total across 5 avatar calls.
  const readsAfterFive = costumeReads;
  await cache.avatar(session);
  await cache.avatar(session);
  assert.equal(costumeReads, readsAfterFive, 'repeated avatar() calls on cached manifest must not re-run normalizePortrait');

  // After cache invalidation, a fresh manifest object is normalized again.
  cache.forget([7]);
  await cache.avatar(session);
  assert.equal(loadCalls, 2);
  assert.ok(costumeReads > readsAfterFive, 'fresh manifest after forget() should normalize the new payload');
});

test('telemetry_settings pauses 5s polling when switched off the dashboard tab and resumes on return', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const prevDoc = globalThis.document;
  const prevStorage = globalThis.localStorage;
  const prevFetch = globalThis.fetch;

  const doc = fakeDocument();
  globalThis.document = doc;
  globalThis.localStorage = { getItem: () => null, setItem() {} };

  const globalModal = doc.createElement('div');
  globalModal.id = 'globalModal';
  globalModal.className = 'overlay hidden';
  globalModal.hidden = true;
  const gTabs = doc.createElement('div');
  gTabs.id = 'gTabs';
  const tabBtns = {};
  const panels = {};
  for (const name of ['dashboard', 'models', 'inference']) {
    const btn = doc.createElement('button');
    btn.setAttribute('data-gtab', name);
    btn.dataset.gtab = name;
    btn.scrollIntoView = () => {};
    if (name === 'dashboard') btn.classList.add('active');
    gTabs.appendChild(btn);
    tabBtns[name] = btn;

    const panel = doc.createElement('div');
    panel.id = `gp-${name}`;
    if (name !== 'dashboard') panel.classList.add('hidden');
    doc.body.appendChild(panel);
    panels[name] = panel;
  }
  globalModal.appendChild(gTabs);
  doc.body.appendChild(globalModal);

  const dom = {
    globalModal,
    gTabs,
    gDashSovitsBadge: doc.createElement('span'),
    gDashSovitsStatus: doc.createElement('span'),
  };

  let engineReads = 0;
  let holdPending = false;
  const held = [];
  globalThis.fetch = async (url, options = {}) => {
    if (holdPending && ['/api/system/status', '/api/cache/stats', '/api/system/engine-status'].includes(String(url))) {
      return new Promise(resolve => held.push({ signal: options.signal, finish: () => resolve({ ok: true, status: 200, json: async () => ({}) }) }));
    }
    if (String(url).endsWith('/engine-status')) {
      engineReads++;
      return { ok: true, status: 200, json: async () => ({ state: 'ready', ready: true, message: '在线' }) };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };

  t.after(async () => {
    closeModal(globalModal);
    held.forEach(item => item.finish());
    await settle();
    initGlobalSettings({}, {});
    globalThis.document = prevDoc;
    globalThis.localStorage = prevStorage;
    globalThis.fetch = prevFetch;
  });

  initGlobalSettings(dom, { openModal, closeModal });

  // Open on dashboard: polls immediately and every 5s.
  openGlobalSettings('dashboard');
  await settle();
  assert.equal(engineReads, 1);
  t.mock.timers.tick(5000);
  await settle();
  assert.equal(engineReads, 2);

  // Switch away to models tab: stops 5s polling.
  tabBtns.models.click();
  await settle();
  t.mock.timers.tick(20000);
  await settle();
  assert.equal(engineReads, 2, 'must not keep 5s polling active while on models tab');

  // Switch back to dashboard: fetches immediately and resumes 5s polling.
  tabBtns.dashboard.click();
  await settle();
  assert.equal(engineReads, 3, 'returning to dashboard should refresh immediately');
  t.mock.timers.tick(5000);
  await settle();
  assert.equal(engineReads, 4);

  // Switching away during an in-flight telemetry refresh aborts the pending requests.
  holdPending = true;
  t.mock.timers.tick(5000);
  await settle();
  assert.equal(held.length, 3);
  tabBtns.inference.click();
  await settle();
  assert.ok(held.every(item => item.signal?.aborted), 'leaving dashboard must abort in-flight telemetry GETs');
  holdPending = false;

  // Close and reopen directly on models tab: zero telemetry reads.
  closeModal(globalModal);
  openGlobalSettings('models');
  await settle();
  t.mock.timers.tick(20000);
  await settle();
  assert.equal(engineReads, 4, 'opening directly to models tab must not poll telemetry');
});

test('store.js reads STORAGE_KEY once in writeState and skips redundant saveState in loadState', t => {
  const prevStorage = globalThis.localStorage;
  t.after(() => { globalThis.localStorage = prevStorage; });

  const map = new Map();
  let getCalls = 0;
  let setCalls = 0;
  globalThis.localStorage = {
    getItem(key) {
      if (key === 'gal2voice.chat.v1') getCalls++;
      return map.get(key) ?? null;
    },
    setItem(key, value) {
      if (key === 'gal2voice.chat.v1') setCalls++;
      map.set(key, String(value));
    },
    removeItem(key) { map.delete(key); },
  };

  // Initial load creates starter session and saves once (not twice).
  loadState();
  assert.equal(setCalls, 1, 'initial empty loadState should write once via makeStarterSession');

  // Reloading an already-normalized snapshot does not rewrite localStorage.
  getCalls = 0;
  setCalls = 0;
  loadState();
  assert.equal(getCalls, 1, 'loadState should read STORAGE_KEY once');
  assert.equal(setCalls, 0, 'loadState should skip redundant saveState when nothing changed');

  // Saving mutated state reads STORAGE_KEY once (reusing value from conflict check).
  getCalls = 0;
  setCalls = 0;
  storeState.sessions[0].title = '已修改标题';
  assert.equal(saveState(), true);
  assert.equal(getCalls, 1, 'writeState should read STORAGE_KEY once, not twice');
  assert.equal(setCalls, 1);
});

test('audio_player timeline stores only startTime and duration without retaining source or chunkGain', async () => {
  const prevWindow = globalThis.window;
  const prevCaches = globalThis.caches;
  const prevFetch = globalThis.fetch;

  class AudioContextMock {
    state = 'running';
    currentTime = 0;
    destination = {};
    sources = [];
    createGain() {
      return { gain: { value: 1, setValueAtTime() {}, linearRampToValueAtTime() {}, cancelScheduledValues() {} }, connect() {}, disconnect() {} };
    }
    createBufferSource() {
      const s = { connect() {}, disconnect() {}, start() {}, stop() {}, finish() { this.onended?.(); } };
      this.sources.push(s);
      return s;
    }
    async decodeAudioData() { return { duration: 2.0 }; }
    async close() { this.state = 'closed'; }
  }

  globalThis.window = { AudioContext: AudioContextMock };
  delete globalThis.caches;
  globalThis.fetch = async () => new Response(new Blob(['wav'], { type: 'audio/wav' }));
  clearMemAudioCache();

  const player = new StreamAudioController();
  try {
    const playing = player.playLine(0, [{ blob: new Blob(['wav'], { type: 'audio/wav' }) }]);
    await settle();
    assert.ok(player._linePlayState?.timeline.length === 1);
    const entry = player._linePlayState.timeline[0];
    assert.deepEqual(Object.keys(entry).sort(), ['duration', 'startTime']);
    assert.equal('source' in entry, false);
    assert.equal('chunkGain' in entry, false);
    player.ctx.currentTime = entry.startTime + 1.0;
    assert.equal(player.lineProgress(), 0.5);
    player.ctx.sources[0].finish();
    assert.equal(await playing, 'ended');
  } finally {
    await player.close();
    clearMemAudioCache();
    globalThis.window = prevWindow;
    globalThis.caches = prevCaches;
    globalThis.fetch = prevFetch;
  }
});

test('cache.js throttles Cache Storage keys() prune scans across individual chunk puts', async () => {
  const prevWindow = globalThis.window;
  const prevCaches = globalThis.caches;

  const entries = new Map();
  let keysCalls = 0;
  const storage = {
    async match(req) { return entries.get(req.url)?.clone(); },
    async put(req, res) { entries.set(req.url, res.clone()); },
    async delete(req) { return entries.delete(req.url); },
    async keys() { keysCalls++; return [...entries.keys()].map(k => new Request(k)); },
  };
  globalThis.caches = { open: async () => storage };
  globalThis.window = { caches: globalThis.caches };
  clearMemAudioCache();

  try {
    for (let i = 0; i < 5; i++) {
      await putCachedAudioBlob(`/audio/perf_${i}.wav`, new Blob(['wav'], { type: 'audio/wav' }));
    }
    await settle();
    assert.equal(keysCalls, 0, 'under write threshold, puts should not trigger cache.keys() scan');

    for (let i = 5; i < 10; i++) {
      await putCachedAudioBlob(`/audio/perf_${i}.wav`, new Blob(['wav'], { type: 'audio/wav' }));
    }
    await settle();
    assert.equal(keysCalls, 1, 'reaching write threshold triggers one prune scan');
  } finally {
    clearMemAudioCache();
    globalThis.window = prevWindow;
    globalThis.caches = prevCaches;
  }
});

test('backlog.js batches renderAll via DocumentFragment and updates live lines in O(1) without scanning listEl', t => {
  const doc = fakeDocument();
  let fragmentsCreated = 0;
  doc.createDocumentFragment = () => {
    fragmentsCreated++;
    const frag = new Element('fragment', doc);
    return frag;
  };
  const origReplaceChildren = Element.prototype.replaceChildren;
  const root = doc.createElement('div');
  doc.body.appendChild(root);

  const listeners = new Map();
  const controller = {
    busy: true,
    on(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
      return () => listeners.get(type)?.delete(fn);
    },
  };
  const emit = (type, event) => { for (const fn of [...(listeners.get(type) || [])]) fn(event); };

  const liveMsg = {
    id: 'm_live',
    role: 'assistant',
    ts: Date.now(),
    lines: [{ index: 0, zh: '第0句', ja: '0', audio: { status: 'pending', chunks: [] } }],
  };
  const session = {
    id: 's_log',
    messages: [{ id: 'u1', role: 'user', content: '你好', ts: Date.now() }, liveMsg],
  };

  // Support unwrapping fake fragment in replaceChildren for this test
  const patchedReplace = function (...children) {
    const flat = children.flatMap(c => (c.tagName === 'FRAGMENT' ? [...c.children] : [c]));
    return origReplaceChildren.apply(this, flat);
  };
  const origCreate = doc.createElement;
  doc.createElement = tag => {
    const el = origCreate(tag);
    el.replaceChildren = patchedReplace;
    return el;
  };

  const log = createBacklog(root, {
    controller,
    getSession: () => session,
    getLiveMessage: () => liveMsg,
    getSettings: () => DEFAULT_SESSION_SETTINGS,
    getCharacter: () => ({ name: '角色' }),
    voiceEnabled: () => true,
  });
  t.after(() => log.destroy());

  assert.equal(fragmentsCreated, 1, 'renderAll should build entries in a DocumentFragment');
  assert.equal(log.listElement.children.length, 2);

  let qsaCalls = 0;
  const origQsa = log.listElement.querySelectorAll.bind(log.listElement);
  log.listElement.querySelectorAll = sel => { qsaCalls++; return origQsa(sel); };

  const line1 = { index: 1, zh: '第1句', ja: '1', audio: { status: 'pending', chunks: [] } };
  liveMsg.lines.push(line1);
  emit('line', { messageId: 'm_live', line: line1 });
  assert.equal(qsaCalls, 0, 'live line update must use O(1) map lookup, not querySelectorAll');
  assert.equal(log.listElement.children.length, 3);

  emit('line_audio', { messageId: 'm_live', line: 1, status: 'ready', chunks: [{ index: 0, audio_url: '/1.wav' }] });
  assert.equal(qsaCalls, 0, 'live line_audio update must use O(1) map lookup, not querySelectorAll');
  const btn1 = log.listElement.children[2].querySelector('.adv-log-replay-btn');
  assert.equal(btn1.disabled, false, 'live line_audio update should enable replay button');
});
