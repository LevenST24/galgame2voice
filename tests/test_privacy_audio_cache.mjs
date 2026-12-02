import assert from 'node:assert/strict';
import { test, beforeEach, afterEach } from 'node:test';
import {
  clearMemAudioCache, fetchAndCacheAudio, loadAudioBlob, putCachedAudioBlob, setPrivacyMode,
} from '../frontend/src/cache.js';

// GALGAME2VOICE_PRIVACY_MODE promises voice is not cached: the page must not keep
// generated clips in the browser's persistent Cache Storage either.
const URL_ = '/audio/chunk_0_0123456789ab.wav';
const storageUrl = key => `https://gal2voice.local/audio_cache/${encodeURIComponent(key)}`;
const settle = () => new Promise(resolve => setTimeout(resolve, 20));

let entries, serverHasFile;
beforeEach(() => {
  clearMemAudioCache();
  entries = new Map();
  const storage = {
    async match(req) { return entries.get(req.url)?.clone(); },
    async put(req, res) { entries.set(req.url, res.clone()); },
    async delete(req) { return entries.delete(req.url); },
    async keys() { return [...entries.keys()].map(k => new Request(k)); },
  };
  globalThis.caches = { open: async () => storage };
  globalThis.window = { caches: globalThis.caches };
  serverHasFile = true;
  globalThis.fetch = async () => serverHasFile
    ? new Response(new Blob(['RIFF voice line'], { type: 'audio/wav' }))
    : new Response('', { status: 404 });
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
  const replayed = await replayAfterReload();
  assert.equal(await replayed?.text(), 'RIFF voice line');
});
