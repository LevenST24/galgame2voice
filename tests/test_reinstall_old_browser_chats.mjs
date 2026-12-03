// A new version unzipped into a new folder (empty database, ids restart at 1), or an older
// data folder restored, opened at the same address: the browser still holds chats saved by
// the other database, which only this browser has.
import assert from 'node:assert/strict';
import test from 'node:test';
import { initApp } from '../frontend/src/main.js';
import { state, DEFAULT_SESSION_SETTINGS, DEFAULT_GLOBAL, GREETING } from '../frontend/src/store.js';
import { fakeDocument } from './helpers/adv_dom.mjs';
import { fakeChatStream, tick } from './helpers/chat_stream.mjs';

const KEY = 'gal2voice.chat.v1';
const TS = '2026-12-02 10:00:00';

// Old install: profile 2 was 芳乃. Ids 3-6 are the old database's, and a recording sits on m_3.
function oldBrowserCopy() {
  const t = Date.now() - 3600_000;
  return { sessions: [{
    id: 's_mx1old_abc123', title: '和芳乃的约定', createdAt: t, updatedAt: t,
    settings: { ...DEFAULT_SESSION_SETTINGS, voiceProfileId: 2, advOutfit: 'yukata' },
    messages: [
      { id: 'm_3', role: 'user', content: '芳乃，明天一起去神社吧', ts: t, voiceKey: 'user_m_3' },
      { id: 'm_4', role: 'assistant', content: '好的，我等你。', lines: [{ index: 0, zh: '好的，我等你。', ja: 'はい、待っています。' }], ts: t },
      { id: 'm_5', role: 'user', content: '记得穿浴衣哦', ts: t },
      { id: 'm_6', role: 'assistant', content: '嗯，一定。', lines: [{ index: 0, zh: '嗯，一定。', ja: 'うん、必ず。' }], ts: t },
    ] }], activeId: 's_mx1old_abc123', global: { ...DEFAULT_GLOBAL } };
}
const OLD_ID = 's_mx1old_abc123';

// New install: two freshly imported characters, ids restart at 1. Id 2 is now 茉子.
const NEW_PROFILES = [{ id: 1, name: '丛雨', system_prompt: '' }, { id: 2, name: '茉子', system_prompt: '' }];

function fakeServer({ sessions = [], failImport = false, delaySessions = false } = {}) {
  const server = { sessions: new Map(), nextId: 1, failImport, delaySessions, imports: [], switches: [] };
  for (const s of sessions) server.sessions.set(s.id, { voice_profile_id: null, settings: {}, messages: [], ...s });
  server.addMessage = (sessionId, row) => {
    if (!server.sessions.has(sessionId)) server.sessions.set(sessionId, { id: sessionId, title: '新对话', voice_profile_id: null, settings: {}, messages: [] });
    const message = { id: server.nextId++, created_at: TS, ...row };
    server.sessions.get(sessionId).messages.push(message);
    return message.id;
  };
  return server;
}

