import assert from 'node:assert/strict';
import { test, beforeEach, afterEach } from 'node:test';
import {
  clearMemAudioCache, fetchAndCacheAudio, loadAudioBlob, putCachedAudioBlob, setPrivacyMode,
} from '../frontend/src/cache.js';
import { initApp } from '../frontend/src/main.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

// GALGAME2VOICE_PRIVACY_MODE promises voice is not cached: the page must not keep
// generated clips in the browser's persistent Cache Storage either.
const URL_ = '/audio/chunk_0_0123456789ab.wav';
const storageUrl = key => `https://gal2voice.local/audio_cache/${encodeURIComponent(key)}`;
const settle = () => new Promise(resolve => setTimeout(resolve, 20));

let entries, serverHasFile, fetchCalls;
beforeEach(() => {
  clearMemAudioCache();
  entries = new Map();
  fetchCalls = [];
  const storage = {
    async match(req) { return entries.get(req.url)?.clone(); },
    async put(req, res) { entries.set(req.url, res.clone()); },
    async delete(req) { return entries.delete(req.url); },
    async keys() { return [...entries.keys()].map(k => new Request(k)); },
  };
  globalThis.caches = { open: async () => storage };
  globalThis.window = { caches: globalThis.caches };
  serverHasFile = true;
  globalThis.fetch = async (url, options = {}) => {
    fetchCalls.push({ url: String(url), options });
    return serverHasFile
      ? new Response(new Blob(['RIFF voice line'], { type: 'audio/wav' }))
      : new Response('', { status: 404 });
  };
});
afterEach(() => {
  setPrivacyMode(false);
  clearMemAudioCache();
  delete globalThis.caches; delete globalThis.window; delete globalThis.fetch;
});

async function replayAfterReload() {
  clearMemAudioCache();   // page reloaded
  serverHasFile = false;  // retention cleaner removed the clip
  try { return await loadAudioBlob(URL_); } catch { return null; }
}

test('privacy mode keeps generated voice out of the browser disk cache', async () => {
  setPrivacyMode(true);
  assert.ok(await fetchAndCacheAudio(URL_), 'the clip still plays this session');
  await settle();
  assert.equal(entries.size, 0);
  assert.equal(fetchCalls[0].options.cache, 'no-store', 'must not store or reuse generated voice in browser HTTP cache');
  assert.equal(await replayAfterReload(), null);
});

test('privacy mode does not replay a clip stored before it was turned on', async () => {
  entries.set(storageUrl('audio/chunk_0_0123456789ab.wav'), new Response(new Blob(['old'], { type: 'audio/wav' })));
  setPrivacyMode(true);
  assert.equal(await replayAfterReload(), null);
});

test('privacy mode still keeps the player\'s own mic recordings', async () => {
  setPrivacyMode(true);
  await putCachedAudioBlob('user_m1', new Blob(['mic'], { type: 'audio/webm' }));
  assert.ok(entries.has(storageUrl('user_m1')));
});

test('without privacy mode generated voice is cached and replayed as before', async () => {
  await fetchAndCacheAudio(URL_);
  await settle();
  assert.equal(entries.size, 1);
  assert.equal(fetchCalls[0].options.cache, undefined);
  const replayed = await replayAfterReload();
  assert.equal(await replayed?.text(), 'RIFF voice line');
});

test('privacy mode is still applied after startup 401 token prompt is retried via toast', async t => {
  const doc = fakeDocument();
  doc.querySelectorAll = selector => doc.body.querySelectorAll(selector);
  const root = doc.body.appendChild(doc.createElement('div'));
  root.id = 'advRoot';
  const toastRoot = doc.body.appendChild(doc.createElement('div'));
  toastRoot.id = 'toastRoot';
  const local = new Map();
  const session = new Map();
  let allowAuth = false;
  let titleOpened = false;

  const loc = { search: '', hash: '', origin: 'http://privacy.test' };
  globalThis.document = doc;
  globalThis.location = loc;
  globalThis.localStorage = {
    getItem: k => local.get(k) ?? null,
    setItem: (k, v) => local.set(k, v),
    removeItem: k => local.delete(k),
  };
  const baseFetch = async (url, options = {}) => {
    const path = String(url);
    const auth = new Headers(options.headers || {}).get('Authorization');
    if (path.startsWith('/audio/')) {
      return new Response(new Blob(['RIFF voice line'], { type: 'audio/wav' }));
    }
    if (auth !== 'Bearer good-token') {
      return Response.json({ detail: 'Unauthorized' }, { status: 401 });
    }
    if (path === '/api/config') {
      return Response.json({ status: 'ok', settings: {}, privacy_mode: true });
    }
    if (path.startsWith('/api/chat/sessions')) {
      return Response.json({ sessions: [], has_more: false });
    }
    if (path === '/api/voice/profiles') {
      return Response.json({ profiles: [], active_profile_id: null });
    }
    if (path === '/api/providers') {
      return Response.json({ providers: [], presets: [] });
    }
    return Response.json({ status: 'ok', backgrounds: [], settings: {} });
  };
  globalThis.window = {
    innerWidth: 1280,
    location: loc,
    caches: globalThis.caches,
    sessionStorage: {
      getItem: k => session.get(k) ?? null,
      setItem: (k, v) => session.set(k, v),
      removeItem: k => session.delete(k),
    },
    // Initial boot prompt is dismissed; retrying via the 401 toast supplies the token.
    prompt: () => (allowAuth ? 'good-token' : null),
    fetch: baseFetch,
  };
  globalThis.fetch = (...args) => globalThis.window.fetch(...args);

  const app = initApp({
    dom: { advRoot: root },
    renderSessionList() {},
    showTitle: () => { titleOpened = true; return { destroy() {} }; },
  });
  t.after(() => {
    for (const toast of toastRoot.children) clearTimeout(toast._timer);
    app.conversation.stop();
    app.adv?.unmount();
    delete globalThis.document;
    delete globalThis.location;
    delete globalThis.localStorage;
  });

  await app.ready;
  await settle();
  assert.equal(titleOpened, false, 'title should stay deferred while 401 is unresolved');

  // Click the toast's "输入访问令牌" button to authenticate and retry startup sync.
  const actionBtn = toastRoot.querySelector('button');
  assert.ok(actionBtn, 'expected 401 toast action button');
  allowAuth = true;
  actionBtn.click();
  await settle();
  assert.equal(titleOpened, true, 'startup sync should finish and open title after token entry');

  assert.ok(await fetchAndCacheAudio(URL_));
  await settle();
  assert.equal(entries.size, 0, 'privacy_mode must be active after 401 recovery without opening settings');
});
