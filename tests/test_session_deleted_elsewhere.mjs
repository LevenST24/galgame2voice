// A chat deleted on another device or in another tab must not come back on this page,
// and sending into this page's stale copy must not leave a question that can never be answered.
import assert from 'node:assert/strict';
import test from 'node:test';
import { initApp } from '../frontend/src/main.js';
import { state, DEFAULT_SESSION_SETTINGS, DEFAULT_GLOBAL } from '../frontend/src/store.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

const KEY = 'gal2voice.chat.v1';
const T = 1_764_000_000_000;
const DELETED_MESSAGE = '这个对话已经删除了，请刷新页面后新建对话。';

function localSession(id, title, first) {
  return {
    id, title, createdAt: T, updatedAt: T + first + 10,
    settings: { ...DEFAULT_SESSION_SETTINGS },
    messages: [
      { id: `m_${first}`, serverMessageId: first, role: 'user', content: '你好', ts: T + first },
      { id: `m_${first + 1}`, serverMessageId: first + 1, role: 'assistant', content: '你好呀', ts: T + first + 1 },
    ],
  };
}

const serverRow = (session) => ({
  id: session.id, title: session.title, voice_profile_id: null,
  created_at: '2025-11-24 00:00:00', updated_at: '2025-11-24 00:00:30',
  message_count: 2, last_message: '你好呀', settings: { ...DEFAULT_SESSION_SETTINGS },
});

async function boot(t, { sessions, activeId, server }) {
  const doc = fakeDocument();
  doc.querySelectorAll = selector => doc.body.querySelectorAll(selector);
  const root = doc.createElement('div');
  root.id = 'advRoot';
  doc.body.appendChild(root);
  const toasts = doc.createElement('div');
  toasts.id = 'toastRoot';
  doc.body.appendChild(toasts);
  const storage = new Map([[KEY, JSON.stringify({ sessions, activeId, global: { ...DEFAULT_GLOBAL } })]]);
  globalThis.document = doc;
  globalThis.localStorage = {
    getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: key => storage.delete(key),
  };
  globalThis.location = { origin: 'http://127.0.0.1:8000' };
  globalThis.window = {
    innerWidth: 1280,
    location: { search: '', hash: '', origin: 'http://127.0.0.1:8000' },
    sessionStorage: { getItem: () => '', setItem() {}, removeItem() {} },
    prompt: () => null,
  };
  const streams = [];
  globalThis.window.fetch = async (url, options = {}) => {
    const target = String(url);
    if (target.includes('/api/chat/stream')) {
      streams.push(JSON.parse(options.body));
      const payload = { error: DELETED_MESSAGE, error_code: 'session_deleted' };
      return new Response(`event: error\ndata: ${JSON.stringify(payload)}\n\n`, {
        headers: { 'Content-Type': 'text/event-stream' },
      });
    }
    if (target.includes('/api/chat/sessions')) {
      return Response.json({ sessions: server.sessions, has_more: false, count: server.sessions.length,
        deleted_session_ids: server.deleted });
    }
    if (target.includes('/api/chat/history')) return Response.json({ messages: [], has_more: false });
    if (target.includes('/api/voice/profiles')) return Response.json({ profiles: [], active_profile_id: null });
    if (target.includes('/api/providers')) return Response.json({ providers: [], active_provider: null });
    if (target.includes('/api/backgrounds')) return Response.json({ backgrounds: [] });
    return Response.json({});
  };
  globalThis.fetch = (...args) => globalThis.window.fetch(...args);
  const app = initApp({ dom: { advRoot: root }, renderSessionList() {}, showTitle() {} });
  t.after(() => {
    try { app.conversation.stop(); app.adv?.unmount(); } catch { /* already gone */ }
    for (const toast of toasts.children) clearTimeout(toast._timer);
    for (const name of ['document', 'window', 'localStorage', 'fetch', 'location']) delete globalThis[name];
  });
  await app.ready;
  const toastText = () => toasts.querySelectorAll('.toast').map(toast => toast.dataset.msg);
  return { app, storage, streams, toastText };
}

