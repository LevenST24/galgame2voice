// Quota eviction drops local message copies. Microphone voiceKey/dur must survive
// the later history read, and the recording cache must not be pruned first.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { fakeDocument } from './helpers/adv_dom.mjs';
import { initApp } from '../frontend/src/main.js';
import { state, loadState, saveState } from '../frontend/src/store.js';
import { clearMemAudioCache, getCachedAudioBlob, putCachedAudioBlob } from '../frontend/src/cache.js';

const KEY = 'gal2voice.chat.v1';

test('quota trim keeps microphone recordings for another chat and for older history', async () => {
  const row = (id, role, content) => ({
    id, role, content_chinese: content, content_japanese: '', audio_url: '', created_at: '2026-06-01 00:00:00',
  });
  const nowMsgs = [];
  const nowServer = [];
  for (let i = 1; i <= 51; i++) {
    const userId = i * 2 - 1;
    const asstId = i * 2;
    const userContent = i === 1 ? '早先' : i === 51 ? '最近' : `问${i}`;
    const asstContent = `${i}${'啊'.repeat(40)}`;
    const user = { id: `u_${i}`, role: 'user', content: userContent, ts: userId };
    if (i === 1) Object.assign(user, { voiceKey: 'user_old', dur: 1.2 });
    if (i === 51) Object.assign(user, { voiceKey: 'user_new', dur: 1.1 });
    nowMsgs.push(user, {
      id: `m_${asstId}`, role: 'assistant', content: asstContent, ts: asstId,
      serverMessageId: asstId, serverUserMessageId: userId,
    });
    nowServer.push(row(userId, 'user', userContent), row(asstId, 'assistant', asstContent));
  }
  const otherMsgs = [
    { id: 'u_other', role: 'user', content: '另一段', ts: 1, voiceKey: 'user_other', dur: 1.4 },
    { id: 'm_202', role: 'assistant', content: '在', ts: 2, serverMessageId: 202, serverUserMessageId: 201 },
  ];
  const chat = (id, title, updatedAt, messages) => ({
    id, title, createdAt: updatedAt, updatedAt, settings: {}, messages,
  });
  const storage = {
    values: new Map(), limit: Infinity,
    getItem(key) { return this.values.get(key) ?? null; },
    removeItem(key) { this.values.delete(key); },
    setItem(key, value) {
      if (value.length > this.limit) {
        const error = new Error('quota');
        error.name = 'QuotaExceededError';
        throw error;
      }
      this.values.set(key, String(value));
    },
  };
  storage.values.set(KEY, JSON.stringify({
    sessions: [chat('s_other', '其他', 1000, otherMsgs), chat('s_now', '当前', 2000, nowMsgs)],
    activeId: 's_now', global: { voiceMode: true, ttsPreset: '' },
  }));
  globalThis.localStorage = storage;
  loadState();
  const emptied = JSON.parse(storage.getItem(KEY));
  const emptiedOther = emptied.sessions.find((item) => item.id === 's_other');
  emptiedOther.messages = [];
  emptiedOther.lastLine = '在';
  emptiedOther.hasServerMessages = true;
  storage.limit = JSON.stringify(emptied).length - 1;
  assert.equal(saveState(), true);
  const saved = JSON.parse(storage.getItem(KEY));
  assert.equal(saved.sessions.find((item) => item.id === 's_other').messages.length, 0);
  assert.ok(saved.sessions.find((item) => item.id === 's_now').messages.length < 102);
  assert.equal(state.sessions.find((item) => item.id === 's_now').messages.length, 102);
  storage.limit = Infinity;

  const entries = new Map();
  const bucket = {
    async match(req) { return entries.get(req.url)?.clone(); },
    async put(req, response) { entries.set(req.url, response.clone()); },
    async delete(req) { return entries.delete(req.url); },
    async keys() { return [...entries.keys()].map((key) => new Request(key)); },
  };
  const caches = { open: async () => bucket };
  const doc = fakeDocument();
  doc.querySelectorAll = (selector) => doc.body.querySelectorAll(selector);
  globalThis.document = doc;
  const root = doc.body.appendChild(doc.createElement('div'));
  root.id = 'advRoot';
  const loc = { search: '', hash: '', origin: 'http://home.test', reload() {} };
  globalThis.location = loc;
  globalThis.caches = caches;
  const page = (rows, beforeId) => {
    const eligible = beforeId ? rows.filter((message) => message.id < beforeId) : rows;
    const messages = eligible.length > 100 ? eligible.slice(-100) : eligible;
    return { count: messages.length, has_more: eligible.length > 100, oldest_id: messages[0]?.id ?? null, messages };
  };
  globalThis.fetch = async (url) => {
    const path = String(url);
    if (path.includes('/api/chat/history')) {
      const query = new URL(path, 'http://local').searchParams;
      const beforeId = Number(query.get('before_id')) || null;
      const rows = query.get('session_id') === 's_other'
        ? [row(201, 'user', '另一段'), row(202, 'assistant', '在')] : nowServer;
      return Response.json(page(rows, beforeId));
    }
    if (path.includes('/api/chat/sessions')) {
      return Response.json({
        has_more: false,
        sessions: [
          { id: 's_now', title: '当前', created_at: '2026-06-01 00:00:02', updated_at: '2026-06-01 00:00:02', message_count: nowServer.length, last_message: '啊', settings: {} },
          { id: 's_other', title: '其他', created_at: '2026-06-01 00:00:01', updated_at: '2026-06-01 00:00:01', message_count: 2, last_message: '在', settings: {} },
        ],
      });
    }
    if (path.includes('/api/providers')) {
      return Response.json({ providers: [{ id: 'deepseek', name: 'DeepSeek', chat_model: 'deepseek-chat', api_key: 'sk-****', is_active: true }], presets: [] });
    }
    return Response.json({});
  };
  globalThis.window = {
    innerWidth: 1280, location: loc, caches, fetch: globalThis.fetch,
    sessionStorage: { getItem: () => '', setItem() {}, removeItem() {} },
  };
  await putCachedAudioBlob('user_old', new Blob(['old-mic']));
  await putCachedAudioBlob('user_new', new Blob(['new-mic']));
  await putCachedAudioBlob('user_other', new Blob(['other-mic']));
  clearMemAudioCache();
  const app = initApp({ dom: { advRoot: root }, renderSessionList() {} });
  try {
    await app.ready;
    for (let i = 0; i < 30; i++) await new Promise((resolve) => setTimeout(resolve, 0));
    const opened = state.sessions.find((item) => item.id === 's_now');
    await app.loadOlderSessionHistory(opened);
    const early = opened.messages.find((message) => message.content === '早先');
    const recent = opened.messages.find((message) => message.content === '最近');
    await app.switchSession('s_other');
    const other = state.sessions.find((item) => item.id === 's_other').messages.find((message) => message.content === '另一段');
    const heard = async (key) => {
      clearMemAudioCache();
      const blob = await getCachedAudioBlob(key);
      return blob ? blob.text() : null;
    };
    assert.equal(`${early?.voiceKey}|${early?.dur}|${await heard('user_old')}`, 'user_old|1.2|old-mic');
    assert.equal(`${recent?.voiceKey}|${await heard('user_new')}`, 'user_new|new-mic');
    assert.equal(`${other?.voiceKey}|${other?.dur}|${await heard('user_other')}`, 'user_other|1.4|other-mic');
  } finally {
    app.conversation?.stop?.();
    app.adv?.unmount?.();
  }
});
