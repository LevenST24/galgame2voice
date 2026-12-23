// Boots the real app on a fake page; an in-memory server answers every request it makes.
import assert from 'node:assert/strict';
import { initApp } from '../../frontend/src/main.js';
import { showTitle } from '../../frontend/src/adv/title_hook.js';
import { closeAllModals } from '../../frontend/src/settings_ui.js';
import { forgetDeletedSessions } from '../../frontend/src/session_api.js';
import { state, DEFAULT_GLOBAL, DEFAULT_SESSION_SETTINGS } from '../../frontend/src/store.js';
import { Element, fakeDocument } from './adv_dom.mjs';
import { fakeChatStream, tick } from './chat_stream.mjs';

export const KEY = 'gal2voice.chat.v1';
export const T0 = 1_700_000_000_000;
export const MODEL = { id: 'deepseek', name: 'DeepSeek', chat_model: 'deepseek-chat', api_key: '**', is_active: true };
export const json = (body, status = 200) => Response.json(body, { status });
export const settle = async (n = 10) => { for (let i = 0; i < n; i++) await tick(); };
export const texts = messages => messages.map(m => m.content);
export const textOf = node => node.textContent + node.children.map(textOf).join('');
// Printing two fake DOM nodes side by side takes minutes, so nodes are only compared here.
export const hasFocus = (node, message = 'focus') =>
  assert.ok(node.ownerDocument.activeElement === node, `${message}: not on ${node.className || node.tagName}`);
export function gate() {
  let open;
  const promise = new Promise(resolve => { open = resolve; });
  return { promise, open };
}

// Messages: the player's have odd server ids, the character's even ones.
const roleOf = id => (id % 2 ? 'user' : 'assistant');
/** A message only this browser has, without a server id. */
export const local = (id, role, content, extra) => ({ id, role, content, ts: T0 + 900_000, ...extra });
/** A message this browser holds and the server saved. */
export const saved = (id, content, extra) =>
  ({ id: `m_${id}`, serverMessageId: id, role: roleOf(id), content, ts: T0 + id * 1000, ...extra });
export const row = (id, text, extra) =>
  ({ id, role: roleOf(id), content_chinese: text, content_japanese: '', created_at: '2023-11-14 22:14:00', ...extra });
export const chat = (id, messages = [], { settings, ...extra } = {}) => ({ id, title: `对话${id}`, createdAt: T0,
  updatedAt: T0, messages, ...extra, settings: { ...DEFAULT_SESSION_SETTINGS, ...settings } });
/** The server's copy of a chat; `history` is a list of rows or of texts numbered from 1. */
export const onServer = (id, history = [], extra) => ({ id, title: `对话${id}`, voice_profile_id: null, settings: {},
  created_at: '2023-11-14 22:13:20', updated_at: '2023-11-14 22:15:00',
  history: history.map((item, i) => (typeof item === 'string' ? row(i + 1, item) : item)), ...extra });

export function fakeServer(options = {}) {
  const server = {
    sessions: [], deleted: [], profiles: [], activeProfile: null, providers: [MODEL], backgrounds: [],
    engine: { state: 'ready', base_url: 'http://127.0.0.1:9880' }, stream: fakeChatStream(),
    calls: [], posts: [], switches: [], route: () => undefined, ...options,
    find: id => server.sessions.find(s => s.id === id),
    count: call => server.calls.filter(made => made === call).length,
  };
  server.answer = async (url, init = {}) => {
    const target = new URL(url, 'http://server'), path = target.pathname, method = init.method || 'GET';
    const body = typeof init.body === 'string' ? JSON.parse(init.body) : null;
    server.calls.push(`${method} ${path}`);
    const special = await server.route(path, { method, body, init });
    if (special !== undefined) return special;
    const id = decodeURIComponent(path.split('/')[4] || '');
    switch (path.replace(/(\/api\/chat\/sessions)\/.*/, '$1/id')) {
      case '/api/chat/stream': return server.stream.fetch(url, init);
      case '/api/chat/history': {
        const before = Number(target.searchParams.get('before_id')) || Infinity;
        const rows = (server.find(target.searchParams.get('session_id'))?.history || []).filter(r => r.id < before);
        const page = rows.slice(-Number(target.searchParams.get('limit')));
        return json({ messages: page, has_more: rows.length > page.length, oldest_id: page[0]?.id ?? null });
      }
      case '/api/chat/sessions':
        if (method === 'POST') {
          server.posts.push(body);
          if (!server.find(body.id)) server.sessions.push(onServer(body.id));
          Object.assign(server.find(body.id), body);
          return json({ status: 'ok' });
        }
        return json({ has_more: false, deleted_session_ids: server.deleted, sessions: server.sessions.map(
          ({ history, ...rest }) => ({ message_count: history.length,
            last_message: history.at(-1)?.content_chinese || '', ...structuredClone(rest) })) });
      case '/api/chat/sessions/id':
        if (method === 'DELETE') server.sessions = server.sessions.filter(s => s.id !== id);
        return json({ status: 'ok', id, ...body });
      case '/api/voice/profiles': return json({ profiles: server.profiles, active_profile_id: server.activeProfile });
      case '/api/voice/switch':
        server.switches.push(body.profile_id);
        server.activeProfile = body.profile_id;
        return json({ profile_id: body.profile_id });
      case '/api/providers': return json({ providers: server.providers, presets: [] });
      case '/api/backgrounds': return json({ backgrounds: server.backgrounds });
      case '/api/system/engine-status': return json(server.engine);
      default: return json({});
    }
  };
  return server;
}