test('a chat deleted on another device is dropped, a chat only this browser has is kept', async (t) => {
  const deleted = localSession('s_deleted', '在手机上删掉的对话', 1);
  const kept = localSession('s_kept', '另一段对话', 3);
  // Not on the server and never deleted there, e.g. after restoring an older database copy.
  const onlyHere = localSession('s_only_here', '只在这台电脑上的对话', 5);
  const { storage } = await boot(t, {
    sessions: [deleted, kept, onlyHere], activeId: 's_deleted',
    server: { sessions: [serverRow(kept)], deleted: ['s_deleted'] },
  });

  assert.deepEqual(state.sessions.map(s => s.id).sort(), ['s_kept', 's_only_here']);
  assert.notEqual(state.activeId, 's_deleted');
  assert.deepEqual(JSON.parse(storage.get(KEY)).sessions.map(s => s.id).sort(), ['s_kept', 's_only_here']);
});

test('when the open chat was deleted on another device, the chat used most recently opens next', async (t) => {
  // Stored in the order of the last sync; since then the player chatted in s_recent, then in s_deleted.
  const older = localSession('s_older', '昨天的对话', 1);
  const deleted = localSession('s_deleted', '在手机上删掉的对话', 3);
  const recent = { ...localSession('s_recent', '刚才聊过的对话', 5), updatedAt: T + 500_000 };
  await boot(t, {
    sessions: [older, deleted, recent], activeId: 's_deleted',
    server: {
      sessions: [{ ...serverRow(recent), updated_at: '2025-11-24 00:08:20' }, serverRow(older)],
      deleted: ['s_deleted'],
    },
  });

  assert.equal(state.activeId, 's_recent');
});

test('the chat to open next is picked from the server\'s times, not this page\'s older ones', async (t) => {
  // On the other device the player deleted s_deleted and went on chatting in s_a.
  const a = { ...localSession('s_a', '在手机上接着聊的对话', 1), updatedAt: T + 100 };
  const b = { ...localSession('s_b', '另一段对话', 3), updatedAt: T + 200 };
  const deleted = localSession('s_deleted', '在手机上删掉的对话', 5);
  await boot(t, {
    sessions: [a, b, deleted], activeId: 's_deleted',
    server: {
      sessions: [serverRow(b), { ...serverRow(a), updated_at: '2025-11-24 00:10:00' }],
      deleted: ['s_deleted'],
    },
  });

  assert.equal(state.activeId, 's_a');
});

test('a chat started on the other device after the delete opens next when it is the newest', async (t) => {
  const a = { ...localSession('s_a', '在手机上接着聊的对话', 1), updatedAt: T + 100 };
  const b = { ...localSession('s_b', '另一段对话', 3), updatedAt: T + 200 };
  const deleted = localSession('s_deleted', '在手机上删掉的对话', 5);
  const fresh = { ...serverRow({ id: 's_new', title: '在手机上新建的对话' }), updated_at: '2025-11-24 00:20:00' };
  await boot(t, {
    sessions: [a, b, deleted], activeId: 's_deleted',
    server: {
      sessions: [serverRow(b), { ...serverRow(a), updated_at: '2025-11-24 00:10:00' }, fresh],
      deleted: ['s_deleted'],
    },
  });

  assert.equal(state.activeId, 's_new');
});

test('sending into a chat another tab deleted says so, leaves no unanswered question and keeps the typed text', async (t) => {
  const chat = localSession('s_x', '和芳乃的旧对话', 1);
  const other = localSession('s_y', '另一段对话', 3);
  const { app, streams, toastText } = await boot(t, {
    sessions: [chat, other], activeId: 's_x',
    server: { sessions: [serverRow(chat), serverRow(other)], deleted: [] },
  });
  assert.equal(state.activeId, 's_x');
  const before = state.sessions.find(s => s.id === 's_x').messages.map(m => m.content);

  // Another tab deleted s_x meanwhile; the server refuses the turn instead of restarting the chat.
  assert.equal(app.conversation.send('我叫什么？'), true);
  for (let i = 0; i < 50 && app.conversation.busy; i++) await new Promise(resolve => setTimeout(resolve, 5));

  assert.equal(streams.length, 1);
  assert.equal(app.conversation.busy, false);
  assert.deepEqual(toastText(), [DELETED_MESSAGE]);
  const session = state.sessions.find(s => s.id === 's_x');
  assert.deepEqual(session.messages.map(m => m.content), before, 'the refused question stayed as a failed message to resend');
  assert.equal(app.adv.textbox.draft, '我叫什么？', 'what the player typed was lost');
});