function install(t, storage, server) {
  const doc = fakeDocument();
  doc.querySelectorAll = selector => doc.body.querySelectorAll(selector);
  const root = doc.createElement('div'); root.id = 'advRoot'; doc.body.appendChild(root);
  const toasts = doc.createElement('div'); toasts.id = 'toastRoot'; doc.body.appendChild(toasts);
  globalThis.document = doc;
  globalThis.localStorage = { getItem: k => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, v), removeItem: k => storage.delete(k) };
  globalThis.location = { origin: 'http://127.0.0.1:8000' };
  globalThis.window = { innerWidth: 1280, location: { search: '', hash: '', origin: 'http://127.0.0.1:8000' },
    sessionStorage: { getItem: () => '', setItem() {}, removeItem() {} }, prompt: () => null };
  const stream = fakeChatStream();
  globalThis.window.fetch = async (url, options = {}) => {
    const target = String(url); const method = options.method || 'GET';
    const body = options.body && typeof options.body === 'string' ? JSON.parse(options.body) : null;
    if (target.includes('/api/chat/stream')) return stream.fetch(url, options);
    if (target.includes('/api/chat/import')) {
      server.imports.push(body);
      if (server.failImport) return Response.json({ detail: 'invalid' }, { status: 422 });
      const messageIds = {};
      for (const s of body.sessions) {
        if (server.sessions.has(s.id)) return Response.json({ detail: 'exists' }, { status: 409 });
        server.sessions.set(s.id, { id: s.id, title: s.title, voice_profile_id: null, settings: { ...s.settings, voiceProfileId: null }, messages: [] });
        messageIds[s.id] = s.messages.map(m => server.addMessage(s.id, { role: m.role, content_chinese: m.content, content_japanese: m.japanese, lines: m.lines }));
      }
      return Response.json({ status: 'ok', count: body.sessions.length, restored_sessions: [], message_ids: messageIds });
    }
    if (target.includes('/api/chat/sessions') && method === 'GET') {
      if (server.delaySessions) { for (let i = 0; i < 5; i++) await tick(); }
      const list = [...server.sessions.values()].map(s => ({ id: s.id, title: s.title, voice_profile_id: s.voice_profile_id,
        created_at: TS, updated_at: TS, message_count: s.messages.length, last_message: s.messages.at(-1)?.content_chinese ?? null, settings: s.settings }));
      return Response.json({ sessions: list, has_more: false, count: list.length });
    }
    if (target.includes('/api/chat/sessions') && method === 'POST') {
      const row = server.sessions.get(body.id) || { id: body.id, messages: [] };
      server.sessions.set(body.id, { ...row, title: body.title, voice_profile_id: body.voice_profile_id ?? null, settings: body.settings || {} });
      return Response.json({ status: 'ok' });
    }
    if (target.includes('/api/chat/history')) {
      const id = new URL(target, 'http://x').searchParams.get('session_id');
      const messages = server.sessions.get(id)?.messages || [];
      return Response.json({ messages, has_more: false, oldest_id: messages[0]?.id ?? null });
    }
    if (target.includes('/api/voice/profiles')) return Response.json({ profiles: NEW_PROFILES, active_profile_id: null });
    if (target.includes('/api/voice/switch')) { server.switches.push(body.profile_id); return Response.json({ profile: NEW_PROFILES.find(p => p.id === body.profile_id)?.name }); }
    if (target.includes('/api/providers')) return Response.json({ providers: [], active_provider: null });
    if (target.includes('/api/backgrounds')) return Response.json({ backgrounds: [] });
    return Response.json({});
  };
  globalThis.fetch = (...a) => globalThis.window.fetch(...a);
  return { root, stream, toasts };
}

const running = [];
async function boot(t, storage, server) {
  const env = install(t, storage, server);
  let titleActions = null;
  const app = initApp({ dom: { advRoot: env.root }, renderSessionList() {}, showTitle(actions) { titleActions = actions; } });
  const stop = () => {
    try { app.conversation.stop(); app.adv?.unmount(); } catch {}
    for (const toast of env.toasts.children) clearTimeout(toast._timer);
  };
  running.push(stop);
  await app.ready;
  for (let i = 0; i < 30; i++) await tick();
  return { ...env, app, titleActions: () => titleActions, stop };
}

const cleanup = t => t.after(() => {
  while (running.length) running.pop()();
  for (const k of ['document', 'window', 'localStorage', 'fetch', 'location']) delete globalThis[k];
});
const stored = storage => JSON.parse(storage.get(KEY)).sessions.find(s => s.id === OLD_ID);

for (const [label, serverSessions] of [
  ['empty new data dir', []],
  ['new data dir with one fresh chat', [{ id: 's_new', title: '新对话', voice_profile_id: 1, messages: [{ id: 99, role: 'assistant', content_chinese: '欢迎', created_at: TS }] }]],
]) {
  test(`an old browser chat is not bound to a different new character (${label})`, async (t) => {
    cleanup(t);
    const storage = new Map([[KEY, JSON.stringify(oldBrowserCopy())]]);
    const server = fakeServer({ sessions: serverSessions });
    const app = await boot(t, storage, server);
    const old = state.sessions.find(s => s.id === OLD_ID);
    assert.ok(old, 'old chat kept in the list');
    const listed = app.titleActions()?.listSessions().find(s => s.id === OLD_ID);
    assert.notEqual(listed?.characterName, '茉子', '首页把芳乃的旧对话标成了新导入的「茉子」');
    assert.ok(!server.switches.includes(2), '启动时把旧对话里旧数据库的 id 2 加载成了「茉子」的音色');
    assert.equal(old.settings.voiceProfileId, null);
    assert.equal(old.settings.advOutfit, '', 'the old character\'s outfit is dropped with it');
    assert.equal(server.sessions.get(OLD_ID)?.voice_profile_id ?? null, null, 'the server does not bind it to 茉子');
  });
}

