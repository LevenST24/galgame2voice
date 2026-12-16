import assert from 'node:assert/strict';
import test from 'node:test';

const STORAGE_KEY = 'gal2voice.chat.v1';
const BACKUP_KEY = `${STORAGE_KEY}.backup`;
const LEGACY_V2_KEY = 'inkwell.chat.v2';
const LEGACY_V1_KEY = 'inkwell.chat.v1';

function createMemoryStorage(initial = {}, { quotaLimitBytes = Infinity, failKeys = new Set() } = {}) {
  const map = new Map(Object.entries(initial).map(([k, v]) => [k, String(v)]));
  const totalBytes = () => {
    let sum = 0;
    for (const [k, v] of map.entries()) sum += k.length + v.length;
    return sum;
  };
  return {
    getItem(key) {
      return map.has(key) ? map.get(key) : null;
    },
    setItem(key, value) {
      const str = String(value);
      if (failKeys.has(key)) {
        const err = new Error('QuotaExceededError');
        err.name = 'QuotaExceededError';
        throw err;
      }
      const prevLen = map.has(key) ? key.length + map.get(key).length : 0;
      const nextTotal = totalBytes() - prevLen + key.length + str.length;
      if (nextTotal > quotaLimitBytes) {
        const err = new Error('QuotaExceededError');
        err.name = 'QuotaExceededError';
        throw err;
      }
      map.set(key, str);
    },
    removeItem(key) {
      map.delete(key);
    },
    clear() {
      map.clear();
    },
    _dump() {
      return Object.fromEntries(map.entries());
    },
  };
}

async function importFreshStore(storage) {
  globalThis.localStorage = storage;
  const url = new URL(`../frontend/src/store.js?t=${Date.now()}_${Math.random()}`, import.meta.url);
  return import(url.href);
}

test('loadState creates a starter session on empty localStorage and persists it', async () => {
  const storage = createMemoryStorage();
  const store = await importFreshStore(storage);

  store.loadState();

  assert.equal(store.state.sessions.length, 1);
  assert.equal(store.state.activeId, store.state.sessions[0].id);
  assert.equal(store.state.sessions[0].messages[0].content, store.GREETING);
  assert.equal(store.getStorageStatus().ok, true);
  assert.equal(store.getStorageStatus().damaged, false);
  assert.ok(storage.getItem(STORAGE_KEY));
});

test('loadState migrates legacy inkwell.chat.v2 state and refreshes legacy starter greeting', async () => {
  const legacyGreeting = storeLegacyGreeting();
  const legacyPayload = {
    sessions: [
      {
        id: 's_legacy_1',
        title: '旧会话',
        messages: [
          { id: 'm_local_1', role: 'assistant', content: legacyGreeting, noVoice: true, ts: 1000 },
        ],
        createdAt: 1000,
        updatedAt: 2000,
      },
    ],
    activeId: 's_legacy_1',
    global: { voiceMode: false },
  };
  const storage = createMemoryStorage({
    [LEGACY_V2_KEY]: JSON.stringify(legacyPayload),
  });
  const store = await importFreshStore(storage);

  store.loadState();

  assert.equal(store.state.sessions.length, 1);
  assert.equal(store.state.sessions[0].id, 's_legacy_1');
  assert.equal(store.state.sessions[0].messages[0].content, store.GREETING);
  assert.equal(store.state.global.voiceMode, false);
  assert.ok(storage.getItem(STORAGE_KEY));
  const persisted = JSON.parse(storage.getItem(STORAGE_KEY));
  assert.equal(persisted.sessions[0].id, 's_legacy_1');
});

function storeLegacyGreeting() {
  return '欢迎使用 Gal2Voice。\n\n轮到你时，在文本框里打字后回车发送，或点麦克风说话。默认语音同步模式会等本句声音开始再出字，AUTO 等说完再翻句；点击画面也可先看文字。\n\n首页齿轮和聊天菜单的设置按钮都打开同一个设置中心：“角色与会话”选择音色和人设，“聊天体验”调整字幕与播放方式，“对话模型”配置模型。窗口顶部可关闭设置或返回首页。\n\n每个会话的上下文互相独立，切换回来时记录原样保留。';
}

test('loadState migrates legacy inkwell.chat.v1 when v2 and primary are absent', async () => {
  const legacyPayload = {
    sessions: [
      {
        id: 's_v1',
        title: 'V1会话',
        messages: [{ id: 'm_1', role: 'user', content: 'hi', ts: 1000 }],
        createdAt: 1000,
        updatedAt: 1000,
      },
    ],
    activeId: 's_v1',
  };
  const storage = createMemoryStorage({
    [LEGACY_V1_KEY]: JSON.stringify(legacyPayload),
  });
  const store = await importFreshStore(storage);

  store.loadState();

  assert.equal(store.state.sessions[0].id, 's_v1');
  assert.equal(store.state.activeId, 's_v1');
  assert.ok(storage.getItem(STORAGE_KEY));
});

