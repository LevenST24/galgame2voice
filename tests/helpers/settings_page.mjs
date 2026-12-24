// The real settings page (frontend/index.html) on the small fake DOM, with a fake backend that keeps what is saved.
import fs from 'node:fs';
import { Element, fakeDocument } from './adv_dom.mjs';
import { BUILTIN_PRESETS } from '../../frontend/src/settings.js';
import * as settings from '../../frontend/src/controllers/global_settings.js';
import { closeAllModals, closeModal, openModal } from '../../frontend/src/settings_ui.js';

export const reply = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
export const refuse = (detail, status = 400) => reply({ detail }, status);
export const offline = () => new TypeError('Failed to fetch');
export const flush = async (rounds = 12) => {
  for (let i = 0; i < rounds; i += 1) await new Promise(resolve => setImmediate(resolve));
};

const html = fs.readFileSync(new URL('../../frontend/index.html', import.meta.url), 'utf8')
  .replace(/^[\s\S]*?<body[^>]*>|<\/body>[\s\S]*$/g, '')
  .replace(/<!--[\s\S]*?-->|<script[\s\S]*?<\/script>/g, '');
const VOID_TAGS = new Set(['br', 'hr', 'img', 'input']);

function bindSelect(el) {
  Object.defineProperty(el, 'options', { get: () => el.children });
  Object.defineProperty(el, 'value', {
    get: () => String((el.children.find(option => option.selected) || el.children[0])?.value ?? ''),
    set: value => { for (const option of el.children) option.selected = String(option.value) === String(value); },
  });
}

/** Builds the page body and returns every element by its id. */
export function mountIndex(doc) {
  const byId = {};
  const stack = [doc.body];
  for (const [, closing, tag, attrs, text] of html.matchAll(/<(\/?)([a-z][\w-]*)((?:"[^"]*"|[^>"])*)>([^<]*)/g)) {
    if (closing) { stack.pop(); continue; }
    const el = doc.createElement(tag);
    if (text.trim()) el.textContent = text.trim();
    Object.assign(el, { scrollIntoView() {}, select() {}, getClientRects: () => [{}] });
    if (tag === 'select') bindSelect(el);
    for (const [, name, value = ''] of attrs.matchAll(/([\w-]+)(?:="([^"]*)")?/g)) {
      el.setAttribute(name, value);
      if (name === 'class') el.className = value;
      else if (['id', 'value', 'type'].includes(name)) el[name] = value;
      else if (['hidden', 'disabled', 'checked', 'selected'].includes(name)) el[name] = true;
      else if (name.startsWith('data-')) el.dataset[name.slice(5).replace(/-(.)/g, (_, c) => c.toUpperCase())] = value;
    }
    if (el.id) byId[el.id] = el;
    stack.at(-1).appendChild(el);
    if (!VOID_TAGS.has(tag) && !attrs.endsWith('/')) stack.push(el);
  }
  return byId;
}

export const OPENAI = { id: 'openai', name: 'OpenAI', api_key: 'sk-****1234', is_active: true,
  api_base_url: 'https://api.openai.com/v1', chat_model: 'gpt-test', reasoning_effort: null };
export const READY = { state: 'ready', ready: true, message: '引擎已就绪' };

function defaultRoutes(server) {
  const active = () => server.providers.find(p => p.is_active) || null;
  const config = () => ({ status: 'ok', settings: { ...server.config }, active_provider: active() });
  const directory = () => ({ directory: server.directory, valid: Boolean(server.directory), message: '引擎目录有效' });
  return {
    'GET /api/config': config,
    'POST /api/config': body => { Object.assign(server.config, body); return config(); },
    'GET /api/providers': () => ({ providers: server.providers.map(p => ({ ...p })), presets: BUILTIN_PRESETS,
      builtin_presets: BUILTIN_PRESETS }),
    'POST /api/providers': ({ api_key: key, ...row }) => {
      const old = server.providers.find(p => p.id === row.id);
      const saved = { ...old, ...row, api_key: key ? 'sk-****new' : old?.api_key || '' };
      server.providers = [...server.providers.filter(p => p !== old).map(p => ({ ...p, is_active: false })), saved];
      return { provider: { ...saved } };
    },
    'POST /api/providers/test': () => server.test,
    'GET /api/system/sovits-directory': directory,
    'PUT /api/system/sovits-directory': body => { server.directory = body.directory; return directory(); },
    'GET /api/system/engine-status': () => server.engine,
    'GET /api/system/status': () => server.status,
    'GET /api/cache/stats': () => server.cache,
    'GET /api/metrics/chat': () => server.chats || { replies_30_days: 0 },
    'POST /api/system/restart_sovits': body => {
      if (body.precision) server.config.inference_precision = body.precision;
      server.engine = READY;
      return { status: 'starting', message: '引擎开始加载，请稍候。' };
    },
  };
}

