// The ADV stage on the fake DOM: mountAdv with a hand-driven controller, voice, clock and image decoding.
import { mountAdv } from '../../frontend/src/adv/adv_app.js';
import { DEFAULT_SESSION_SETTINGS } from '../../frontend/src/store.js';
import { Element, fakeClock, fakeDocument, microtasks } from './adv_dom.mjs';

export function setupStage(t, options = {}) {
  const doc = fakeDocument();
  globalThis.document = doc;
  const clock = fakeClock(), frames = new Map(), loads = [], listeners = new Map(), mediaListeners = new Set();
  const viewport = doc.createElement('div'), saves = [];
  let frameId = 0, voiceEnd, overlayChange, subscription, turn, lines = [];
  const sessions = [0, 1].map(n => ({ id: `s_${n}`, title: `对话 ${n}`, messages: [...options.messages?.[n] || []],
    settings: { ...DEFAULT_SESSION_SETTINGS, advEnabled: true, advTextIntervalMs: 0, ...options.settings } }));
  let active = sessions[0], voiceEnabled = options.voice !== false;
  let character = options.character ?? { id: 1, name: '夏目', work: 'cafe' };
  class Image extends Element {
    constructor() { super('img', doc); }
    decode() {
      const load = { image: this, url: this.src };
      load.promise = new Promise((resolve, reject) => { load.resolve = resolve; load.reject = reject; });
      loads.push(load);
      return load.promise;
    }
  }
  const idle = () => !controller.busy;
  const controller = {
    busy: false, sent: [], retried: [], stopped: 0,
    on(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
      return () => listeners.get(type).delete(fn);
    },
    send(text) { return idle() && this.sent.push(text) > 0; },
    canRetry: user => idle() && Boolean(user?.failed) && active.messages.at(-1) === user,
    retry(user) { if (this.canRetry(user)) this.retried.push(user); },
    stop() { this.stopped++; },
  };
  const audio = {
    played: [], stopped: [], supportsStartNotification: options.startNotification === true,
    playLine(index, chunks, opts) {
      this.played.push({ index, urls: chunks.map(chunk => chunk.audio_url), opts });
      return new Promise(resolve => { voiceEnd = resolve; });
    },
    stopLine(opts) { this.stopped.push(opts); voiceEnd?.('interrupted'); },
  };
  const dom = Object.fromEntries(['root', 'sidebar', 'messages', 'input', 'micBtn', 'gDashPerfSummary']
    .map(key => [key, doc.body.appendChild(doc.createElement(key === 'input' ? 'textarea' : 'div'))]));
  const media = { matches: false, addEventListener: (_, fn) => mediaListeners.add(fn),
    removeEventListener: (_, fn) => mediaListeners.delete(fn) };
  const calls = { settings: 0, models: 0, mic: 0, backgrounds: 0 };
  const app = mountAdv(dom, {
    controller, audio, clock, viewport, ImageClass: Image, matchMedia: () => media,
    raf: fn => { frames.set(++frameId, fn); return frameId; }, cancelRaf: id => frames.delete(id),
    getSession: () => active, getCharacter: () => character, voiceEnabled: () => voiceEnabled,
    toggleVoice: () => { voiceEnabled = !voiceEnabled; }, loadPortrait: async () => options.portrait ?? null,
    saveSettings: patch => { saves.push(patch); Object.assign(active.settings, patch); },
    onSettings: () => { calls.settings++; }, onModelSettings: () => { calls.models++; }, onMic: () => { calls.mic++; },
    subscribeOverlay: fn => { overlayChange = fn; return () => { overlayChange = null; }; },
    subscribe: fn => { subscription = fn; return () => { subscription = null; }; },
    ...options.deps,
    fetchBackgrounds: async () => {
      calls.backgrounds++;
      return options.backgrounds?.() ?? { works: [], backgrounds: [] };
    },
  });
  t.after(() => app.unmount());
  const stage = app.stage.stage;
  const emit = (type, event) => { for (const fn of [...listeners.get(type) || []]) fn(event); };
  const h = {
    app, stage, doc, dom, clock, controller, audio, sessions, calls, saves, viewport, emit, listeners, mediaListeners,
    q: selector => stage.querySelector(selector), all: selector => stage.querySelectorAll(selector),
    key: (key, more = {}) => stage.dispatchEvent({ type: 'keydown', key, ...more }),
    text: () => stage.querySelector('.adv-primary-text').textContent,
    hidden: selector => stage.querySelector(selector).classList.contains('is-hidden'),
    start(id = 'turn_0') {
      turn = id; lines = []; controller.busy = true;
      const userMessage = { id: `user_${id}`, role: 'user', content: '问题' };
      active.messages.push(userMessage);
      emit('turnstart', { originId: active.id, assistantMessage: { id, role: 'assistant' }, userMessage });
    },
    line(index = 0, extra = {}) {
      const line = { index, zh: '你好世界。', ja: 'こんにちは。', emotion: 'gentle', act: {}, ...extra };
      lines = [...lines.filter(other => index > 0 && other.index !== index), line];
      emit('line', { messageId: turn, line });
    },
    voiced(index = 0, status = 'ready', id = turn) {
      const chunks = status === 'ready' ? [{ index: 0, line: index, audio_url: `/audio/${index}.wav` }] : [];
      const line = id === turn && lines.find(item => item.index === index);
      if (line) line.audio = { status, chunks };
      emit('line_audio', { messageId: id, line: index, status, chunks });
    },
    // A turn with `count` lines, each with its voice ('ready', 'failed' or '' for one still being made).
    reply(count, voice = 'ready') {
      h.start();
      for (let i = 0; i < count; i++) {
        h.line(i, { zh: `第${i}句` });
        if (voice) h.voiced(i, voice);
      }
    },
    // Like conversation.js: the lines that arrived are stored as a message of their own id.
    store(content = '回复') {
      controller.busy = false;
      const message = { id: `m_${turn}`, role: 'assistant', content, lines };
      if (message.lines.length) active.messages.push(message);
      return message;
    },
    done(meta, content) { emit('done', { originId: active.id, message: h.store(content), meta }); },
    fail(error = '测试故障', code = undefined) {
      h.store();
      const user = active.messages.at(-1);
      if (user.role === 'user') user.failed = { error, code };
      emit('error', { originId: active.id, error, code });
      return user;
    },
    endVoice: outcome => voiceEnd?.(outcome),
    // The images asked for cannot be loaded.
    async refuse() {
      await microtasks();
      for (const load of loads.splice(0)) load.reject(new Error('403'));
      await microtasks();
    },
    // The images asked for arrive, and the stage paints them.
    async paint() {
      for (let i = 0; i < 4; i++) {
        for (const load of loads.splice(0)) load.resolve();
        await microtasks();
        for (const [id, fn] of [...frames]) { frames.delete(id); fn(); }
      }
      return app.sprite.getLastCommitted();
    },
    background: () => app.stage.background.querySelectorAll('.adv-bg-image')
      .find(image => image.classList.contains('is-visible'))?.src ?? '',
    motion: matches => { media.matches = matches; for (const fn of mediaListeners) fn({ matches }); },
    overlay: open => overlayChange(open),
    switchSession: n => { active = sessions[n]; subscription(); },
    switchCharacter: next => { character = next; subscription(); },
  };
  return h;
}

// Every glyph is `width` wide, so a line longer than the 1100 px column takes several pages.
export function wideGlyphs(h, width = 100) {
  for (const name of ['.adv-text-measurer', '.adv-subtitle-measurer']) {
    const el = h.q(name);
    el.getBoundingClientRect = () => ({ width: el.textContent.length * width, height: 46 });
  }
}
