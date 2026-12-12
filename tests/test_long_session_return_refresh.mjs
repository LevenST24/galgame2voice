// A 250-line chat: the player scrolls the backlog back one page (200 lines on screen),
// switches to another window for a minute and comes back. The return refresh must not
// throw the page they loaded away.
import assert from 'node:assert/strict';
import test from 'node:test';
import { initApp } from '../frontend/src/main.js';
import { state, DEFAULT_SESSION_SETTINGS, DEFAULT_GLOBAL } from '../frontend/src/store.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

const KEY = 'gal2voice.chat.v1';
const flush = () => new Promise(resolve => setTimeout(resolve, 30));
const TOTAL = 250;
const serverMsgs = Array.from({ length: TOTAL }, (_, i) => ({
  id: i + 1, session_id: 's1', role: i % 2 ? 'assistant' : 'user',
  content_chinese: `第${i + 1}句`, content_japanese: '', audio_url: '', created_at: '2026-12-01 10:00:00',
}));

test('return refresh keeps older history the player already loaded', async (t) => {
  const settings = { ...DEFAULT_SESSION_SETTINGS, voiceProfileId: 7 };
  const row = { id: 's1', title: '长对话', voice_profile_id: 7, created_at: '2026-12-01 10:00:00',
    updated_at: '2026-12-01 10:00:00', message_count: TOTAL, last_message: `第${TOTAL}句`, settings };
  const doc = fakeDocument();
  doc.querySelectorAll = s => doc.body.querySelectorAll(s);
  doc.visibilityState = 'visible'; doc.hidden = false;
  const root = doc.createElement('div'); root.id = 'advRoot'; doc.body.appendChild(root);
  const toasts = doc.createElement('div'); toasts.id = 'toastRoot'; doc.body.appendChild(toasts);
  const storage = new Map([[KEY, JSON.stringify({ sessions: [{ id: 's1', title: '长对话', createdAt: 1, updatedAt: 1, settings, messages: [] }], activeId: 's1', global: { ...DEFAULT_GLOBAL } })]]);
  globalThis.document = doc;
  globalThis.localStorage = { getItem: k => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, v), removeItem: k => storage.delete(k) };
  globalThis.location = { origin: 'http://127.0.0.1:8000' };
  globalThis.window = { innerWidth: 1280, location: { search: '', hash: '', origin: 'http://127.0.0.1:8000' },
    sessionStorage: { getItem: () => '', setItem() {}, removeItem() {} }, prompt: () => null };
  const historyReads = [];
  globalThis.window.fetch = async (url, options = {}) => {
    const target = String(url);
    if (target.includes('/api/chat/sessions') && (options.method || 'GET') === 'POST') return Response.json({ status: 'ok', session: {} });
    if (target.includes('/api/chat/sessions')) return Response.json({ sessions: [structuredClone(row)], has_more: false, count: 1 });
    if (target.includes('/api/chat/history')) {
      const u = new URL(target, 'http://x');
      const limit = Number(u.searchParams.get('limit') || 100);
      const before = Number(u.searchParams.get('before_id') || Infinity);
      historyReads.push(target);
      const older = serverMsgs.filter(m => m.id < before);
      const page = older.slice(-limit);
      return Response.json({ messages: page, has_more: older.length > limit, count: page.length, oldest_id: page[0]?.id ?? null });
    }
    if (target.includes('/api/voice/profiles')) return Response.json({ profiles: [{ id: 7, name: '芳乃', system_prompt: '' }], active_profile_id: 7 });
    if (target.includes('/api/providers')) return Response.json({ providers: [], active_provider: null });
    if (target.includes('/api/backgrounds')) return Response.json({ backgrounds: [] });
    return Response.json({});
  };
  globalThis.fetch = (...a) => globalThis.window.fetch(...a);
  const realNow = Date.now; let skew = 0; Date.now = () => realNow() + skew;
  const app = initApp({ dom: { advRoot: root }, renderSessionList() {}, showTitle() {} });
  t.after(() => {
    Date.now = realNow;
    try { app.conversation.stop(); app.adv?.unmount(); } catch {}
    for (const toast of toasts.children) clearTimeout(toast._timer);
    for (const k of ['document', 'window', 'localStorage', 'fetch', 'location']) delete globalThis[k];
  });
  await app.ready; await flush();
  const s = state.sessions.find(x => x.id === 's1');
  assert.equal(s.messages.length, 100, 'opens on the newest page');
  await app.loadOlderSessionHistory(s);
  assert.equal(s.messages.length, 200, 'backlog now shows two pages');
  assert.equal(s.messages[0].content, '第51句');

  // Player alt-tabs away for a minute and comes back. Nothing changed on the server.
  doc.visibilityState = 'hidden'; doc.hidden = true; doc.dispatchEvent({ type: 'visibilitychange' });
  skew += 60_000;
  doc.visibilityState = 'visible'; doc.hidden = false; doc.dispatchEvent({ type: 'visibilitychange' });
  await flush(); await flush();
  const after = state.sessions.find(x => x.id === 's1');
  assert.equal(after.messages.length, 200, `older page was dropped on return (history reads: ${historyReads.length})`);
  assert.equal(after.messages[0].content, '第51句');
});
