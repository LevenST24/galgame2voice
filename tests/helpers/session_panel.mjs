// A fake page and server for the character screens, and the whole「角色与会话」panel on top of them.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fakeDocument } from './adv_dom.mjs';
import { state, loadState, DEFAULT_SESSION_SETTINGS } from '../../frontend/src/store.js';
import * as voice from '../../frontend/src/controllers/voice_settings.js';

export const settle = async (rounds = 12) => {
  for (let i = 0; i < rounds; i += 1) await new Promise((resolve) => setImmediate(resolve));
};
export const all = (el) => [el, ...(el.children || []).flatMap(all)];
/** The text a player can see: hidden parts are left out. */
export const textOf = (el) => (el.hidden || el.classList?.contains('hidden') ? ''
  : [el.textContent || '', ...(el.children || []).map(textOf)].filter(Boolean).join('\n'));
/** Checks that the player sees these words, in this order. */
export const shows = (el, words) => assert.match(textOf(el), new RegExp(words.replaceAll(' ', '.*'), 's'));
export const attr = (root, name, value) => all(root).find((el) => el.getAttribute?.(name) === value);

// What the player does; await it to let the page react.
export const click = (el) => { el.click(); return settle(); };
export const fire = (el, type = 'change', event = {}) => {
  el.dispatchEvent({ type, target: el, ...event });
  return settle();
};
export const enter = (el, value, type = 'change') => { el.value = value; return fire(el, type); };
export const tick = (box, checked = true) => { box.checked = checked; return fire(box); };

/** An answer that comes when the test says so; await `resolve` to let the page react. */
export function deferred() {
  let answer;
  const promise = new Promise((resolve) => { answer = resolve; });
  return { promise, resolve: (value) => { answer(value); return settle(); } };
}

/** An answer other than 200, for a route of page(). */
export const reply = (status, data) => ({ replyStatus: status, data });
/** The answer that carries a character pack. */
export const packResponse = () => ({ ok: true, blob: async () => new Blob(['PK']), headers: new Headers({
  'content-disposition': `attachment; filename="pack.zip"; filename*=UTF-8''${encodeURIComponent('琉璃.zip')}`,
}) });

/** Puts globals in place for one test and restores them after it. */
export function withGlobals(t, values) {
  const before = Object.fromEntries(Object.keys(values).map((key) => [key, globalThis[key]]));
  Object.assign(globalThis, values);
  t.after(() => Object.assign(globalThis, before));
}

/** The browser around a controller: `routes` answers requests, the rest records what the page did. */
export function page(t, routes = {}) {
  const doc = fakeDocument();
  const make = (tag, id, value = '') => doc.body.appendChild(Object.assign(doc.createElement(tag), { id, value }));
  const stored = new Map();
  const blobs = [];
  const h = { doc, make, routes, stored, calls: [], toasts: [], asked: [], answer: () => true, downloads: [] };
  const toastRoot = make('div', 'toastRoot');
  toastRoot.appendChild = (el) => {
    h.toasts.push({ msg: el.dataset.msg, kind: /toast-(\w+)/.exec(el.className)[1], button: el.children[1] });
    t.after(() => clearTimeout(el._timer));
  };
  const create = doc.createElement;
  doc.createElement = (tag) => {
    const el = create(tag);
    if (tag === 'a') el.click = () => h.downloads.push([el.download, blobs[el.href.slice(5) - 1]]);
    if (tag === 'audio') h.audio = Object.assign(el, { play() { el.playing = el.src; }, pause() { el.playing = ''; } });
    return el;
  };
  t.mock.method(URL, 'createObjectURL', (blob) => `blob:${blobs.push(blob)}`);
  t.mock.method(URL, 'revokeObjectURL', () => {});
  withGlobals(t, {
    document: doc,
    window: { confirm: (question) => h.answer(h.asked.push(question)), sessionStorage: { getItem: () => 'token-123' } },
    localStorage: { getItem: (key) => stored.get(key) ?? null, setItem: (key, value) => stored.set(key, value) },
    fetch: async (url, init = {}) => {
      const call = `${init.method || 'GET'} ${url}`;
      const body = typeof init.body === 'string' ? JSON.parse(init.body) : init.body;
      h.calls.push({ call, body, init });
      const result = await (h.routes[call] ?? h.routes.otherwise)?.(body, call);
      if (typeof result?.blob === 'function') return result;
      const { replyStatus: status = 200, data = result ?? {} } = result ?? {};
      return { ok: status < 400, status, json: async () => structuredClone(data) };
    },
  });
  t.mock.method(console, 'error', () => {});
  h.sent = (call) => h.calls.filter((item) => item.call === call).map((item) => item.body);
  h.toast = () => h.toasts.at(-1) ?? { msg: '' };
  return h;
}