test('corrupted primary storage falls back to backup, marks damaged, and blocks overwrite until resumed', async () => {
  const backupPayload = {
    sessions: [
      {
        id: 's_backup',
        title: '备份会话',
        messages: [{ id: 'm_1', role: 'user', content: 'preserved', ts: 1000 }],
        createdAt: 1000,
        updatedAt: 1000,
      },
    ],
    activeId: 's_backup',
  };
  const storage = createMemoryStorage({
    [STORAGE_KEY]: '{corrupted-json',
    [BACKUP_KEY]: JSON.stringify(backupPayload),
  });
  const store = await importFreshStore(storage);

  store.loadState();

  assert.equal(store.state.sessions[0].id, 's_backup');
  assert.equal(store.getDamagedSessionData(), '{corrupted-json');
  assert.equal(store.getStorageStatus().damaged, true);
  assert.equal(store.getStorageStatus().ok, false);
  assert.equal(storage.getItem(STORAGE_KEY), '{corrupted-json');

  // Subsequent saveState must not overwrite damaged primary data.
  assert.equal(store.saveState(), false);
  assert.equal(storage.getItem(STORAGE_KEY), '{corrupted-json');

  // resumeLocalSaving backs up damaged raw data and resumes normal saving.
  const resumed = store.resumeLocalSaving();
  assert.equal(resumed, true);
  assert.equal(store.getStorageStatus().ok, true);
  assert.equal(store.getStorageStatus().damaged, false);
  assert.equal(store.getDamagedSessionData(), null);
  assert.notEqual(storage.getItem(STORAGE_KEY), '{corrupted-json');
});

test('saveState evicts backup key and oldest inactive sessions on QuotaExceededError', async () => {
  const storage = createMemoryStorage({
    [BACKUP_KEY]: 'x'.repeat(500),
  });
  const store = await importFreshStore(storage);
  store.loadState();

  const oldSession = store.createSession('旧会话');
  oldSession.updatedAt = 1000;
  oldSession.messages = [
    { id: 'm_1', role: 'user', content: 'A'.repeat(400), ts: 1000 },
    { id: 'm_2', role: 'assistant', content: 'B'.repeat(400), ts: 1001 },
  ];
  const activeSession = store.createSession('当前会话');
  activeSession.updatedAt = 2000;
  activeSession.messages = [
    { id: 'm_3', role: 'user', content: 'hello', ts: 2000 },
  ];
  store.state.activeId = activeSession.id;

  // Set quota tight enough that full state + backup fails, but evicting oldSession succeeds.
  const fullSize = STORAGE_KEY.length + JSON.stringify({
    sessions: store.state.sessions,
    activeId: store.state.activeId,
    global: store.state.global,
  }).length;
  const evictedStorage = createMemoryStorage(
    { [BACKUP_KEY]: 'x'.repeat(500) },
    { quotaLimitBytes: fullSize - 100 },
  );
  globalThis.localStorage = evictedStorage;

  // Reset lastStoredRaw by reloading from empty? Instead, test with a fresh store whose localStorage
  // has a small quota after initial load.
  const store2 = await importFreshStore(createMemoryStorage({ [BACKUP_KEY]: 'x'.repeat(500) }));
  store2.loadState();
  const sOld = store2.createSession('旧会话');
  sOld.updatedAt = 1000;
  sOld.messages = [
    { id: 'm_1', role: 'user', content: 'A'.repeat(400), ts: 1000 },
    { id: 'm_2', role: 'assistant', content: 'B'.repeat(400), ts: 1001 },
  ];
  const sCur = store2.createSession('当前会话');
  sCur.updatedAt = 2000;
  sCur.messages = [{ id: 'm_3', role: 'user', content: 'hi', ts: 2000 }];
  store2.state.activeId = sCur.id;

  // Inject quota limit into the underlying storage by wrapping setItem.
  const origSetItem = globalThis.localStorage.setItem.bind(globalThis.localStorage);
  globalThis.localStorage.setItem = (k, v) => {
    if (k === STORAGE_KEY && v.length > fullSize - 100) {
      const err = new Error('QuotaExceededError');
      err.name = 'QuotaExceededError';
      throw err;
    }
    return origSetItem(k, v);
  };

  const ok = store2.saveState();
  assert.equal(ok, true);
  assert.equal(store2.getStorageStatus().ok, true);
  assert.equal(sOld.messages.length, 0);
  assert.equal(sOld.hasServerMessages, true);
  assert.equal(sOld.lastLine, 'B'.repeat(400));
  assert.equal(sCur.messages.length, 1);
});

test('saveState restores evicted sessions and reports error when quota cannot be satisfied', async () => {
  const storage = createMemoryStorage();
  const store = await importFreshStore(storage);
  store.loadState();

  const sOld = store.createSession('旧会话');
  sOld.updatedAt = 1000;
  sOld.messages = [{ id: 'm_1', role: 'user', content: 'keep me', ts: 1000 }];
  const sCur = store.createSession('当前会话');
  sCur.updatedAt = 2000;
  sCur.messages = [{ id: 'm_2', role: 'user', content: 'active', ts: 2000 }];
  store.state.activeId = sCur.id;

  // Force all writes to STORAGE_KEY to throw QuotaExceededError.
  storage.setItem = (k) => {
    if (k === STORAGE_KEY) {
      const err = new Error('QuotaExceededError');
      err.name = 'QuotaExceededError';
      throw err;
    }
  };

  const ok = store.saveState();
  assert.equal(ok, false);
  assert.equal(store.getStorageStatus().ok, false);
  assert.equal(sOld.messages.length, 1);
  assert.equal(sOld.messages[0].content, 'keep me');
});

test('storageChangedByAnotherPage detects external writes and pauses saveState', async () => {
  const storage = createMemoryStorage();
  const store = await importFreshStore(storage);
  store.loadState();

  assert.equal(store.storageChangedByAnotherPage(), false);
  storage.setItem(STORAGE_KEY, '{"sessions":[],"activeId":null}');
  assert.equal(store.storageChangedByAnotherPage(), true);
  assert.equal(store.saveState(), false);
  assert.equal(store.getStorageStatus().ok, false);
});
