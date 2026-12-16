import test from 'node:test';
import assert from 'node:assert/strict';

function createLocalStorageMock(initial = {}) {
  const map = new Map(Object.entries(initial));
  return {
    getItem(k) { return map.has(k) ? map.get(k) : null; },
    setItem(k, v) { map.set(k, String(v)); },
    removeItem(k) { map.delete(k); },
    clear() { map.clear(); },
    key(i) { return [...map.keys()][i] ?? null; },
    get length() { return map.size; },
    _map: map,
  };
}

globalThis.localStorage = createLocalStorageMock();

const store = await import('../frontend/src/store.js');
const cache = await import('../frontend/src/cache.js');

test('store: loadState initializes default session with starter greeting when storage is empty', () => {
  globalThis.localStorage.clear();
  store.loadState();

  assert.equal(store.state.sessions.length, 1);
  const active = store.getActive();
  assert.ok(active);
  assert.equal(active.id, store.state.activeId);
  assert.equal(active.messages.length, 1);
  assert.equal(store.isStarterGreeting(active.messages[0]), true);
  assert.equal(store.getStorageStatus().damaged, false);
  assert.equal(store.getDamagedSessionData(), null);
});

test('store: loadState handles corrupted JSON and blocks saveState until resumeLocalSaving', () => {
  globalThis.localStorage.clear();
  globalThis.localStorage.setItem('gal2voice.chat.v1', '{not valid json');

  store.loadState();
  assert.equal(store.getDamagedSessionData(), '{not valid json');
  assert.equal(store.getStorageStatus().damaged, true);

  // saveState must refuse to overwrite damaged data
  const saved = store.saveState();
  assert.equal(saved, false);
  assert.equal(store.getStorageStatus().ok, false);
  assert.equal(globalThis.localStorage.getItem('gal2voice.chat.v1'), '{not valid json');

  // resumeLocalSaving backs up damaged raw data and writes current state
  const resumed = store.resumeLocalSaving();
  assert.equal(resumed, true);
  assert.equal(store.getStorageStatus().damaged, false);
  assert.equal(store.getDamagedSessionData(), null);
  const backupKeys = [...globalThis.localStorage._map.keys()].filter(k => k.startsWith('gal2voice.chat.v1.damaged.'));
  assert.equal(backupKeys.length, 1);
  assert.equal(globalThis.localStorage.getItem(backupKeys[0]), '{not valid json');
});

test('store: storageChangedByAnotherPage detects external modification and pauses saving', () => {
  globalThis.localStorage.clear();
  store.loadState();
  assert.equal(store.storageChangedByAnotherPage(), false);

  const statuses = [];
  const unsub = store.onStorageStatus(s => statuses.push(s));
  try {
    globalThis.localStorage.setItem('gal2voice.chat.v1', '{"sessions":[],"activeId":null}');
    assert.equal(store.storageChangedByAnotherPage(), true);
    assert.equal(store.saveState(), false);
    assert.equal(store.getStorageStatus().ok, false);
    assert.ok(statuses.some(s => s.ok === false));
  } finally {
    unsub();
  }
});

test('store: session lifecycle, autoTitle, sessionsByRecent, and deleteSession', () => {
  globalThis.localStorage.clear();
  store.loadState();

  const s1 = store.createSession('新对话');
  s1.updatedAt = 1000;
  const s2 = store.createSession('自定义标题');
  s2.updatedAt = 3000;

  assert.equal(store.isPlaceholderTitle('新对话'), true);
  assert.equal(store.isPlaceholderTitle('自定义标题'), false);

  store.addMessage('user', '第一句话很长很长'.repeat(5), s1.id);
  store.autoTitle(s1);
  assert.ok(s1.title.endsWith('…'));
  assert.ok(s1.title.length <= 21);

  s2.updatedAt = s1.updatedAt + 1000;
  const recent = store.sessionsByRecent([s1, s2]);
  assert.equal(recent[0].id, s2.id);

  assert.equal(store.getSession('nonexistent'), null);
  assert.equal(store.getSession(s1.id)?.id, s1.id);

  store.deleteSession(s2.id);
  assert.equal(store.getSession(s2.id), null);
  assert.ok(store.getActive());
});

