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
export const imageClass = (doc, decode) => class extends Element {
  constructor() { super('img', doc); }
  decode() { return decode; }
};

// Stands in for the chat controller: `emit` plays the events the real one sends.
const fakeController = extra => {
  const listeners = [];
  return { busy: false, retried: [], stop() {}, send: () => true, canRetry: user => Boolean(user?.failed),
    retry(user) { this.retried.push(user); },
    on(type, fn) {
      const entry = { type, fn };
      listeners.push(entry);
      return () => listeners.splice(listeners.indexOf(entry), 1);
    },
    emit: (type, event) => listeners.filter(entry => entry.type === type).forEach(entry => entry.fn(event)), ...extra };
};
// A voice that plays until the test ends it.
const fakeAudio = () => ({ played: [], end: null,
  playLine(index, chunks, { msgId } = {}) {
    this.played.push([msgId, index, chunks[0].audio_url]);
    return new Promise(resolve => { this.end = resolve; });
  },
  stopLine() { this.end?.('interrupted'); },
  async finish(result) {
    this.end(result);
    await microtasks();
  } });

// The whole ADV stage on a fake document and clock.
export function mountApp(t, { settings, voice = true, messages = [], ...deps } = {}) {
  const doc = fakeDocument(), clock = fakeClock(), controller = fakeController(), calls = { settings: 0, models: 0 };
  const opened = name => () => { calls[name] += 1; };
  globalThis.document = doc;
  const active = { id: 's_0', title: '会话', messages,
    settings: { ...DEFAULT_SESSION_SETTINGS, advEnabled: true, ...settings } };
  let turn;
  const root = doc.body.appendChild(doc.createElement('div'));
  const app = mountAdv({ root }, { controller, audio: fakeAudio(), clock, getSession: () => active,
    voiceEnabled: () => voice, getCharacter: () => ({ id: 1, name: '测试角色' }),
    ImageClass: imageClass(doc, new Promise(() => {})), loadPortrait: async () => null, raf: () => 1, cancelRaf() {},
    viewport: doc.createElement('div'), saveSettings: patch => Object.assign(active.settings, patch),
    onModelSettings: opened('models'), onSettings: opened('settings'), onSessionSettings: opened('settings'),
    ...deps });
  t.after(() => app.unmount());
  return { app, doc, clock, controller, calls, stage: app.stage.stage, active,
    q: selector => app.stage.stage.querySelector(selector),
    start(id = 'turn') {
      const userMessage = { id: `u_${id}`, role: 'user', content: '用户提问', ts: Date.now() };
      turn = { id, role: 'assistant', lines: [], ts: Date.now() };
      controller.busy = true;
      active.messages.push(userMessage, turn);
      controller.emit('turnstart', { originId: active.id, assistantMessage: turn, userMessage });
    },
    line(index = 0) {
      const line = { index, zh: '你好世界。', ja: 'こんにちは。', act: {}, audio: ready(index) };
      turn.lines.push(line);
      controller.emit('line', { messageId: turn.id, line });
    },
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
    onClose: () => { calls.closed += 1; },
    onJumpSession: (id, hit) => calls.jumps.push([id, hit?.message_id]), ...deps });
  t.after(() => log.destroy());
  const all = selector => log.element.querySelectorAll(selector);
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
    texts: () => all('.adv-log-entry').filter(e => !e.hidden)
      .map(entry => entry.querySelector('.adv-log-primary').textContent) };
}
