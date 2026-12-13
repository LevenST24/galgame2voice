// Deleting the only chat leaves a fresh starter chat. Like 新对话, it keeps the
// player's 聊天体验 choices (languages, name, text speed...) instead of resetting them.
import assert from 'node:assert/strict';
import test from 'node:test';
import { initApp } from '../frontend/src/main.js';
import { state, DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { fakeDocument, Element } from './helpers/adv_dom.mjs';

const EXPERIENCE = {
  advPlayerName: '阿树', advPrimaryLanguage: 'ja', advSubtitleLanguage: 'zh',
  advTextIntervalMs: 60, advWindowOpacity: 40, advAutoMode: 'normal',
};

let sessionMarkupInstalled = false;

function installSessionMarkup() {
  if (sessionMarkupInstalled) return;
  sessionMarkupInstalled = true;
  const originalAppend = Element.prototype.appendChild;
  Element.prototype.appendChild = function appendChild(child) {
    if (child?.nodeType === 11) {
      for (const nested of [...child.children]) this.appendChild(nested);
      return child;
    }
    return originalAppend.call(this, child);
  };
  Object.defineProperty(Element.prototype, 'innerHTML', {
    configurable: true,
    get() { return this.html || ''; },
    set(html) {
      const text = String(html ?? '');
      for (const child of [...this.children]) child.remove();
      this.text = '';
      this.html = text;
      if (!text.includes('si-main')) return;
      const doc = this.ownerDocument;
      const title = doc.createElement('div');
      title.className = 'si-title';
      const preview = doc.createElement('span');
      preview.className = 'si-preview';
      const del = doc.createElement('button');
      del.className = 'si-del';
      const label = text.match(/aria-label="([^"]*)"/)?.[1] || '';
      const tip = text.match(/title="([^"]*)"/)?.[1] || '';
      del.setAttribute('aria-label', label);
      del.setAttribute('title', tip);
      this.append(title, preview, del);
    },
  });
}

function memoryStorage() {
  const values = new Map();
  return {
    getItem: (key) => (values.has(key) ? values.get(key) : null),
    setItem: (key, value) => { values.set(key, String(value)); },
    removeItem: (key) => { values.delete(key); },
  };
}

function session(id, title) {
  return {
    id,
    title,
    createdAt: 1,
    updatedAt: 1_700_000_000_000,
    messages: [{ id: `m_${id}`, role: 'user', content: title, ts: 1 }],
    settings: { ...DEFAULT_SESSION_SETTINGS },
  };
}

function installApp({ failDelete = false } = {}) {
  installSessionMarkup();
  const doc = fakeDocument();
  doc.createDocumentFragment = () => {
    const frag = doc.createElement('fragment');
    frag.nodeType = 11;
    return frag;
  };
  const sessionList = doc.createElement('nav');
  const sessionCount = doc.createElement('span');
  const toastRoot = doc.createElement('div');
  toastRoot.id = 'toastRoot';
  doc.body.append(sessionList, sessionCount, toastRoot);
  globalThis.document = doc;
  globalThis.window = {
    innerWidth: 1280,
    location: { search: '', hash: '' },
    confirm: () => { throw new Error('删除不该弹出系统确认框'); },
  };
  globalThis.confirm = globalThis.window.confirm;
  globalThis.localStorage = memoryStorage();
  const calls = [];
  globalThis.fetch = async (url, options = {}) => {
    const method = options.method || 'GET';
    const path = String(url);
    calls.push({ url: path, method });
    if (method === 'DELETE') {
      if (failDelete) {
        return new Response(JSON.stringify({ detail: '数据库忙' }), {
          status: 500,
          headers: { 'content-type': 'application/json' },
        });
      }
      return Response.json({ status: 'deleted', session_id: decodeURIComponent(path.split('/').pop()), success: true });
    }
    return Response.json({ profiles: [], sessions: [], has_more: false, backgrounds: [] });
  };
  const scheduled = [];
  const origSetTimeout = globalThis.setTimeout;
  const origClearTimeout = globalThis.clearTimeout;
  globalThis.setTimeout = (fn, ms, ...args) => {
    const id = origSetTimeout(fn, ms, ...args);
    scheduled.push({ id, fn, ms });
    return id;
  };
  globalThis.clearTimeout = (id) => {
    const index = scheduled.findIndex((item) => item.id === id);
    if (index >= 0) scheduled.splice(index, 1);
    return origClearTimeout(id);
  };
  state.sessions = [{ ...session('s_only', '唯一的对话'), settings: { ...DEFAULT_SESSION_SETTINGS, ...EXPERIENCE } }];
  state.activeId = 's_only';
  state.global = { voiceMode: true };
  const app = initApp({ initialize: false, dom: { sessionList, sessionCount } });
  app.fullRender();
  return {
    app, doc, sessionList, toastRoot, calls, scheduled, origSetTimeout, origClearTimeout,
    cleanup() {
      for (const item of scheduled) origClearTimeout(item.id);
      scheduled.length = 0;
      for (const toast of [...toastRoot.children]) origClearTimeout(toast._timer);
      globalThis.setTimeout = origSetTimeout;
      globalThis.clearTimeout = origClearTimeout;
      delete globalThis.document;
      delete globalThis.window;
      delete globalThis.confirm;
    },
  };
}

const row = (list, id) => [...list.querySelectorAll('.session-item')].find((item) => item.dataset.id === id);
const trash = (list, id) => row(list, id).querySelector('.si-del');

async function flush() {
  for (let i = 0; i < 20; i += 1) await new Promise((resolve) => setTimeout(resolve, 0));
}

test('deleting the only chat keeps the 聊天体验 settings on the starter chat that replaces it', async (t) => {
  const h = installApp();
  t.after(() => h.cleanup());
  trash(h.sessionList, 's_only').click();
  await flush();
  trash(h.sessionList, 's_only').click();
  await flush();
  assert.deepEqual(h.calls.filter((call) => call.method === 'DELETE').map((call) => call.url), ['/api/chat/sessions/s_only']);
  assert.equal(state.sessions.length, 1);
  const starter = state.sessions[0];
  assert.notEqual(starter.id, 's_only');
  assert.equal(state.activeId, starter.id);
  const kept = Object.fromEntries(Object.keys(EXPERIENCE).map((key) => [key, starter.settings[key]]));
  assert.deepEqual(kept, EXPERIENCE, 'the new chat dropped the player\'s 聊天体验 settings');
});