/** A fake server: `on['POST /url'] = (body, next) => ...` replaces a route, `hold` keeps one answer back. */
export function fakeServer(state = {}) {
  const server = {
    config: { gpt_sovits_url: 'http://127.0.0.1:9880', inference_precision: 'auto', audio_retention_minutes: 30,
      voice_keep_days: 7, allow_private_llm_endpoints: false },
    providers: [{ ...OPENAI }], directory: '', status: {}, cache: {},
    engine: { state: 'unavailable', ready: false, message: '语音引擎尚未就绪。' },
    test: { success: true, latency_ms: 45, models: ['gpt-test'] },
    ...state, on: {}, calls: [],
  };
  const routes = defaultRoutes(server);
  server.fetch = async (url, options = {}) => {
    const key = `${options.method || 'GET'} ${String(url).split('?')[0]}`;
    const body = options.body && JSON.parse(options.body);
    server.calls.push({ key, url, body, signal: options.signal });
    const next = () => routes[key]?.(body);
    const answer = server.on[key] ? await server.on[key](body, next, url) : next();
    if (answer instanceof Error) throw answer;
    return answer?.json ? answer : reply(answer ?? {});
  };
  server.sent = key => server.calls.filter(call => call.key === key).map(call => call.body);
  // Holds the next request to `key`; the returned function lets it go, with another answer if one is given.
  server.hold = (key, { stale = false } = {}) => {
    const before = server.on[key];
    let release;
    const gate = new Promise(resolve => { release = resolve; });
    server.on[key] = async (body, next, url) => {
      if (before) server.on[key] = before; else delete server.on[key];
      const answer = () => (before ? before(body, next, url) : next());
      const old = stale ? answer() : null;
      return (await gate) ?? old ?? answer();
    };
    return async answer => { release(answer); await flush(); };
  };
  return server;
}

/** Puts a new page, storage and fetch in place for one test. */
export function fakeBrowser(t, server) {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  for (const level of ['error', 'warn']) t.mock.method(console, level, () => {});
  const doc = fakeDocument();
  const stored = new Map();
  const values = { document: doc, fetch: server.fetch, confirm: () => true, window: undefined, location: undefined,
    localStorage: { getItem: key => stored.get(key) ?? null, setItem: (key, value) => stored.set(key, String(value)),
      removeItem: key => stored.delete(key) } };
  for (const [name, value] of Object.entries(values)) {
    Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
  }
  const dom = mountIndex(doc);
  const shown = [];
  dom.toastRoot.appendChild = el => { shown.push(el); return Element.prototype.appendChild.call(dom.toastRoot, el); };
  const toasts = () => shown.map(el => `${el.className.match(/toast-(\w+)/)[1]}: ${el.dataset.msg}`);
  const text = (...ids) => ids.map(id => dom[id].textContent);
  const disabled = (...ids) => ids.map(id => dom[id].disabled);
  const tab = () => dom.gTabs.querySelector('.active').dataset.gtab;
  const goTo = async name => { dom.gTabs.querySelector(`[data-gtab="${name}"]`).click(); await flush(); };
  const click = async id => { dom[id].click(); await flush(); };
  const open = async name => { settings.openGlobalSettings(name); await flush(); };
  const close = async () => { dom.globalModal.querySelector('[data-close]').click(); await flush(); };
  const forget = () => { shown.length = 0; dom.toastRoot.replaceChildren(); server.calls.length = 0; };
  t.after(async () => {
    closeAllModals();
    settings.initGlobalSettings({});
    await flush();
  });
  return { doc, dom, shown, toasts, forget, text, disabled, tab, goTo, click, open, close };
}

/** Opens the settings on `tab` with everything loaded. */
export async function settingsPage(t, { tab = 'models', callbacks = {}, before, ...state } = {}) {
  const server = fakeServer(state);
  before?.(server);
  const browser = fakeBrowser(t, server);
  const { dom } = browser;
  settings.initGlobalSettings(dom, { openModal, closeModal, ...callbacks });
  const type = (id, value) => { dom[id].value = value; dom[id].dispatchEvent({ type: 'input' }); };
  const edit = async (id, value) => {
    type(id, value);
    dom[id].dispatchEvent({ type: 'change' });
    await flush();
  };
  const open = (name = tab) => browser.open(name);
  const tick = async ms => { t.mock.timers.tick(ms); await flush(); };
  await open();
  server.calls.length = 0;
  return { ...browser, server, type, edit, open, tick };
}