test('continuing an old browser-only chat keeps its history, on the server and after a reload', async (t) => {
  cleanup(t);
  const storage = new Map([[KEY, JSON.stringify(oldBrowserCopy())]]);
  const server = fakeServer();
  const first = await boot(t, storage, server);
  const oldContents = oldBrowserCopy().sessions[0].messages.map(m => m.content);
  assert.deepEqual(server.sessions.get(OLD_ID)?.messages.map(m => m.content_chinese), oldContents,
    'the history only this browser had is put on the new server under the same chat');
  first.app.conversation.send('还记得昨天说的事吗');
  for (let i = 0; i < 10 && !first.stream.requests.length; i++) await tick();
  const req = first.stream.requests[0];
  assert.equal(req.session_id, OLD_ID);
  const userId = server.addMessage(OLD_ID, { role: 'user', content_chinese: '还记得昨天说的事吗' });
  await req.event('turn_started', { session_id: OLD_ID, user_message_id: userId });
  await req.onChunk('嗯？什么事？');
  const lines = [{ index: 0, zh: '嗯？什么事？', ja: 'え？何のこと？' }];
  const replyId = server.addMessage(OLD_ID, { role: 'assistant', content_chinese: '嗯？什么事？', content_japanese: 'え？何のこと？', lines });
  await req.onEnd('嗯？什么事？', { message_id: replyId, lines, reply_format: 'lines' });
  for (let i = 0; i < 20; i++) await tick();
  first.stop();

  const second = await boot(t, storage, server);
  const expected = [...oldContents, '还记得昨天说的事吗', '嗯？什么事？'];
  assert.deepEqual(state.sessions.find(s => s.id === OLD_ID).messages.map(m => m.content), expected);
  assert.deepEqual(stored(storage).messages.map(m => m.content), expected, '重新打开后，旧对话里之前的聊天记录从浏览器里消失了');
  assert.deepEqual(server.sessions.get(OLD_ID).messages.map(m => m.content_chinese), expected, 'the model reads the whole chat');
  const kept = stored(storage).messages;
  assert.deepEqual(kept.slice(0, 4).map(m => [m.id, m.serverMessageId]), [['m_1', 1], ['m_2', 2], ['m_3', 3], ['m_4', 4]],
    'the old messages carry this server\'s ids, not the old database\'s');
  assert.equal(kept[0].voiceKey, 'user_m_3', 'the recording stays on the message it was made for');
  assert.ok(!kept.slice(1).some(m => m.voiceKey), 'no other message takes the recording');
});

test('an old browser chat the server refuses to import stays in the browser, unbound', async (t) => {
  cleanup(t);
  const storage = new Map([[KEY, JSON.stringify(oldBrowserCopy())]]);
  const server = fakeServer({ failImport: true });
  const app = await boot(t, storage, server);
  assert.equal(server.imports.length, 1);
  const old = state.sessions.find(s => s.id === OLD_ID);
  assert.deepEqual(old.messages.map(m => m.id), ['m_3', 'm_4', 'm_5', 'm_6']);
  assert.equal(old.settings.voiceProfileId, null);
  assert.ok(!server.sessions.has(OLD_ID), 'no empty copy is started on the server');
});