// Like a browser: a <select> only takes a value it has an option for, and shows its first option by itself.
function asSelect(el) {
  let picked = null;
  Object.defineProperty(el, 'value', {
    get: () => String((picked === null ? el.children[0] : picked)?.value ?? ''),
    set: (next) => { picked = el.children.find((option) => String(option.value) === String(next)); },
  });
  Object.defineProperty(el, 'innerHTML', { set(options) {
    picked = null;
    el.replaceChildren(...[...options.matchAll(/<option value="([^"]*)"/g)].map(([, value]) => (
      Object.assign(el.ownerDocument.createElement('option'), { value }))));
  } });
  return el;
}

const html = readFileSync(new URL('../../frontend/index.html', import.meta.url), 'utf8');

/** The elements of the real page the panel works with, by ID, with their start value, classes and options. */
const elements = (h) => Object.fromEntries(
  [...html.matchAll(/<(\w+)\b([^>]*\bid="(s[A-Z]\w*|sessionModal|smTitle)"[^>]*)>/g)].map(([, tag, attributes, id]) => {
    const read = (name) => new RegExp(`\\b${name}="([^"]*)"`).exec(attributes)?.[1] ?? '';
    const el = h.make(tag, id);
    el.className = read('class');
    // Like a browser: a slider snaps to its step, a <textarea> keeps LF only.
    const snap = (next) => Number((Math.round(next / read('step')) * read('step')).toFixed(2));
    const clean = (next) => String(read('type') === 'range' ? snap(next) : next).replace(/\r\n?/g, '\n');
    if (tag === 'select') asSelect(el).innerHTML = html.slice(html.indexOf(`id="${id}"`)).split('</select>')[0];
    else {
      let value = read('value');
      Object.defineProperty(el, 'value', { get: () => value, set: (next) => { value = clean(next); } });
    }
    return [id, el];
  }),
);

/** The panel for a chat bound to `bound`; `voices` and `active` are what the server lists. */
export function panel(t, options = {}) {
  const { voices = [], active = voices[0]?.id ?? null, bound = null, settings, routes, ...callbacks } = options;
  // The voice list outlives the panel; the next test starts without one.
  t.after(async () => {
    voice.disposeVoiceSettings();
    h.routes = { otherwise: () => ({ profiles: [], active_profile_id: null }) };
    await voice.fetchVoiceProfiles();
  });
  const h = page(t, routes);
  Object.assign(h, { voice, voices, active, closed: 0, cancelled: 0, reloaded: [] });
  h.routes.otherwise = (_body, call) => (call !== 'GET /api/voice/profiles' ? {}
    : { profiles: h.voices, active_profile_id: h.active, catalog_warning: h.warning });
  const dom = h.dom = elements(h);
  dom.close = dom.sessionModal.appendChild(h.doc.createElement('button'));
  dom.close.setAttribute('data-close', '');
  loadState();
  const newChat = (title, voiceProfileId, more) => ({
    id: `${title}-${Math.random()}`, title, messages: [], updatedAt: 1000,
    settings: { ...DEFAULT_SESSION_SETTINGS, voiceProfileId, ...more },
  });
  h.session = newChat('这个会话', bound, settings);
  h.other = newChat('另一个会话', null);
  state.sessions = [h.session, h.other];
  state.activeId = h.session.id;

  voice.invalidateScannedModels();
  voice.initVoiceSettings(dom, {
    openModal: (modal) => { modal.hidden = false; modal.classList.remove('hidden'); },
    closeModal: () => { h.closed += 1; },
    renderHeader: () => { h.header = state.sessions.find((session) => session.id === state.activeId)?.title; },
    renderSidebar: () => { h.sidebar = state.sessions.map((session) => session.title); },
    onCharactersChanged: (ids) => h.reloaded.push(ids),
    invalidateSessionSync: () => { h.cancelled += 1; }, // An answer still on its way must not undo a choice.
    ...callbacks,
  });
  h.open = async () => { await voice.openSessionSettings(); await settle(); };
  h.pick = (value) => enter(dom.sVoice, String(value));
  h.press = (id) => click(dom[id]);
  h.save = async (values = {}) => {
    for (const [id, value] of Object.entries(values)) dom[id].value = value;
    await h.press('sSave');
  };
  h.kept = () => JSON.parse(h.stored.get('gal2voice.chat.v1')).sessions.map((chat) => chat.settings.voiceProfileId);
  h.options = (id = 'sVoice') => dom[id].children.map((option) => option.textContent);
  return h;
}

export async function openPanel(t, options) {
  const h = panel(t, options);
  await h.open();
  return h;
}