test('store: prepareSessionImport validates input and applySessionImport restores voiceProfileId', () => {
  globalThis.localStorage.clear();
  store.loadState();

  assert.throws(() => store.prepareSessionImport('{bad'), /无法读取 JSON/);
  assert.throws(() => store.prepareSessionImport(JSON.stringify({ format: 'other', version: 1 })), /备份格式或版本不受支持/);
  assert.throws(() => store.prepareSessionImport(JSON.stringify({ format: 'galgame2voice.chat', version: 1, sessions: [] })), /备份中没有聊天会话/);

  const tooMany = Array.from({ length: 10001 }, (_, i) => ({ id: `s_${i}`, title: 't', messages: [] }));
  assert.throws(
    () => store.prepareSessionImport(JSON.stringify({ format: 'galgame2voice.chat', version: 1, sessions: tooMany })),
    /超过 10000 个会话/,
  );

  const validRaw = JSON.stringify({
    format: 'galgame2voice.chat',
    version: 1,
    sessions: [
      {
        id: 'orig_1',
        title: '导入会话',
        characterName: '小春',
        messages: [{ id: 'm1', role: 'assistant', content: store.LEGACY_GREETINGS[0], noVoice: true }],
      },
    ],
  });
  const incoming = store.prepareSessionImport(validRaw);
  assert.equal(incoming.sessions.length, 1);
  assert.match(incoming.sessions[0].id, /^s_import_/);
  assert.equal(incoming.sessions[0].messages[0].content, store.GREETING);

  const result = store.applySessionImport(incoming, [{ id: incoming.sessions[0].id, voice_profile_id: 42 }]);
  assert.equal(result.count, 1);
  assert.equal(result.restoredCount, 1);
  assert.equal(result.saved, true);
  assert.equal(store.getActive()?.settings.voiceProfileId, 42);
  assert.equal(store.getActive()?.characterName, undefined);
});

test('cache: isDemoAudioKey, getAudioCacheToken, and clearMemAudioCache', async () => {
  cache.clearMemAudioCache();
  assert.equal(cache.isDemoAudioKey('/static/demo/hello.wav'), true);
  assert.equal(cache.isDemoAudioKey('https://example.com/static/demo/a.mp3'), true);
  assert.equal(cache.isDemoAudioKey('audio/line1.wav'), false);

  const t0 = cache.getAudioCacheToken('audio/a.wav');
  assert.match(t0, /:none$/);

  const blob = new Blob(['abc'], { type: 'audio/wav' });
  await cache.putCachedAudioBlob('audio/a.wav', blob);
  const t1 = cache.getAudioCacheToken('audio/a.wav');
  assert.notEqual(t1, t0);
  assert.ok(!t1.endsWith(':none'));

  const got = await cache.getCachedAudioBlob('audio/a.wav');
  assert.equal(got, blob);

  cache.clearMemAudioCache();
  const t2 = cache.getAudioCacheToken('audio/a.wav');
  assert.match(t2, /:none$/);
  assert.notEqual(t2, t0);
});

test('cache: enforces MAX_MEM_AUDIO_ENTRIES (50) LRU eviction and MAX_KEY_STATES (100) bound', async () => {
  cache.clearMemAudioCache();
  for (let i = 0; i < 55; i++) {
    await cache.putCachedAudioBlob(`mem_key_${i}`, new Blob([`v${i}`]));
  }
  // Oldest 5 should be evicted from memory cache
  for (let i = 0; i < 5; i++) {
    assert.equal(await cache.getCachedAudioBlob(`mem_key_${i}`), null);
  }
  // Newest 50 should still be present
  assert.ok(await cache.getCachedAudioBlob('mem_key_54'));

  // Exceed MAX_KEY_STATES (100)
  cache.clearMemAudioCache();
  for (let i = 0; i < 105; i++) {
    await cache.putCachedAudioBlob(`state_key_${i}`, new Blob([`s${i}`]));
  }
  assert.match(cache.getAudioCacheToken('state_key_0'), /:none$/);
  assert.ok(!cache.getAudioCacheToken('state_key_104').endsWith(':none'));
});

test('cache: loadAudioBlob error handling and loadAudioBuffer decode failure', async () => {
  cache.clearMemAudioCache();
  cache.setPrivacyMode(false);
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async () => new Response('missing', { status: 404 });
    await assert.rejects(
      () => cache.loadAudioBlob('https://example.test/fail.wav', { bypassCache: true }),
      (err) => err && err.status === 404,
    );

    globalThis.fetch = async () => new Response(new Blob([]), { status: 200 });
    await assert.rejects(
      () => cache.loadAudioBlob('https://example.test/empty.wav', { bypassCache: true }),
      /音频文件为空/,
    );

    const validBlob = new Blob(['hello'], { type: 'audio/wav' });
    await assert.rejects(
      () => cache.loadAudioBuffer(async () => { throw new Error('bad codec'); }, { blob: validBlob }),
      /bad codec/,
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});