// The fake DOM keeps innerHTML as text. The chat drawer needs the tagged elements in it, in a flat list.
function parseMarkup(doc) {
  const create = doc.createElement;
  const html = Object.getOwnPropertyDescriptor(Element.prototype, 'innerHTML');
  const text = Object.getOwnPropertyDescriptor(Element.prototype, 'textContent');
  doc.createDocumentFragment = () => Object.assign(create('fragment'), { nodeType: 11 });
  doc.createElement = tag => {
    const el = create(tag);
    el.appendChild = child => (child.nodeType === 11 ? (el.append(...child.children.slice()), child)
      : Element.prototype.appendChild.call(el, child));
    el.before = node => el.parentNode.insertBefore(node, el);
    Object.defineProperty(el, 'textContent', { get: text.get, set(value) {
      html.set.call(el, '');
      text.set.call(el, value);
    } });
    Object.defineProperty(el, 'innerHTML', { get: html.get, set(markup) {
      el.textContent = '';
      html.set.call(el, markup);
      for (const [, name, attributes] of markup.matchAll(/<(div|span|button)([^>]*)>/g)) {
        const node = el.appendChild(doc.createElement(name));
        for (const [, key, value] of attributes.matchAll(/([\w-]+)="([^"]*)"/g)) {
          if (key === 'class') node.className = value; else node.setAttribute(key, value);
        }
      }
    } });
    return el;
  };
}

const SESSION_FIELDS = { sTitle: 'input', sSystem: 'textarea', sVoice: 'select', sTemp: 'input', sTopP: 'input',
  sFreq: 'input', sPres: 'input', sMaxTokens: 'input', sCtx: 'input', sAiAdaptiveVoice: 'select', sTtsSpeed: 'input',
  sTtsTopK: 'input', sTtsTopP: 'input', sTtsTemp: 'input', sSave: 'button', sVoiceRescan: 'button' };

/**
 * Opens the page and waits for its startup sync (unless `wait` is false).
 * `chats` is what this browser stored earlier; pass `storage` of a closed page to reload it.
 */
export async function openPage(t, { sessions = [], server = fakeServer({ sessions }), chats,
  activeId = chats?.[0]?.id, storage = new Map(),
  origin = 'http://127.0.0.1:8000', hidden = false, home = true, wait = true, ...options } = {}) {
  const doc = fakeDocument();
  doc.querySelectorAll = selector => doc.body.querySelectorAll(selector);
  doc.visibilityState = hidden ? 'hidden' : 'visible';
  doc.hidden = hidden;
  parseMarkup(doc);
  const place = (id, tag = 'div') => doc.body.appendChild(Object.assign(doc.createElement(tag), { id }));
  const dom = { advRoot: place('advRoot'), sessionList: place('sessionList'), sessionCount: place('sessionCount'),
    newChatBtn: place('newChatBtn', 'button'), sessionModal: place('sessionModal') };
  dom.sessionModal.appendChild(doc.createElement('div')).className = 'modal';
  for (const [id, tag] of Object.entries(SESSION_FIELDS)) dom[id] = place(id, tag);
  const toasts = place('toastRoot');
  forgetDeletedSessions(['a', 'b', 'c']);
  if (chats) storage.set(KEY, JSON.stringify({ sessions: chats, activeId, global: { ...DEFAULT_GLOBAL } }));
  const mapStorage = map => ({ getItem: key => map.get(key) ?? null, removeItem: key => map.delete(key),
    setItem: (key, value) => map.set(key, String(value)) });
  const location = { search: '', hash: '', origin, hostname: new URL(origin).hostname };
  const listeners = [];
  const globals = { document: doc, location, localStorage: mapStorage(storage),
    fetch: (...args) => globalThis.window.fetch(...args),
    window: { innerWidth: 1280, location, sessionStorage: mapStorage(new Map()), prompt: () => null,
      addEventListener: (type, fn) => listeners.push([type, fn]), removeEventListener() {},
      fetch: (...args) => server.answer(...args) } };
  Object.assign(globalThis, globals);
  const realNow = Date.now;
  let skew = 0, title = null, closed = false;
  Date.now = () => realNow() + skew;
  t.mock.method(console, 'debug', () => {});
  const app = initApp({ dom, showTitle: actions => (home ? title = showTitle(actions) : null), ...options });
  const page = { app, doc, dom, toasts, storage, server, state,
    get home() { return title; },
    q: selector => title.element.querySelector(selector),
    live: (id = state.activeId) => state.sessions.find(s => s.id === id),
    stored: (id = state.activeId) => JSON.parse(storage.get(KEY)).sessions.find(s => s.id === id),
    notices: () => toasts.children.map(toast => toast.dataset.msg),
    stageButtons: () => app.adv.stage.stage.querySelectorAll('.adv-error-btn').map(b => b.textContent),
    type(text, event = { type: 'input' }) {
      const input = app.adv.textbox.inputElement;
      input.value = text;
      input.dispatchEvent(event);
    },
    fire: type => listeners.forEach(([name, fn]) => name === type && fn({ type })),
    /** The player leaves the page for a while and comes back. */
    async away(ms = 60_000) {
      for (const visibility of ['hidden', 'visible']) {
        doc.visibilityState = visibility;
        doc.hidden = visibility === 'hidden';
        doc.dispatchEvent({ type: 'visibilitychange' });
        if (doc.hidden) skew += ms;
      }
      await settle();
    },
    async close() {
      if (closed) return;
      closed = true;
      t.mock.timers.reset();
      Date.now = realNow;
      closeAllModals();
      app.conversation.stop(); await settle();
      title?.destroy();
      app.adv?.unmount();
      for (const toast of toasts.children) clearTimeout(toast._timer);
      for (const key of Object.keys(globals)) delete globalThis[key];
    } };
  t.after(() => page.close());
  if (wait) { await app.ready; await settle(20); }
  return page;
}