test('a live-chatted old session keeps its user messages (which have no serverMessageId) and interrupted replies', async (t) => {
  cleanup(t);
  const ts = Date.now() - 3600_000;
  // Normal live chatting gives user messages local uids without serverMessageId, while
  // assistant replies carry serverMessageId (or only serverUserMessageId if interrupted).
  const liveOld = {
    sessions: [
      {
        id: OLD_ID, title: '和芳乃的约定', createdAt: ts, updatedAt: ts,
        settings: { ...DEFAULT_SESSION_SETTINGS, voiceProfileId: 2, advOutfit: 'yukata' },
        messages: [
          { id: 'm_greet', role: 'assistant', content: GREETING, noVoice: true, ts },
          { id: 'm_live_u1', role: 'user', content: '芳乃，明天一起去神社吧', ts, voiceKey: 'user_m_live_u1' },
          { id: 'm_live_a1', role: 'assistant', content: '好的，我等你。', serverMessageId: 4, serverUserMessageId: 3,
            lines: [{ index: 0, zh: '好的，我等你。', ja: 'はい、待っています。', emotion: 'gentle', act: {}, audio: { status: 'skipped', chunks: [] } }], ts },
          { id: 'm_live_u2', role: 'user', content: '记得穿浴衣哦', ts },
          { id: 'm_live_a2', role: 'assistant', content: '嗯，一定。', serverMessageId: 6, serverUserMessageId: 5,
            lines: [{ index: 0, zh: '嗯，一定。', ja: 'うん、必ず。', emotion: 'gentle', act: {}, audio: { status: 'skipped', chunks: [] } }], ts },
        ],
      },
      {
        id: 's_mx1old_interrupted', title: '中断的对话', createdAt: ts, updatedAt: ts,
        settings: { ...DEFAULT_SESSION_SETTINGS, voiceProfileId: 2, advOutfit: 'uniform' },
        messages: [
          { id: 'm_int_u1', role: 'user', content: '今天天气真好', ts },
          { id: 'm_int_a1', role: 'assistant', content: '是呀，阳光很暖——', serverUserMessageId: 9,
            lines: [{ index: 0, zh: '是呀，阳光很暖——', ja: 'そうだね', emotion: 'gentle', act: {}, audio: { status: 'skipped', chunks: [] } }], ts },
        ],
      },
    ],
    activeId: OLD_ID, global: { ...DEFAULT_GLOBAL },
  };
  const storage = new Map([[KEY, JSON.stringify(liveOld)]]);
  const server = fakeServer();
  const first = await boot(t, storage, server);
  const expectedHistory = ['芳乃，明天一起去神社吧', '好的，我等你。', '记得穿浴衣哦', '嗯，一定。'];
  assert.deepEqual(server.sessions.get(OLD_ID)?.messages.map(m => m.content_chinese), expectedHistory,
    'live-sent user messages must be imported along with assistant replies (excluding starter greeting)');
  assert.deepEqual(server.sessions.get('s_mx1old_interrupted')?.messages.map(m => m.content_chinese),
    ['今天天气真好', '是呀，阳光很暖——'],
    'an old chat whose only reply was interrupted must also be unbound and imported');
  assert.equal(state.sessions.find(s => s.id === 's_mx1old_interrupted')?.settings.voiceProfileId, null);
  first.stop();

  // Force a history reload on the next boot by adding a turn on the server (e.g. from another device).
  server.addMessage(OLD_ID, { role: 'user', content_chinese: '到神社了吗' });
  const second = await boot(t, storage, server);
  const kept = state.sessions.find(s => s.id === OLD_ID).messages;
  assert.deepEqual(kept.map(m => m.content), [...expectedHistory, '到神社了吗'],
    'reloading history after migration must keep every earlier user message');
  assert.equal(kept[0].voiceKey, 'user_m_live_u1', 'recording stays on the migrated live-sent user message');
  second.stop();
});

test('startup does not load the wrong character voice when /api/voice/profiles resolves before /api/chat/sessions', async (t) => {
  cleanup(t);
  const storage = new Map([[KEY, JSON.stringify(oldBrowserCopy())]]);
  const server = fakeServer({ delaySessions: true });
  const app = await boot(t, storage, server);
  assert.ok(!server.switches.includes(2), '启动时 /api/chat/sessions 稍慢也不应先切换到新库 id 2（茉子）');
  const old = state.sessions.find(s => s.id === OLD_ID);
  assert.equal(old.settings.voiceProfileId, null);
  app.stop();
});
