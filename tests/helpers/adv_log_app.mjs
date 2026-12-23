import { mountAdv } from '../../frontend/src/adv/adv_app.js';
import { createBacklog } from '../../frontend/src/adv/backlog.js';
import { DEFAULT_SESSION_SETTINGS } from '../../frontend/src/store.js';
import { Element, fakeClock, fakeDocument, microtasks } from './adv_dom.mjs';

export const memoryStorage = (entries = {}) => {
  const map = new Map(Object.entries(entries));
  return { getItem: k => map.get(k) ?? null, setItem: (k, v) => map.set(k, String(v)), removeItem: k => map.delete(k) };
};
export const ready = (index, url = `/audio/${index}.wav`) => (
  { status: 'ready', chunks: [{ index, line: index, audio_url: url }] });

// Stands in for the chat controller: `emit` plays the events the real one sends.
const fakeController = extra => {
  const listeners = new Map();
  return { busy: false, retried: [], stop() {}, send: () => true, canRetry: user => Boolean(user?.failed),
    retry(user) { this.retried.push(user); },
    on(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
      return () => listeners.get(type).delete(fn);
    },
    emit: (type, event) => [...listeners.get(type) || []].forEach(fn => fn(event)), ...extra };
};
// A voice that plays until the test ends it.
const fakeAudio = () => ({ played: [], stopped: 0, end: null,
  playLine(index, chunks, { msgId } = {}) {
    this.played.push([msgId, index, chunks[0].audio_url]);
    return new Promise(resolve => { this.end = resolve; });
  },
  stopLine() {
    this.stopped += 1;
    this.end?.('interrupted');
  },
  async finish(result) {
    this.end(result);
    await microtasks();
  } });

// The whole ADV stage on a fake document and clock.
export function mountApp(t, { settings, voice = true, messages = [], ...deps } = {}) {
  const doc = fakeDocument(), clock = fakeClock(), controller = fakeController(), audio = fakeAudio();
  globalThis.document = doc;
  const sessions = [0, 1].map(n => ({ id: `s_${n}`, title: `会话 ${n}`, hasMoreHistory: false,
    messages: n ? [] : messages, settings: { ...DEFAULT_SESSION_SETTINGS, advEnabled: true, ...settings } }));
  let active = sessions[0], turn, subscription;
  const calls = { settings: 0, models: 0 }, count = name => () => { calls[name] += 1; };
  const dom = Object.fromEntries(['root', 'sidebar', 'messages', 'input', 'micBtn']
    .map(key => [key, doc.createElement(key === 'input' ? 'textarea' : 'div')]));
  doc.body.append(...Object.values(dom));
  const media = { matches: false, watching: [], removeEventListener() {},
    addEventListener(_, fn) { this.watching.push(fn); } };
  class ImageClass extends Element {
    constructor() { super('img', doc); }
    decode() { return new Promise(() => {}); }
  }
  const app = mountAdv(dom, { controller, audio, clock, ImageClass, getSession: () => active,
    voiceEnabled: () => voice, getCharacter: () => ({ id: 1, name: '测试角色' }), loadPortrait: async () => null,
    raf: () => 1, cancelRaf() {}, matchMedia: () => media, viewport: doc.createElement('div'),
    saveSettings: patch => Object.assign(active.settings, patch), subscribe: fn => { subscription = fn; },
    onSettings: count('settings'), onSessionSettings: count('settings'), onModelSettings: count('models'), ...deps });
  t.after(() => app.unmount());
  return { app, doc, clock, controller, audio, calls, stage: app.stage.stage, get active() { return active; },
    q: selector => app.stage.stage.querySelector(selector),
    switchSession(n) {
      active = sessions[n];
      subscription();
    },
    reduceMotion() {
      media.matches = true;
      media.watching.forEach(fn => fn(media));
    },
    start(id = 'turn') {
      turn = { id, role: 'assistant', lines: [], ts: Date.now() };
      controller.busy = true;
      const userMessage = { id: `u_${id}`, role: 'user', content: '用户提问', ts: Date.now() };
      active.messages.push(userMessage, turn);
      controller.emit('turnstart', { originId: active.id, assistantMessage: turn, userMessage });
      return userMessage;
    },
    line(index = 0, extra = {}) {
      const line = { index, zh: '你好世界。', ja: 'こんにちは。', emotion: 'gentle', act: {}, audio: ready(index), ...extra };
      turn.lines.push(line);
      controller.emit('line', { messageId: turn.id, line });
    },
    lineAudio: line => controller.emit('line_audio', { messageId: turn.id, line, ...ready(line) }),
    done(type = 'done', extra = {}) {
      controller.busy = false;
      active.messages = active.messages.filter(m => m.role === 'user' || m.lines?.length);
      controller.emit(type, { originId: active.id, ...extra });
    } };
}

// 「记录」 on its own, for what does not need the stage behind it.
export function openLog(t, session, { controller: can, ...deps } = {}) {
  const doc = fakeDocument(), audio = fakeAudio(), controller = fakeController(can), calls = { closed: 0, jumps: [] };
  const log = createBacklog(doc.body, { getSession: () => session, getSettings: () => DEFAULT_SESSION_SETTINGS,
    getCharacter: () => ({ name: '栞' }), voiceEnabled: () => true, audio, controller,
    onJumpSession: (id, hit) => calls.jumps.push([id, hit?.message_id]), onClose: () => { calls.closed += 1; }, ...deps });
  t.after(() => log.destroy());
  const all = selector => log.element.querySelectorAll(selector);
  const text = entry => entry.querySelector('.adv-log-primary').textContent;
  return { doc, log, session, audio, controller, calls, all, one: selector => all(selector)[0],
    button: label => all('button').find(b => b.textContent === label),
    tab: name => log.element.querySelector(`[data-log-filter="${name}"]`).click(),
    pressed: () => all('[data-log-filter]').filter(b => b.getAttribute('aria-pressed') === 'true')
      .map(b => b.dataset.logFilter),
    search(value) {
      log.searchInput.value = value;
      log.searchInput.dispatchEvent({ type: 'input' });
    },
    empty: () => all('.adv-log-empty')[0]?.textContent,
    texts: () => all('.adv-log-entry').filter(e => !e.hidden).map(text) };
}
