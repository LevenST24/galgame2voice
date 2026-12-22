import assert from 'node:assert/strict';
import test from 'node:test';
import { mountAdv } from '../frontend/src/adv/adv_app.js';
import { createConversation } from '../frontend/src/conversation.js';
import { createLineAudioRecovery } from '../frontend/src/controllers/line_audio_recovery.js';
import { DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { renderSessionList } from '../frontend/src/ui.js';
import { fakeDocument, fakeClock, Element, microtasks } from './helpers/adv_dom.mjs';
import { fakeChatStream, tick } from './helpers/chat_stream.mjs';

const portrait = (file = '/art.png') => ({ enabled: true, defaultCostume: 'uniform',
  costumes: [{ id: 'uniform', faceRect: { x: 0, y: 0, width: 400, height: 450 }, headAnchor: { x: 200, y: 0 } }],
  sprites: { uniform: { smile: { file, width: 800, height: 1600 } } },
  faces: { smile: { primary: 'gentle' } }, expressionSets: { gentle: [{ id: 'smile' }] } });

function setup(t, options = {}) {
  const doc = fakeDocument(); globalThis.document = doc;
  const clock = fakeClock(), frames = new Map(), loads = [], listeners = new Map(), mediaListeners = new Set();
  const viewport = doc.createElement('div');
  let frameId = 0, voiceEnd, overlayChange, subscription;
  const sessions = [0, 1].map(n => ({ id: `s_${n}`, settings: { ...DEFAULT_SESSION_SETTINGS, advEnabled: true, ...options.settings }, messages: [...options.messages?.[n] || []] }));
  let active = sessions[0], character = options.character ?? { id: 1, name: '测试角色' }, voiceEnabled = options.voice !== false;
  class Image extends Element {
    constructor() { super('img', doc); }
    decode() {
      const load = { image: this, url: this.src };
      load.promise = new Promise((resolve, reject) => { load.resolve = resolve; load.reject = reject; });
      loads.push(load); return load.promise;
    }
  }
  const controller = {
    busy: false, sent: [], retried: [], stopped: 0,
    on(type, fn) { if (!listeners.has(type)) listeners.set(type, new Set()); listeners.get(type).add(fn); return () => listeners.get(type).delete(fn); },
    send(text) { if (this.busy || active.loadingOlder || active.deleting) return false; this.sent.push(text); return true; },
    canRetry(user) { return !this.busy && !active.loadingOlder && !active.deleting && !!user?.failed && active.messages.at(-1) === user; },
    retry(user) { if (this.canRetry(user)) this.retried.push(user); }, stop() { this.stopped++; },
  };
  const audio = { played: [], stopped: [],
    supportsStartNotification: options.startNotification === true,
    playLine(index, chunks, opts) { this.played.push({ index, chunks, opts }); return new Promise(resolve => { voiceEnd = resolve; }); },
    stopLine(opts) { this.stopped.push(opts); voiceEnd?.('interrupted'); },
  };
  const dom = Object.fromEntries(['root', 'sidebar', 'messages', 'input', 'micBtn'].map(key => [key, doc.createElement(key === 'input' ? 'textarea' : 'div')]));
  for (const el of Object.values(dom)) doc.body.appendChild(el);
  const mql = { matches: false, addEventListener: (_, fn) => mediaListeners.add(fn), removeEventListener: (_, fn) => mediaListeners.delete(fn) };
  const calls = { settings: 0, models: 0, newSession: 0, history: 0, mic: 0 };
  const app = mountAdv(dom, { controller, audio, clock, getSession: () => active, voiceEnabled: () => voiceEnabled,
    toggleVoice: () => { voiceEnabled = !voiceEnabled; },
    getCharacter: () => character, ImageClass: Image,
    loadPortrait: options.loadPortrait || (async () => options.art ? portrait() : null),
    ...(options.loadAffection ? { loadAffection: options.loadAffection } : {}),
    raf: fn => { frames.set(++frameId, fn); return frameId; }, cancelRaf: id => frames.delete(id),
    matchMedia: () => mql, viewport,
    saveSettings: patch => { Object.assign(active.settings, patch); },
    onSettings: () => { calls.settings++; }, onModelSettings: () => { calls.models++; },
    onNewSession: () => { calls.newSession++; }, onMic: () => { calls.mic++; },
    subscribeOverlay: fn => { overlayChange = fn; return () => { overlayChange = null; }; },
    subscribe: fn => { subscription = fn; return () => { subscription = null; }; },
    ...options.deps?.(doc),
  });
  t.after(() => app.unmount());
  const emit = (type, event) => { for (const fn of [...listeners.get(type) || []]) fn(event); };
  let turn = 'turn_0';
  const start = (id = 'turn_0') => {
    turn = id; controller.busy = true;
    const userMessage = { id: 'user_0', role: 'user', content: '问题', recording: 'keep' };
    active.messages.push(userMessage);
    emit('turnstart', { originId: active.id, assistantMessage: { id }, userMessage });
  };
  const line = (index = 0, extra = {}) => {
    const record = { index, zh: '你好世界。', ja: 'こんにちは。', emotion: 'gentle', act: {}, ...extra };
    active.messages.push(record); emit('line', { messageId: turn, line: record }); return record;
  };
  const audioEvent = (index = 0, status = 'ready', id = turn) => {
    const event = { messageId: id, line: index, status,
      chunks: status === 'ready' ? [{ index: 0, line: index, audio_url: '/audio/0.wav' }] : [] };
    if (id === turn) {
      const record = active.messages.findLast(message => message.index === index);
      if (record) record.audio = { status, chunks: event.chunks };
    }
    emit('line_audio', event);
  };
  const done = (type = 'done') => {
    controller.busy = false;
    if (type === 'error' && active.messages.at(-1)?.role === 'user') active.messages.at(-1).failed = { error: '测试故障' };
    emit(type, { originId: active.id, error: type === 'error' ? '测试故障' : undefined });
  };
  return { app, doc, dom, clock, frames, loads, controller, audio, sessions, calls, listeners, mediaListeners, viewport,
    emit, start, line, audioEvent, done,
    endVoice: outcome => voiceEnd?.(outcome),
    flush: () => { for (const [id, fn] of [...frames]) { frames.delete(id); fn(); } },
    motion: matches => { mql.matches = matches; for (const fn of mediaListeners) fn({ matches }); },
    overlay: open => overlayChange(open),
    switchSession: n => { active = sessions[n]; subscription(); },
    switchCharacter: id => { character = { id, name: `角色 ${id}` }; subscription(); },
    voiceMode: value => { voiceEnabled = value; subscription(); },
    subscriptions: () => [subscription, overlayChange],
  };
}

test('line → audio wait → per-line voice and typewriter → click reveal → advance → player', t => {
  const h = setup(t); h.start(); h.line();
  assert.equal(h.app.player.state, 'waiting_audio'); h.clock.tick(1499);
  assert.equal(h.audio.played.length, 0); h.audioEvent();
  assert.equal(h.app.player.state, 'revealing'); assert.equal(h.audio.played[0].opts.msgId, 'turn_0');
  const primary = h.app.stage.stage.querySelector('.adv-primary-text');
  const before = primary.textContent; h.clock.tick(60); assert.notEqual(primary.textContent, before);
  h.app.action('advance'); assert.equal(h.app.player.state, 'waiting_advance');
  assert.equal(h.audio.stopped.length, 0, 'completing reveal retains voice');
  h.done(); assert.equal(h.app.player.state, 'waiting_advance', 'done never skips unread text');
  h.app.action('advance'); assert.equal(h.app.player.state, 'input');
  assert.equal(h.app.stage.stage.querySelector('.adv-name-text').textContent, '我');
});

test('the audio start notification reaches the sentence player before revealing', t => {
  const h = setup(t, { startNotification: true }); h.start(); h.line(); h.audioEvent();
  assert.equal(h.app.player.state, 'waiting_audio');
  h.clock.tick(2000);
  assert.equal(h.app.player.state, 'waiting_audio');
  h.audio.played[0].opts.onStart();
  assert.equal(h.app.player.state, 'revealing');
});

test('a line too wide for one row turns its pages as the voice reaches them', t => {
  const h = setup(t); h.start();
  for (const name of ['.adv-text-measurer', '.adv-subtitle-measurer']) {
    const el = h.app.stage.stage.querySelector(name);
    el.getBoundingClientRect = () => ({ width: el.textContent.length * 100, height: 46 });
  }
  let heard = null;
  h.audio.lineProgress = () => heard;
  h.line(0, { zh: '今天天气很好，我们一起去散步吧。', ja: '今日はいい天気ですね。' }); h.audioEvent();
  h.clock.tick(1000);
  assert.equal(h.app.player.page, 0);
  heard = 0.3; h.clock.tick(200);
  assert.equal(h.app.player.page, 0, 'the voice has not reached the second page yet');
  heard = 0.5; h.clock.tick(1000);
  assert.equal(h.app.player.page, 1);
  assert.match(h.app.stage.stage.querySelector('.adv-primary-text').textContent, /散步/);
  assert.equal(h.audio.stopped.length, 0, 'turning the page keeps the voice');
  heard = 1; h.clock.tick(1000);
  assert.equal(h.app.player.currentIndex, 0, 'the last page still waits for the reader');
});

test('AUTO in voice-priority mode turns the pages of a long voiced line with the voice, not ahead of it', t => {
  const h = setup(t, { startNotification: true }); h.start();
  for (const name of ['.adv-text-measurer', '.adv-subtitle-measurer']) {
    const el = h.app.stage.stage.querySelector(name);
    el.getBoundingClientRect = () => ({ width: el.textContent.length * 100, height: 46 });
  }
  let heard = 0;
  h.audio.lineProgress = () => heard;
  h.app.action('auto');
  assert.equal(h.app.player.auto, true);
  h.line(0, { zh: '今天天气很好，我们一起去散步吧。', ja: '今日はいい天気ですね。' }); h.audioEvent();
  h.audio.played[0].opts.onStart();
  heard = 0.2; h.clock.tick(4000);
  assert.equal(h.app.player.page, 0, 'AUTO must not turn the page while the voice is still reading it');
  heard = 0.6; h.clock.tick(200);
  assert.equal(h.app.player.page, 1, 'the page turns when the voice reaches it');
  assert.equal(h.audio.stopped.length, 0);
});

test('AUTO still moves on when a long line\'s voice fails before reaching the next page', async t => {
  const h = setup(t, { startNotification: true }); h.start();
  for (const name of ['.adv-text-measurer', '.adv-subtitle-measurer']) {
    const el = h.app.stage.stage.querySelector(name);
    el.getBoundingClientRect = () => ({ width: el.textContent.length * 100, height: 46 });
  }
  h.audio.lineProgress = () => 0.2;
  h.app.action('auto');
  h.line(0, { zh: '今天天气很好，我们一起去散步吧。', ja: '今日はいい天気ですね。' }); h.audioEvent();
  h.audio.played[0].opts.onStart();
  h.clock.tick(1000);
  assert.equal(h.app.player.page, 0);
  h.endVoice('failed'); await microtasks();
  h.clock.tick(6000);
  assert.equal(h.app.player.page, 1, 'AUTO falls back to reading time once the voice is gone');
});

test('AUTO in voice-priority mode cancels the preview page timer when late voice arrives on a nonfinal page', t => {
  const h = setup(t, { startNotification: true }); h.start();
  for (const name of ['.adv-text-measurer', '.adv-subtitle-measurer']) {
    const el = h.app.stage.stage.querySelector(name);
    el.getBoundingClientRect = () => ({ width: el.textContent.length * 100, height: 46 });
  }
  let heard = 0;
  h.audio.lineProgress = () => heard;
  h.app.action('auto');
  h.line(0, { zh: '今天天气很好，我们一起去散步吧。', ja: '今日はいい天気ですね。' });
  h.app.action('advance'); // preview text while waiting for audio
  h.clock.tick(500);
  assert.equal(h.app.player.state, 'waiting_advance');
  assert.equal(h.app.player.page, 0);
  h.audioEvent(); // late audio starts playing from page 0
  heard = 0.2; h.clock.tick(4000);
  assert.equal(h.app.player.page, 0, 'late voice takes over page turning from the pre-voice AUTO timer');
  heard = 0.6; h.clock.tick(200);
  assert.equal(h.app.player.page, 1, 'the page turns once the late voice reaches it');
});

test('replaying a multi-page line starts again from its first page and turns pages with the voice', async t => {
  const h = setup(t);
  for (const name of ['.adv-text-measurer', '.adv-subtitle-measurer']) {
    const el = h.app.stage.stage.querySelector(name);
    el.getBoundingClientRect = () => ({ width: el.textContent.length * 100, height: 46 });
  }
  let heard = 1;
  h.audio.lineProgress = () => heard;
  const primary = h.app.stage.stage.querySelector('.adv-primary-text');
  h.start(); h.line(0, { zh: '今天天气很好，我们一起去散步吧。', ja: '今日はいい天気ですね。' }); h.audioEvent(); h.done();
  h.clock.tick(1000); h.endVoice('ended'); await microtasks();
  assert.equal(h.app.player.page, 1);
  heard = 0; h.app.action('replay_voice');
  assert.equal(h.app.player.page, 0, 'the replay starts from the first page');
  assert.doesNotMatch(primary.textContent, /散步/);
  heard = 0.5; h.clock.tick(200);
  assert.equal(h.app.player.page, 1, 'the replay turns the page when the voice reaches it');
  assert.match(primary.textContent, /散步/);
  heard = null; h.app.action('replay_voice');
  assert.equal(h.app.player.page, 0);
  h.endVoice('ended'); await microtasks();
  assert.equal(h.app.player.page, 1, 'a replay heard to its end leaves the last page on screen');
  assert.equal(h.app.player.state, 'waiting_advance');
});

test('a replay that plays no sound puts back the page the player was reading', async t => {
  const h = setup(t);
  for (const name of ['.adv-text-measurer', '.adv-subtitle-measurer']) {
    const el = h.app.stage.stage.querySelector(name);
    el.getBoundingClientRect = () => ({ width: el.textContent.length * 100, height: 46 });
  }
  h.audio.lineProgress = () => null;
  const primary = h.app.stage.stage.querySelector('.adv-primary-text');
  h.start(); h.line(0, { zh: '今天天气很好，我们一起去散步吧。', ja: '今日はいい天気ですね。' }); h.audioEvent(); h.done();
  h.clock.tick(1000); h.endVoice('ended'); await microtasks();
  assert.equal(h.app.player.page, 1);
  for (const outcome of ['network', 'timeout', 'blocked', 'failed']) {
    h.app.action('replay_voice');
    assert.equal(h.app.player.page, 0, 'the replay starts from the first page');
    h.endVoice(outcome); await microtasks();
    assert.equal(h.app.player.page, 1, `${outcome}: the line is back on the page shown before 重播`);
    assert.match(primary.textContent, /散步/);
    assert.equal(h.app.player.state, 'waiting_advance');
  }
  h.app.action('advance');
  assert.equal(h.app.player.state, 'input', 'one click leaves the line instead of paging through it again');
});

test('a multi-page voiced line turns to its final page when playback ends between progress polls or during reveal', async t => {
  const h = setup(t, { settings: { advAutoMode: 'voice-priority', advAutoBaseMs: 0, advAutoPerCharMs: 0 } });
  for (const name of ['.adv-text-measurer', '.adv-subtitle-measurer']) {
    const el = h.app.stage.stage.querySelector(name);
    el.getBoundingClientRect = () => ({ width: el.textContent.length * 100, height: 46 });
  }
  let heard = 0.2;
  h.audio.lineProgress = () => heard;

  h.start('turn_short_tail');
  h.line(0, { zh: '今天天气很好，我们一起去散步吧。', ja: '今日はいい天気ですね。' });
  h.line(1, { zh: '走吧。', ja: '行こう。' });
  h.audioEvent(0);
  h.clock.tick(1000);
  assert.equal(h.app.player.page, 0);
  assert.equal(h.app.player.state, 'waiting_advance');

  h.app.action('auto');
  heard = null;
  h.endVoice('ended');
  await microtasks();
  assert.equal(h.app.player.currentIndex, 0);
  assert.equal(h.app.player.page, 1, 'natural voice end turns from nonfinal page to final page');

  h.clock.tick(300);
  assert.match(h.app.stage.stage.querySelector('.adv-primary-text').textContent, /散步/);
  assert.equal(h.app.player.currentIndex, 0, 'final page waits for post-voice AUTO delay');
  h.clock.tick(1200);
  assert.equal(h.app.player.currentIndex, 1);
  h.app.action('auto');

  h.start('turn_fast_voice');
  heard = 0.2;
  h.line(0, { zh: '今天天气很好，我们一起去散步吧。', ja: '今日はいい天気ですね。' });
  h.audioEvent(0);
  h.clock.tick(60);
  assert.equal(h.app.player.state, 'revealing');
  heard = null;
  h.endVoice('ended');
  await microtasks();
  assert.equal(h.app.player.page, 0, 'does not cut off typewriter mid-page');
  assert.equal(h.app.player.state, 'revealing');
  h.clock.tick(300);
  assert.equal(h.app.player.page, 1, 'turns to final page after Page 0 finishes revealing');
  h.clock.tick(500);
  assert.equal(h.app.player.state, 'waiting_advance');
  assert.equal(h.clock.timers.size, 0);

  h.start('turn_suspend_and_fail');
  heard = 0.1;
  h.line(0, { zh: '今天天气很好，我们一起去散步吧。', ja: '今日はいい天気ですね。' });
  h.audioEvent(0);
  h.clock.tick(1000);
  assert.equal(h.clock.timers.size, 1, 'followVoice poll timer is active while voice plays on Page 0');
  h.app.action('log');
  assert.equal(h.clock.timers.size, 0, 'suspend clears followVoice poll timer');
  h.app.action('log');

  h.start('turn_hidden_voice_end');
  h.line(0, { zh: '今天天气很好，我们一起去散步吧。', ja: '今日はいい天気ですね。' });
  h.audioEvent(0);
  h.clock.tick(1000);
  h.app.action('hide');
  heard = null;
  h.endVoice('ended');
  await microtasks();
  assert.equal(h.app.player.page, 0, 'hidden window does not turn past unread Page 0');
  h.app.action('unhide');
  assert.equal(h.app.player.page, 0);

  h.start('turn_voice_failed');
  h.line(0, { zh: '今天天气很好，我们一起去散步吧。', ja: '今日はいい天気ですね。' });
  h.audioEvent(0);
  h.clock.tick(1000);
  heard = null;
  h.endVoice('failed');
  await microtasks();
  assert.equal(h.app.player.page, 0, 'failed voice does not turn past Page 0');
});

test('timeout accepts late audio only on the current line and rejects old turn events', async t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0, advAutoMode: 'normal' } }); h.start(); h.line(); h.line(1);
  h.clock.tick(1500); assert.equal(h.app.player.state, 'waiting_advance');
  h.audioEvent(); assert.equal(h.audio.played.length, 1);
  h.app.action('advance'); h.audioEvent(0); assert.equal(h.audio.played.length, 1);
  h.audioEvent(1); assert.equal(h.audio.played[1].index, 1);
  h.endVoice('failed'); await microtasks();
  assert.ok(h.app.stage.stage.querySelector('.adv-voice-display').classList.contains('is-hidden'));
  h.start('turn_1'); h.line(); h.audioEvent(0, 'ready', 'turn_0');
  assert.equal(h.app.player.state, 'waiting_audio');
});

for (const status of ['skipped', 'failed']) test(`${status} audio reveals without deadlock`, t => {
  const h = setup(t); h.start(); h.line(); h.audioEvent(0, status);
  assert.equal(h.app.player.state, 'revealing'); assert.equal(h.audio.played.length, 0);
  h.done(); h.clock.tick(500); h.app.action('advance'); assert.equal(h.app.player.state, 'input');
});

for (const mode of ['normal', 'voice-priority']) test(`AUTO ${mode} honors text delay and voice policy`, async t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0, advAutoMode: mode, advAutoBaseMs: 0, advAutoPerCharMs: 0 } });
  h.start(); h.line(); h.line(1); h.audioEvent(); h.app.action('auto');
  h.clock.tick(1200);
  assert.equal(h.app.player.currentIndex, mode === 'normal' ? 1 : 0);
  if (mode === 'voice-priority') {
    h.endVoice('ended'); await microtasks(); h.clock.tick(699); assert.equal(h.app.player.currentIndex, 0);
    h.clock.tick(1); assert.equal(h.app.player.currentIndex, 1);
  }
});

test('SKIP suppresses audio and advances once per 80 ms; hidden window consumes restore click', t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0 } }); h.start(); h.line(); h.line(1); h.audioEvent();
  h.app.action('hide'); h.app.stage.stage.click(); assert.equal(h.app.player.hidden, false);
  assert.equal(h.app.player.currentIndex, 0, 'restore click is consumed');
  h.app.action('skip'); h.clock.tick(79); assert.equal(h.app.player.currentIndex, 0);
  h.clock.tick(1); assert.equal(h.app.player.currentIndex, 1); h.audioEvent(1);
  assert.equal(h.audio.played.length, 1, 'queued audio suppressed');
});

test('hidden window pauses AUTO, unhide restarts delay without losing a line', t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } }); h.start(); h.line(); h.line(1);
  h.app.action('auto'); h.app.action('hide'); h.clock.tick(10000);
  assert.equal(h.app.player.currentIndex, 0); assert.equal(h.app.textbox.isHidden, true);
  h.app.action('unhide'); h.clock.tick(2000); assert.equal(h.app.player.currentIndex, 1);
});

test('opening the input box stops AUTO and SKIP so the box stays open before typing', t => {
  for (const mode of ['auto', 'skip']) {
    const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } });
    h.start(); h.line(0); h.line(1); h.line(2);
    h.app.action(mode);
    h.app.action('input');
    const wrap = h.app.stage.stage.querySelector('.adv-player-input-wrap');
    assert.equal(h.app.player.auto, false, mode);
    assert.equal(h.app.player.skip, false, mode);
    h.clock.tick(10000);
    assert.equal(wrap.classList.contains('is-hidden'), false, `${mode}: the box is still open`);
    if (mode === 'auto') assert.equal(h.app.player.currentIndex, 0, 'AUTO did not advance');
  }
});

const inputOpen = h => {
  const q = selector => h.app.stage.stage.querySelector(selector).classList.contains('is-hidden');
  return !q('.adv-player-input-wrap') && q('.adv-speech-view');
};

test('the input box stays open when the line it was opened over gets its voice', t => {
  const h = setup(t); h.start(); h.line();
  assert.equal(h.app.player.state, 'waiting_audio');
  h.app.action('input'); assert.equal(inputOpen(h), true);
  h.audioEvent();
  assert.equal(h.audio.played.length, 1, 'the line goes on underneath');
  assert.equal(inputOpen(h), true, 'the box is still open');
  assert.equal(h.app.stage.stage.querySelector('.adv-name-text').textContent, '我');
  assert.equal(h.app.stage.stage.querySelector('.adv-click-glyph').classList.contains('is-hidden'), true);
  // The line was shown under the box, so a click on the stage only goes back to it, with its speaker.
  h.app.action('advance');
  assert.equal(inputOpen(h), false);
  assert.equal(h.app.player.state, 'revealing');
  assert.equal(h.app.stage.stage.querySelector('.adv-name-text').textContent, '测试角色');
  h.app.action('advance');
  assert.equal(h.app.player.state, 'waiting_advance');
  assert.equal(h.app.stage.stage.querySelector('.adv-primary-text').textContent, '「你好世界。」');
  assert.equal(h.app.stage.stage.querySelector('.adv-click-glyph').classList.contains('is-hidden'), false);
});

test('the input box stays open when the next streamed line arrives', t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } });
  h.start(); h.line(0); h.app.action('advance');
  assert.equal(h.app.player.state, 'waiting_line');
  h.app.action('input'); assert.equal(inputOpen(h), true);
  h.line(1, { zh: '第二句。' });
  assert.equal(h.app.player.currentIndex, 1);
  assert.equal(inputOpen(h), true, 'the box is still open');
  assert.equal(h.app.stage.stage.querySelector('.adv-primary-text').textContent, '「第二句。」', 'the line is shown underneath');
  // The first click shows the line that arrived under the box; it is not skipped.
  h.app.action('advance');
  assert.equal(inputOpen(h), false);
  assert.equal(h.app.player.currentIndex, 1);
  assert.equal(h.app.player.state, 'waiting_advance');
  assert.equal(h.app.stage.stage.querySelector('.adv-primary-text').textContent, '「第二句。」');
  h.app.action('advance');
  assert.equal(h.app.player.state, 'waiting_line', 'the second click advances');
});

test('the input box stays open through a window resize', t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } });
  h.start(); h.line(0); h.line(1);
  assert.equal(h.app.player.state, 'waiting_advance');
  h.app.action('input'); assert.equal(inputOpen(h), true);
  h.viewport.dispatchEvent({ type: 'resize' });
  assert.equal(inputOpen(h), true, 'the box is still open');
});

test('the input box stays open when an advance queued behind the voice runs', async t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0, advInterruptVoice: false } });
  h.start(); h.line(0); h.line(1); h.audioEvent(0); h.audioEvent(1);
  assert.equal(h.app.player.state, 'waiting_advance');
  h.app.action('advance');
  assert.equal(h.app.player.currentIndex, 0, 'the advance waits for the voice');
  h.app.action('input'); assert.equal(inputOpen(h), true);
  h.endVoice('ended'); await microtasks();
  assert.equal(h.app.player.currentIndex, 1);
  assert.equal(inputOpen(h), true, 'the box is still open');
  h.app.action('advance');
  assert.equal(inputOpen(h), false);
  assert.equal(h.app.player.currentIndex, 1, 'line 1 is shown, not skipped');
});

test('closing an input box opened over a line already read advances as one click', t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } });
  h.start(); h.line(0); h.line(1);
  assert.equal(h.app.player.state, 'waiting_advance');
  h.app.action('input'); h.viewport.dispatchEvent({ type: 'resize' });
  h.app.action('advance');
  assert.equal(inputOpen(h), false);
  assert.equal(h.app.player.currentIndex, 1);
});

test('sending from a reopened input box closes it for the reply', t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } });
  h.start(); h.line(0); h.done(); h.app.action('advance');
  assert.equal(h.app.player.state, 'input');
  h.app.action('input'); assert.equal(inputOpen(h), true);
  h.start('turn_1');
  assert.equal(inputOpen(h), false);
  assert.equal(h.app.stage.stage.querySelector('.adv-name-text').textContent, '测试角色');
});

test('starting AUTO, SKIP or voice replay closes a held input box', t => {
  for (const mode of ['auto', 'skip', 'skip-hold-start']) {
    const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } });
    h.start(); h.line(0); h.line(1, { zh: '第二句。' });
    assert.equal(h.app.player.state, 'waiting_advance');
    h.app.action('input'); assert.equal(inputOpen(h), true);
    h.app.action(mode);
    assert.equal(inputOpen(h), false, `${mode}: box closes immediately`);
    assert.equal(h.app.stage.stage.querySelector('.adv-name-text').textContent, '测试角色', mode);
    h.clock.tick(3000);
    assert.equal(h.app.player.currentIndex, 1, `${mode}: advances to line 1`);
    assert.equal(inputOpen(h), false, `${mode}: box stays closed on line 1`);
  }
  const h = setup(t, { settings: { advTextIntervalMs: 0 } });
  h.start(); h.line(0); h.audioEvent(0); h.endVoice('ended'); h.done();
  assert.equal(h.app.player.state, 'waiting_advance');
  h.app.action('input'); assert.equal(inputOpen(h), true);
  h.app.action('replay_voice');
  assert.equal(inputOpen(h), false, 'replay_voice closes the held input box');
  assert.equal(h.app.stage.stage.querySelector('.adv-name-text').textContent, '测试角色');
});

test('closing a held input box restores the click-wait glyph when still waiting to advance', t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0, advInterruptVoice: false } });
  h.start(); h.line(0); h.line(1); h.audioEvent(0); h.audioEvent(1);
  const glyph = h.app.stage.stage.querySelector('.adv-click-glyph');
  assert.equal(h.app.player.state, 'waiting_advance');
  assert.equal(glyph.classList.contains('is-hidden'), false);
  h.app.action('input');
  assert.equal(inputOpen(h), true);
  assert.equal(glyph.classList.contains('is-hidden'), true);
  // Clicking the stage while the voice is still playing closes the box but keeps line 0 on screen.
  h.app.action('advance');
  assert.equal(inputOpen(h), false);
  assert.equal(h.app.player.currentIndex, 0);
  assert.equal(h.app.player.state, 'waiting_advance');
  assert.equal(glyph.classList.contains('is-hidden'), false, 'click-wait glyph returns with the line');
});

test('typing away keeps queued/future history, cancels voice/AUTO/SKIP and preserves IME draft', t => {
  const h = setup(t); h.start(); h.line(); h.line(1); h.audioEvent(); h.app.action('auto');
  h.app.action('input'); assert.equal(h.app.player.state, 'revealing', 'focus alone retains queue');
  const input = h.app.textbox.inputElement;
  input.value = '草稿'; input.dispatchEvent({ type: 'compositionstart' });
  assert.equal(h.app.player.state, 'input'); assert.equal(h.app.player.auto, false); assert.equal(h.app.player.skip, false);
  h.line(2); h.audioEvent(2); assert.equal(h.sessions[0].messages.length, 4); assert.equal(h.audio.played.length, 1);
  input.dispatchEvent({ type: 'keydown', key: 'Enter', keyCode: 229 }); assert.deepEqual(h.controller.sent, []);
  input.dispatchEvent({ type: 'compositionend' }); h.done();
  input.dispatchEvent({ type: 'keydown', key: 'Enter' }); assert.deepEqual(h.controller.sent, [], 'IME commit guard survives compositionend');
  input.dispatchEvent({ type: 'keyup', key: 'Enter' });
  input.dispatchEvent({ type: 'keydown', key: 'Enter' }); assert.deepEqual(h.controller.sent, ['草稿']);
});

test('live reduced motion finishes reveal and never re-announces/replays the line', t => {
  const h = setup(t); h.start(); h.line(); h.audioEvent();
  const live = h.app.stage.stage.querySelector('.adv-live-region'); const count = live.textWrites.length;
  h.clock.tick(30); h.motion(true);
  assert.equal(h.app.player.state, 'waiting_advance'); assert.equal(h.clock.timers.size, 0);
  assert.equal(live.textWrites.length, count); assert.equal(h.audio.played.length, 1);
  h.app.action('swap_languages'); assert.equal(live.textWrites.length, count);
  assert.equal(h.app.textbox.currentPrimaryText, 'こんにちは。'); h.motion(false);
});

test('swap_languages repaginates a multi-page target language in place without replaying voice', t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0 } });
  const stage = h.app.stage.stage;
  stage.querySelector('.adv-text-column').clientWidth = 17;
  stage.querySelector('.adv-subtitle-measurer').clientWidth = 10;
  const measurer = stage.querySelector('.adv-text-measurer');
  measurer.getBoundingClientRect = () => ({ width: measurer.textContent.length, height: 100 });
  const primary = stage.querySelector('.adv-primary-text');
  const sub = stage.querySelector('.adv-subtitle-text');
  h.start();
  h.line(0, { zh: '短中文第一句。第二句。', ja: 'とても長い日本語の文章です。分割が必要です。' });
  h.audioEvent(0);
  assert.equal(primary.textContent, '「短中文第一句。第二句。」');
  assert.equal(h.audio.played.length, 1);
  h.app.action('swap_languages');
  assert.equal(h.app.player.settings.primary, 'ja');
  assert.equal(h.app.player.page, 0);
  assert.equal(primary.textContent, '「とても長い日本語の文章です。」');
  assert.equal(sub.textContent, '「短中文第一句。」');
  assert.equal(h.audio.played.length, 1);
  h.app.action('advance');
  assert.equal(h.app.player.page, 1);
  assert.equal(primary.textContent, '「分割が必要です。」');
  assert.equal(sub.textContent, '「第二句。」');
});

test('swap_languages on the second page of a line keeps the player on that page', t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0 } });
  const stage = h.app.stage.stage;
  stage.querySelector('.adv-text-column').clientWidth = 17;
  for (const name of ['.adv-text-measurer', '.adv-subtitle-measurer']) {
    const el = stage.querySelector(name);
    el.getBoundingClientRect = () => ({ width: el.textContent.length, height: 100 });
  }
  const primary = stage.querySelector('.adv-primary-text');
  const sub = stage.querySelector('.adv-subtitle-text');
  h.start();
  // Both languages take two pages, but the Chinese one is shorter: its second
  // page starts before the point where the Japanese first page ends.
  h.line(0, { zh: '短中文的第一句话很长哦。第二句。', ja: 'とても長い日本語の文章です。分割が必要です。' });
  h.audioEvent(0);
  h.app.action('advance');
  assert.equal(h.app.player.page, 1);
  assert.equal(primary.textContent, '「第二句。」');
  h.app.action('swap_languages');
  assert.equal(h.app.player.page, 1, 'the Japanese line opens on its second page, not back on the first');
  assert.equal(primary.textContent, '「分割が必要です。」');
  assert.equal(sub.textContent, '「第二句。」');
  h.app.action('swap_languages');
  assert.equal(h.app.player.page, 1);
  assert.equal(primary.textContent, '「第二句。」');
  assert.equal(h.audio.played.length, 1);
});

function setupResize(t, options = {}) {
  const h = setup(t, options), stage = h.app.stage.stage, column = stage.querySelector('.adv-text-column');
  column.clientWidth = 100;
  for (const name of ['.adv-text-measurer', '.adv-subtitle-measurer']) {
    const el = stage.querySelector(name);
    el.getBoundingClientRect = () => ({ width: el.textContent.length, height: 100 });
  }
  return { h, column, primary: stage.querySelector('.adv-primary-text'), sub: stage.querySelector('.adv-subtitle-text') };
}
// The in-game column is 1154u and a 38u glyph with 1u spacing takes 39u (29 fit);
// a hidden window (display: none) measures 0 wide, as in a browser.
function realisticLayout(h) {
  const stage = h.app.stage.stage, root = stage.querySelector('.adv-textbox-root');
  const shown = () => !root.classList.contains('is-hidden');
  stage.querySelector('.adv-text-column').getBoundingClientRect = () => ({ width: shown() ? 1154 : 0, height: 0 });
  for (const [name, glyph] of [['.adv-text-measurer', 39], ['.adv-subtitle-measurer', 30.6]]) {
    const el = stage.querySelector(name);
    el.getBoundingClientRect = () => ({ width: shown() ? [...el.textContent].length * glyph : 0, height: 0 });
  }
  return stage.querySelector('.adv-primary-text');
}
const LONG_LINE = '今天放学以后我们一起去车站前面那家新开的甜品店吃草莓蛋糕吧听说味道很好而且不贵哦。';
for (const flow of ['resize', 'line_arrives', 'language']) {
  test(`hidden window then unhide (${flow}): the page still fits the text column`, t => {
    const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0, advSubtitleLanguage: 'none' } });
    const primary = realisticLayout(h);
    h.start();
    if (flow === 'line_arrives') {
      h.line(0, { zh: '嗯。', ja: '' }); h.app.action('advance'); assert.equal(h.app.player.state, 'waiting_line');
      h.app.action('hide'); h.line(1, { zh: LONG_LINE, ja: '' });
    } else {
      h.line(0, { zh: LONG_LINE, ja: 'うん。' }); h.app.action('hide');
      if (flow === 'resize') h.viewport.dispatchEvent({ type: 'resize' });
      else { h.sessions[0].settings.advSubtitleLanguage = 'ja'; h.voiceMode(false); }
    }
    h.app.action('hide');
    assert.equal(h.app.player.hidden, false);
    assert.ok([...primary.textContent].length * 39 <= 1154, `page runs past the column: ${primary.textContent}`);
  });
}
test('hidden window: opening and closing config panel without changing language keeps the page within the column', t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0, advSubtitleLanguage: 'none' } });
  const primary = realisticLayout(h);
  const stage = h.app.stage.stage;
  h.start();
  h.line(0, { zh: LONG_LINE, ja: 'うん。' });
  h.app.action('hide');
  stage.dispatchEvent({ type: 'keydown', key: 'F8' });
  stage.querySelector('.adv-config-btn-cancel').click();
  h.app.action('hide');
  assert.equal(h.app.player.hidden, false);
  assert.ok([...primary.textContent].length * 39 <= 1154, `page runs past the column after cancel: ${primary.textContent}`);

  // Previewing a language change, switching back, and saving must also keep the real width.
  h.app.action('hide');
  stage.dispatchEvent({ type: 'keydown', key: 'F8' });
  const sub = h.app.configPanel.controls.advSubtitleLanguage;
  sub.value = 'ja'; sub.dispatchEvent({ type: 'change' });
  sub.value = 'none'; sub.dispatchEvent({ type: 'change' });
  stage.querySelector('.adv-config-btn-save').click();
  h.app.action('hide');
  assert.equal(h.app.player.hidden, false);
  assert.ok([...primary.textContent].length * 39 <= 1154, `page runs past the column after preview-and-save: ${primary.textContent}`);
});
test('hidden window: changing subtitle language on a later page keeps the current page on unhide', t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0, advSubtitleLanguage: 'none' } });
  const primary = realisticLayout(h);
  const sub = h.app.stage.stage.querySelector('.adv-subtitle-text');
  h.start();
  h.line(0, { zh: LONG_LINE, ja: '今日はケーキを食べに行こう。美味しいらしいよ。' });
  h.app.action('advance');
  assert.equal(h.app.player.page, 1);
  h.app.action('hide');
  h.sessions[0].settings.advSubtitleLanguage = 'ja';
  h.voiceMode(false);
  h.app.action('hide');
  assert.equal(h.app.player.hidden, false);
  assert.equal(h.app.player.page, 1);
  assert.ok([...primary.textContent].length * 39 <= 1154, `page runs past the column: ${primary.textContent}`);
  assert.ok(sub.textContent.length > 0, 'subtitle should be rendered after unhide');
});
for (const flow of ['log', 'settings', 'log_to_settings']) {
  test(`resize under ${flow} reflows to normal pages once closed`, async t => {
    const { h, column, primary, sub } = setupResize(t);
    h.start(); h.line(0, { zh: '短中文第一句。第二句。', ja: '短い一番目。二番目。' }); h.audioEvent(0);
    h.clock.tick(60); assert.equal(h.app.player.state, 'revealing');
    if (flow === 'settings') h.overlay(true); else h.app.action('log');
    column.clientWidth = 10; h.viewport.dispatchEvent({ type: 'resize' });
    if (flow === 'log') h.app.action('close_overlay'); else if (flow === 'settings') h.overlay(false);
    else { h.app.action('close_overlay'); h.overlay(true); await microtasks(); h.overlay(false); }
    await microtasks();
    assert.equal(h.app.player.state, 'waiting_advance'); assert.equal(h.app.player.page, 0);
    assert.equal(primary.textContent, '「短中文第一句。」'); assert.equal(sub.textContent, '「短い一番目。」');
    h.app.action('advance'); h.clock.tick(200);
    assert.equal(h.app.player.page, 1); assert.equal(primary.textContent, '「第二句。」'); assert.equal(sub.textContent, '「二番目。」');
  });
}
test('resize under waiting_line or replay keeps the next line reveal and new page intact', async t => {
  const { h, column, primary } = setupResize(t, { voice: false });
  h.start(); h.line(0, { zh: '第一句。', ja: '一番目。' }); h.clock.tick(200); h.app.action('advance');
  h.app.action('log'); column.clientWidth = 10; h.viewport.dispatchEvent({ type: 'resize' });
  h.line(1, { zh: '短中文第一句。第二句。', ja: '短い一番目。二番目。' }); h.app.action('close_overlay'); await microtasks();
  assert.equal(h.app.player.currentIndex, 1); assert.equal(h.app.player.state, 'revealing');
  h.clock.tick(300); assert.equal(primary.textContent, '「短中文第一句。」');
  const r = setupResize(t); r.h.start('turn_replay');
  r.h.line(0, { zh: '短中文第一句。第二句。', ja: '短い一番目。二番目。' }); r.h.line(1, { zh: '下一句。', ja: '次です。' });
  r.h.audioEvent(0); r.h.audioEvent(1); r.h.done(); r.h.clock.tick(400); r.h.app.action('replay_voice');
  r.column.clientWidth = 10; r.h.viewport.dispatchEvent({ type: 'resize' }); r.h.app.action('advance'); await microtasks();
  assert.equal(r.h.app.player.currentIndex, 0); assert.equal(r.h.app.player.page, 1); assert.equal(r.h.app.player.state, 'revealing');
  r.h.clock.tick(200); assert.equal(r.primary.textContent, '「第二句。」'); assert.equal(r.sub.textContent, '「二番目。」');
});

test('stale sprite decode after character/session switch cannot repaint stage or crop', async t => {
  const h = setup(t, { art: true }); await microtasks(); h.start(); h.line();
  const old = h.loads.slice(-2); assert.equal(old.length, 2);
  const loadCount = h.loads.length;
  h.switchCharacter(2); await microtasks();
  for (const load of old) load.resolve(); await microtasks(); h.flush();
  assert.equal(h.app.sprite.getLastCommitted(), null);
  const latest = h.loads.slice(loadCount); latest.forEach(load => load.resolve()); await microtasks(); h.flush();
  assert.equal(h.app.sprite.getLastCommitted().faceUrl, '/art.png');
  const displayed = h.app.sprite.getLastCommitted(); assert.equal(displayed.state.outfit, 'uniform');
  h.switchSession(1); await microtasks(); old.forEach(load => load.resolve()); await microtasks(); h.flush();
  assert.equal(h.app.sprite.getLastCommitted(), null);
});

test('unmount cancels timers, rAF, image loads, subscriptions and every owned listener/node', async t => {
  const h = setup(t, { art: true }); await microtasks(); h.start(); h.line(); h.audioEvent();
  const nodes = [h.app.stage.shell, ...h.app.stage.shell.querySelectorAll('div, button, textarea, nav')];
  h.app.action('sessions'); assert.equal(h.dom.sidebar.parentNode.className, 'adv-drawer adv-drawer-sessions');
  h.app.unmount(); h.app.unmount(); h.loads.forEach(load => load.resolve()); await microtasks(); h.flush();
  assert.equal(h.dom.root.children.length, 0); assert.equal(h.dom.sidebar.parentNode, h.doc.body);
  assert.equal(h.clock.timers.size, 0); assert.equal(h.frames.size, 0); assert.equal(h.mediaListeners.size, 0);
  assert.ok([...h.listeners.values()].every(set => set.size === 0)); assert.deepEqual(h.subscriptions(), [null, null]);
  assert.ok(nodes.every(node => [...node.listeners.values()].every(set => set.size === 0)));
  assert.ok([...h.viewport.listeners.values()].every(set => set.size === 0));
});

test('voice off uses typewriter and count-based AUTO with no audio terminal or artwork', t => {
  const h = setup(t, { voice: false }); h.start(); h.line(); h.line(1); h.done();
  assert.equal(h.app.player.state, 'revealing', 'voice off never waits for synthesis');
  // Five graphemes; decorative quotation marks are excluded: 1500 + 5 * 45.
  h.clock.tick(180); h.app.action('auto'); h.clock.tick(1724); assert.equal(h.app.player.currentIndex, 0);
  h.clock.tick(1); assert.equal(h.app.player.currentIndex, 1); assert.equal(h.audio.played.length, 0);
  assert.equal(h.app.sprite.getLastCommitted(), null);
});

test('LOG hides lines the stage has not shown until the turn stops being presented', t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } });
  h.start();
  const lines = [0, 1, 2].map(index => ({ index, zh: `第${index}句`, ja: '', emotion: 'gentle', act: {} }));
  h.sessions[0].messages.push({ id: 'turn_0', role: 'assistant', ts: Date.now(), lines });
  for (const line of lines) h.emit('line', { messageId: 'turn_0', line });

  const logTexts = () => [...h.app.backlog.element.querySelectorAll('.adv-log-entry')]
    .map(el => [el.classList.contains('is-assistant'), el.querySelector('.adv-log-primary').textContent]);

  h.app.action('log');
  assert.equal(h.app.player.state, 'suspended');
  assert.deepEqual(logTexts(), [[false, '问题'], [true, '第0句']], 'Queued lines stay out of LOG until the stage shows them');

  h.app.action('close_overlay');
  h.app.action('advance'); h.app.action('advance'); h.app.action('advance');
  h.done();
  assert.equal(h.app.player.state, 'input');

  h.app.action('log');
  assert.deepEqual(logTexts(), [[false, '问题'], [true, '第0句'], [true, '第1句'], [true, '第2句']],
    'A turn that stopped being presented lists every line');
  h.app.action('close_overlay');
});

test('LOG still hides unshown lines after the finished reply is stored under a new id', t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } });
  h.start('m_stream_1');
  const lines = [0, 1, 2].map(index => ({ index, zh: `第${index}句`, ja: '', emotion: 'gentle', act: {} }));
  for (const line of lines) h.emit('line', { messageId: 'm_stream_1', line });
  // conversation.js stores the finished reply under a fresh id, not the stream id.
  const stored = { id: 'm_final_1', role: 'assistant', ts: Date.now(), lines };
  h.sessions[0].messages.push(stored);
  h.controller.busy = false;
  h.emit('done', { originId: h.sessions[0].id, message: stored });

  h.app.action('log');
  const texts = [...h.app.backlog.element.querySelectorAll('.adv-log-entry.is-assistant')]
    .map(el => el.querySelector('.adv-log-primary').textContent);
  assert.deepEqual(texts, ['第0句'], 'The stored copy of the presented turn is filtered too');
  h.app.action('close_overlay');
});

test('drawers and settings suspend playback, restore draft/focus, and recovery delegates retry', t => {
  const h = setup(t); h.start(); h.line(); h.audioEvent(); h.app.action('input');
  const input = h.app.textbox.inputElement; input.value = '保留'; input.dispatchEvent({ type: 'input' });
  h.app.action('log'); assert.equal(h.app.player.state, 'suspended');
  h.app.stage.stage.dispatchEvent({ type: 'keydown', key: 'Escape' }); assert.equal(h.app.textbox.draft, '保留');
  assert.equal(h.doc.activeElement, input); h.app.action('sessions');
  assert.equal(h.dom.sidebar.parentNode.className, 'adv-drawer adv-drawer-sessions'); h.app.action('close_overlay');
  h.overlay(true); h.clock.tick(9999); assert.equal(h.app.player.state, 'suspended'); h.overlay(false);
  h.start('retryable'); h.done('error'); const actions = h.app.stage.stage.querySelector('.adv-error-actions').children;
  assert.equal(actions[0].textContent, '重新发送'); actions[0].click(); actions[1].click();
  assert.equal(h.controller.retried[0].recording, 'keep'); assert.equal(h.calls.settings, 1);
  h.app.action('model_status'); assert.equal(h.calls.models, 1);
});

test('an interrupted previous voice promise cannot clear the next line VOICE indicator', async t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0 } }); h.start(); h.line(); h.line(1); h.audioEvent();
  h.audioEvent(1); h.app.action('advance'); await microtasks();
  assert.equal(h.audio.played.length, 2);
  assert.equal(h.app.stage.stage.querySelector('.adv-voice-display').classList.contains('is-hidden'), false);
  h.endVoice('ended'); await microtasks();
  assert.equal(h.app.stage.stage.querySelector('.adv-voice-display').classList.contains('is-hidden'), true);
});

test('an interrupted previous voice cannot stop the next line lip sync; the setting stops it at once', async t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0 } });
  let samples = 0;
  h.audio.getRms = () => { samples++; return 0.05; };
  const sampled = () => { const before = samples; h.clock.tick(200); return samples > before; };
  h.start(); h.line(); h.line(1); h.audioEvent();
  h.audioEvent(1); h.app.action('advance'); await microtasks();
  assert.equal(h.audio.played.length, 2);
  assert.equal(sampled(), true, 'the late end of line 0 leaves line 1 sampling');
  h.sessions[0].settings.advLipSync = false; h.subscriptions()[0]();
  assert.equal(sampled(), false, 'turning lip sync off stops sampling at once');
  h.sessions[0].settings.advLipSync = true; h.subscriptions()[0]();
  assert.equal(sampled(), true);
  h.motion(true);
  assert.equal(sampled(), false, 'reduced motion stops sampling at once');
  h.motion(false);
  assert.equal(sampled(), true, 'and it resumes when reduced motion turns off');
  h.endVoice('ended'); await microtasks();
  assert.equal(sampled(), false, 'the end of the line stops sampling');
});

test('live art refresh retains decoded art through replacement failure without a retry loop', async t => {
  let requests = 0;
  const h = setup(t, { loadPortrait: async () => portrait(++requests === 1 ? '/old.png?exp=10000' : '/replacement.png') });
  await microtasks(); h.loads.forEach(load => load.resolve()); await microtasks(); h.flush();
  assert.equal(h.app.sprite.getLastCommitted().faceUrl, '/old.png?exp=10000');
  h.clock.tick(1000); await microtasks();
  assert.equal(h.app.sprite.getLastCommitted().faceUrl, '/old.png?exp=10000', 'refresh must retain decoded buffers');
  h.loads.filter(load => load.url === '/replacement.png').forEach(load => load.reject(new Error('decode')));
  await microtasks();
  const retryLoads = h.loads.filter(load => load.url === '/replacement.png');
  retryLoads.forEach(load => load.reject(new Error('decode'))); await microtasks();
  assert.equal(requests, 3, 'one proactive refresh and one recovery request');
  assert.equal(h.app.sprite.getLastCommitted().faceUrl, '/old.png?exp=10000');
});

const multiFacePortrait = (prefix, query) => ({
  enabled: true, defaultCostume: 'uniform',
  costumes: [{ id: 'uniform', faceRect: { x: 0, y: 0, width: 400, height: 450 }, headAnchor: { x: 200, y: 0 } }],
  sprites: {
    uniform: {
      smile: { file: `${prefix}-smile.png?${query}`, width: 800, height: 1600 },
      happy: { file: `${prefix}-happy.png?${query}`, width: 800, height: 1600 },
      shy: { file: `${prefix}-shy.png?${query}`, width: 800, height: 1600 },
    },
  },
  faces: { smile: { primary: 'gentle' }, happy: { primary: 'happy' }, shy: { primary: 'shy' } },
  expressionSets: { gentle: [{ id: 'smile' }], happy: [{ id: 'happy' }], shy: [{ id: 'shy' }] },
});

function expiringArt(t) {
  // The renewal timer does not run while the PC sleeps, so each morning the next expression's image is refused.
  const requests = [];
  let night = 0, lastEmotion = 'gentle';
  const nextEmotion = () => (lastEmotion = lastEmotion === 'gentle' ? 'happy' : 'gentle');
  const h = setup(t, { settings: { advTextIntervalMs: 0 }, loadPortrait: async (id, { refresh } = {}) => {
    requests.push(refresh ? 'refresh' : 'load');
    return multiFacePortrait('/art', `exp=${2000000000 + night}&sig=s${night}`);
  } });
  const pump = async () => { for (let i = 0; i < 4; i++) { await microtasks(); h.flush(); } };
  const settle = async ok => { for (const load of h.loads.splice(0)) ok ? load.resolve() : load.reject(new Error('403')); await pump(); };
  const status = h.app.stage.stage.querySelector('.adv-art-status');
  const morning = async (n, refreshOk = true) => {
    night = n; h.start(`t${n}`); h.line(0, { emotion: nextEmotion() }); h.audioEvent(0, 'ready', `t${n}`);
    await settle(false); await settle(refreshOk);
    h.done(); h.app.action('advance');
  };
  const setNight = n => { night = n; };
  return { h, requests, pump, settle, status, morning, setNight };
}

test('expired portrait art renews itself again on the second morning', async t => {
  const { requests, pump, settle, status, morning } = expiringArt(t);
  await pump(); await settle(true);
  await morning(1);
  assert.deepEqual(requests, ['load', 'refresh']);
  assert.equal(status.hidden, true);
  await morning(2);
  assert.deepEqual(requests, ['load', 'refresh', 'refresh'], 'the second expiry is renewed too');
  assert.equal(status.hidden, true, 'no retry prompt on the second morning');
});

test('a renewal whose first paint is superseded by the next line still renews on a later expiry', async t => {
  const { h, requests, pump, settle, status, morning, setNight } = expiringArt(t);
  await pump(); await settle(true);
  // Morning 1: line 0 fails and triggers a renewal, then line 1 supersedes its apply before decode finishes.
  setNight(1);
  h.start('t1'); h.line(0, { emotion: 'happy' }); h.audioEvent(0, 'ready', 't1');
  h.line(1, { emotion: 'shy' }); h.audioEvent(1, 'ready', 't1');
  await settle(false);
  assert.deepEqual(requests, ['load', 'refresh']);
  // Advance to line 1 before the renewal's own sprite.apply resolves, making that apply stale.
  h.app.action('advance');
  await settle(true);
  assert.match(h.app.sprite.getLastCommitted().faceUrl, /sig=s1/);
  h.done(); h.app.action('advance');
  assert.equal(status.hidden, true);
  // Morning 2: renewed art was shown on line 1, so the next expiry must still renew automatically.
  await morning(2);
  assert.deepEqual(requests, ['load', 'refresh', 'refresh'], 'second expiry still renews after superseded apply');
  assert.equal(status.hidden, true);
});

test('a paint from the old manifest while renewal is in flight does not clear the loop guard', async t => {
  let requests = 0, releaseRefresh;
  const h = setup(t, { settings: { advTextIntervalMs: 0 }, loadPortrait: async (id, { refresh } = {}) => {
    requests++;
    if (!refresh) return multiFacePortrait('/old', 'exp=2000000000');
    return new Promise(resolve => { releaseRefresh = () => resolve(multiFacePortrait('/bad', 'exp=2000000001')); });
  } });
  const pump = async () => { for (let i = 0; i < 4; i++) { await microtasks(); h.flush(); } };
  const settle = async ok => { for (const load of h.loads.splice(0)) ok ? load.resolve() : load.reject(new Error('403')); await pump(); };
  await pump(); await settle(true);
  // Line 0 fails and starts a renewal that is still awaiting the manifest.
  h.start('t1'); h.line(0, { emotion: 'happy' }); h.audioEvent(0, 'ready', 't1');
  h.line(1, { emotion: 'shy' }); h.audioEvent(1, 'ready', 't1');
  await settle(false);
  assert.equal(requests, 2);
  // Line 1 paints cleanly from the still-installed old manifest before the renewal arrives.
  h.app.action('advance');
  await settle(true);
  // Renewal arrives with broken art; failing it must still stop without triggering another refresh.
  releaseRefresh(); await pump();
  await settle(false);
  assert.equal(requests, 2, 'in-flight old-manifest paint must not reset refreshAttempted');
  assert.equal(h.app.stage.stage.querySelector('.adv-art-status').hidden, false);
});

test('a renewal whose new art also fails stops after one try, even after an earlier renewal worked', async t => {
  const { requests, pump, settle, status, morning } = expiringArt(t);
  await pump(); await settle(true);
  await morning(1);
  await morning(2, false);
  assert.deepEqual(requests, ['load', 'refresh', 'refresh']);
  assert.equal(status.hidden, false);
  assert.equal(status.textContent, '立绘暂时无法显示，点击重试');
  await settle(false);
  assert.deepEqual(requests, ['load', 'refresh', 'refresh'], 'no refresh loop');
});

test('a chat with no character yet points the stage button to 角色与会话 instead of a missing portrait', async t => {
  let requests = 0;
  const h = setup(t, { character: { id: null, name: '角色' }, loadPortrait: async () => { requests++; return null; } });
  await microtasks();
  const status = h.app.stage.stage.querySelector('.adv-art-status');
  assert.equal(status.hidden, false);
  assert.doesNotMatch(status.textContent, /此角色暂无立绘/);
  assert.match(status.textContent, /选/);
  status.click(); await microtasks();
  assert.equal(h.calls.settings, 1, 'the button opens 角色与会话');
  assert.equal(requests, 0);
});

test('a character without a portrait keeps its notice and the button reloads the portrait', async t => {
  let requests = 0;
  const h = setup(t, { loadPortrait: async () => { requests++; return null; } });
  await microtasks();
  const status = h.app.stage.stage.querySelector('.adv-art-status');
  assert.equal(status.hidden, false); assert.equal(status.textContent, '此角色暂无立绘');
  status.click(); await microtasks();
  assert.equal(requests, 2); assert.equal(h.calls.settings, 0);
  assert.equal(status.textContent, '此角色暂无立绘');
});

test('missing primary falls back to the available text for typewriter and AUTO without duplication', t => {
  const h = setup(t, { voice: false }); h.start(); h.line(0, { zh: '', ja: '日本語。' });
  assert.equal(h.app.player.state, 'revealing'); h.clock.tick(120);
  assert.equal(h.app.textbox.currentPrimaryText, '日本語。'); assert.equal(h.app.textbox.currentSubText, '');
  h.app.action('auto'); h.clock.tick(1679); assert.equal(h.app.player.state, 'waiting_advance');
  h.done(); h.clock.tick(1); assert.equal(h.app.player.state, 'input'); assert.equal(h.app.player.auto, false);
});

test('hidden window does not activate incoming lines, and stops an active SKIP timer', t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } }); h.start(); h.app.action('hide'); h.line();
  assert.equal(h.app.player.currentIndex, null); h.app.action('unhide'); assert.equal(h.app.player.currentIndex, 0);
  h.line(1); h.app.action('skip'); h.app.action('hide'); h.clock.tick(1000);
  assert.equal(h.app.player.currentIndex, 0); assert.equal(h.app.player.skip, false);
});

test('live region announces once per active line, ignores relayout, and clears across session switches', t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0 } }); h.start();
  const live = h.app.stage.stage.querySelector('.adv-live-region'); const before = live.textWrites.length;
  h.line(0, { zh: '电车已经开走了。' }); h.audioEvent(0); h.line(1, { zh: '我们等下一班吧。' });
  assert.equal(live.textContent, '测试角色：电车已经开走了。');
  assert.equal(live.textWrites.length, before + 1);
  h.viewport.dispatchEvent({ type: 'resize' }); assert.equal(live.textWrites.length, before + 1);
  assert.equal(h.audio.played.length, 1);
  const beforeAdvance = live.textWrites.length;
  h.app.action('advance');
  assert.equal(live.textContent, '测试角色：我们等下一班吧。');
  assert.deepEqual(live.textWrites.slice(beforeAdvance), ['测试角色：我们等下一班吧。']);
  h.app.update(); h.viewport.dispatchEvent({ type: 'resize' });
  assert.equal(live.textContent, '测试角色：我们等下一班吧。');
  assert.equal(live.textWrites.length, beforeAdvance + 1);
  h.switchSession(1); assert.equal(live.textContent, '');
  h.switchSession(0); assert.equal(live.textContent, '', 'returning to a session does not restore an old announcement');
});

test('mic, model and configuration controls are reachable without advancing the dialogue', t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } }); h.start(); h.line(); h.line(1);
  const inputButton = h.app.stage.stage.querySelector('.adv-app-tools').children[1]; inputButton.click();
  assert.equal(h.app.player.currentIndex, 0); assert.equal(h.app.player.state, 'waiting_advance');
  h.app.textbox.micButton.click(); assert.equal(h.calls.mic, 1); assert.equal(h.app.player.state, 'input');
  h.app.stage.stage.querySelector('.adv-qm-status').click(); assert.equal(h.calls.models, 1);
  h.app.stage.stage.querySelector('.adv-qm-btn-config').click(); assert.equal(h.app.configPanel.isOpen, true);
});

test('closing overlays restores the same stage/crop revision without replaying or announcing', async t => {
  const h = setup(t, { art: true, settings: { advTextIntervalMs: 0 } });
  await microtasks(); h.start(); h.line(); h.audioEvent();
  h.loads.forEach(load => load.resolve()); await microtasks(); h.flush();
  const before = h.app.sprite.getLastCommitted();
  const live = h.app.stage.stage.querySelector('.adv-live-region'), announcements = live.textWrites.length;
  for (const overlay of ['log', 'settings']) {
    if (overlay === 'log') { h.app.action('log'); h.app.action('close_overlay'); }
    else { h.overlay(true); h.overlay(false); }
    h.loads.forEach(load => load.resolve()); await microtasks(); h.flush();
    assert.equal(h.app.sprite.getLastCommitted().faceUrl, before.faceUrl);
    assert.equal(h.app.sprite.getLastCommitted().state.face, before.state.face);
    const visibleCrop = h.app.textbox.faceSlot.children.filter(el => el.classList.contains('is-visible'));
    assert.equal(visibleCrop.length, 1); assert.equal(visibleCrop[0].src, before.faceUrl);
    assert.equal(live.textWrites.length, announcements); assert.equal(h.audio.played.length, 1);
  }
});

test('session drafts stay in memory by id in the ADV textbox', t => {
  const h = setup(t);
  h.app.textbox.setDraft('A 草稿'); h.switchSession(1);
  assert.equal(h.app.textbox.draft, '');
  h.app.textbox.setDraft('B 草稿'); h.switchSession(0);
  assert.equal(h.app.textbox.draft, 'A 草稿');
  h.switchSession(1); assert.equal(h.app.textbox.draft, 'B 草稿');
  h.app.unmount();
});

for (const trigger of ['click', 'Enter']) test(`hidden queued line survives done and restores on ${trigger} even in input context`, t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } });
  h.start(); h.app.action('hide'); h.line(); h.done();
  assert.equal(h.app.player.currentIndex, null);
  if (trigger === 'click') h.app.stage.stage.click();
  else h.app.stage.stage.dispatchEvent({ type: 'keydown', key: trigger });
  assert.equal(h.app.player.hidden, false); assert.equal(h.app.player.currentIndex, 0);
  assert.equal(h.app.player.state, 'waiting_advance');
  h.app.action('advance'); assert.equal(h.app.player.state, 'input');
});

for (const overlay of ['log', 'dialog']) test(`replay completion retains ${overlay} pause ownership`, async t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0, advAutoBaseMs: 0, advAutoPerCharMs: 0 } });
  h.start(); h.line(); h.line(1); h.audioEvent(); h.done();
  h.voiceMode(true);
  h.app.action('auto'); h.app.action('replay_voice');
  assert.equal(h.audio.played.length, 1);
  if (overlay === 'log') h.app.action('log');
  else if (overlay === 'dialog') h.overlay(true);
  else h.app.action('hide');
  h.endVoice('ended'); await microtasks(); h.clock.tick(5000);
  assert.equal(h.app.player.currentIndex, 0);
  assert.equal(h.app.player.state, 'suspended');
  if (overlay === 'log') h.app.action('close_overlay');
  else if (overlay === 'dialog') h.overlay(false);
  else h.app.action('unhide');
  h.clock.tick(1200); assert.equal(h.app.player.currentIndex, 1);
});

test('stale replay cannot resume a different turn behind a dialog', async t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } });
  h.start(); h.line(); h.audioEvent(); h.done(); h.voiceMode(true); h.app.action('replay_voice');
  assert.equal(h.audio.played.length, 1);
  h.start('new'); h.line(); h.line(1); h.overlay(true);
  h.endVoice('ended'); await microtasks();
  assert.equal(h.app.player.state, 'suspended');
});

test('stage replay stops and advances on stage click, Space, or SKIP', async t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0 } });
  const stage = h.app.stage.stage;
  const replayBtn = stage.querySelector('.adv-qm-btn-voice');
  const skipBtn = stage.querySelector('.adv-qm-btn-skip');
  const voiceDisplay = stage.querySelector('.adv-voice-display');

  h.start();
  h.line(0, { zh: '第一句。' });
  h.line(1, { zh: '第二句。' });
  h.line(2, { zh: '第三句。' });
  h.audioEvent(0);
  h.audioEvent(1);
  h.audioEvent(2);
  h.done();
  h.endVoice('ended');
  await microtasks();
  assert.equal(h.app.player.currentIndex, 0);
  assert.equal(h.app.player.state, 'waiting_advance');

  // Stage click during replay stops replay and advances to line 1
  replayBtn.click();
  assert.equal(h.audio.played.length, 2);
  assert.equal(h.app.player.state, 'suspended');
  assert.equal(voiceDisplay.classList.contains('is-hidden'), false);
  stage.click();
  assert.equal(h.audio.stopped.length, 1);
  assert.equal(h.app.player.currentIndex, 1);
  assert.equal(h.app.player.state, 'waiting_advance');
  h.endVoice('ended');
  await microtasks();

  // Space during replay stops replay and advances to line 2
  replayBtn.click();
  assert.equal(h.app.player.state, 'suspended');
  const stoppedBeforeSpace = h.audio.stopped.length;
  stage.dispatchEvent({ type: 'keydown', key: ' ' });
  assert.equal(h.audio.stopped.length, stoppedBeforeSpace + 1);
  assert.equal(h.app.player.currentIndex, 2);
  h.endVoice('ended');
  await microtasks();

  // SKIP during replay stops replay and fast-forwards out of the turn
  replayBtn.click();
  assert.equal(h.app.player.state, 'suspended');
  const stoppedBeforeSkip = h.audio.stopped.length;
  skipBtn.click();
  assert.equal(h.audio.stopped.length, stoppedBeforeSkip + 1);
  assert.equal(h.app.player.skip, true);
  h.clock.tick(80);
  assert.equal(h.app.player.state, 'input');
});

for (const via of ['重播 button', 'F9']) {
  test(`${via} replays a heard line while later lines are still being voiced`, async t => {
    const h = setup(t, { settings: { advTextIntervalMs: 0 } });
    const stage = h.app.stage.stage;
    h.start(); h.line(0); h.audioEvent(0); h.line(1);
    h.endVoice('ended'); await microtasks();
    assert.equal(h.controller.busy, true, 'the reply is still streaming');
    assert.equal(h.app.player.state, 'waiting_advance');
    if (via === 'F9') stage.dispatchEvent({ type: 'keydown', key: 'F9' });
    else stage.querySelector('.adv-qm-btn-voice').click();
    assert.equal(h.audio.played.length, 2);
    assert.equal(h.audio.played[1].index, 0);
    assert.equal(h.app.player.state, 'suspended');
  });
}

test('a replay while the reply streams lets later lines and the end of the reply play on', async t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0 } });
  h.start(); h.line(0); h.audioEvent(0); h.line(1);
  h.endVoice('ended'); await microtasks();
  h.app.action('replay_voice');
  assert.equal(h.audio.played.length, 2);
  h.audioEvent(1); h.line(2); h.audioEvent(2); h.done();
  assert.equal(h.app.player.state, 'suspended');
  assert.equal(h.audio.played.length, 2, 'later voices wait for the replay');
  h.endVoice('ended'); await microtasks();
  assert.equal(h.app.player.state, 'waiting_advance');
  assert.equal(h.app.player.currentIndex, 0);
  for (const index of [1, 2]) {
    h.app.action('advance');
    assert.equal(h.app.player.currentIndex, index);
    assert.equal(h.audio.played.at(-1).index, index);
    h.endVoice('ended'); await microtasks();
  }
  h.app.action('advance');
  assert.equal(h.app.player.state, 'input');
});

test('replay does nothing while the stream still owes the line its voice or the next line', async t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0 } });
  h.start(); const first = h.line(0);
  h.app.action('advance');
  // Part of the voice has arrived; the line's own voice result has not.
  first.audio = { status: 'pending', chunks: [{ index: 0, line: 0, audio_url: '/audio/0.wav' }] };
  const state = h.app.player.state;
  h.app.action('replay_voice');
  assert.equal(h.audio.played.length, 0);
  assert.equal(h.app.player.state, state);
  h.audioEvent(0);
  assert.equal(h.audio.played.length, 1, 'the late voice still plays');
  h.endVoice('ended'); await microtasks();
  h.app.action('advance');
  assert.equal(h.app.player.state, 'waiting_line');
  h.app.action('replay_voice');
  assert.equal(h.audio.played.length, 1, 'no replay over the wait for the next line');
  h.line(1);
  assert.equal(h.app.player.currentIndex, 1);
});

test('replay does nothing while the line is still waiting for its voice to start', async t => {
  const h = setup(t, { startNotification: true, settings: { advTextIntervalMs: 0 } });
  h.start(); h.line(0); h.audioEvent(0);
  assert.equal(h.app.player.state, 'waiting_audio');
  assert.equal(h.audio.played.length, 1);
  h.app.action('replay_voice');
  assert.equal(h.audio.played.length, 1, 'no replay before first playback starts');
  assert.equal(h.audio.stopped.length, 0);
  assert.equal(h.app.player.state, 'waiting_audio');
  h.audio.played[0].opts.onStart();
  assert.equal(h.app.player.state, 'waiting_advance');
  h.endVoice('ended'); await microtasks();
  h.app.action('replay_voice');
  assert.equal(h.audio.played.length, 2, 'replay works once the line is on screen');
  assert.equal(h.app.player.state, 'suspended');
});

test('stream error or cancel during a mid-stream replay stops the replay and leaves error actions working', async t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0 } });
  const stage = h.app.stage.stage;
  h.start(); h.line(0); h.audioEvent(0); h.line(1);
  h.endVoice('ended'); await microtasks();
  h.app.action('replay_voice');
  assert.equal(h.audio.played.length, 2);
  assert.equal(h.app.player.state, 'suspended');
  h.done('error');
  assert.equal(h.audio.stopped.length, 1, 'error stops the active replay');
  assert.equal(h.app.player.state, 'error');
  assert.equal(stage.querySelector('.adv-qm-btn-voice').disabled, true);
  const dismissBtn = [...stage.querySelectorAll('.adv-error-btn')].find(btn => btn.textContent === '继续');
  assert.ok(dismissBtn);
  dismissBtn.click();
  assert.equal(h.app.player.state, 'input');

  h.start('turn_1'); h.line(0); h.audioEvent(0); h.line(1);
  h.endVoice('ended'); await microtasks();
  h.app.action('replay_voice');
  const stoppedBeforeCancel = h.audio.stopped.length;
  h.done('cancelled');
  assert.equal(h.audio.stopped.length, stoppedBeforeCancel + 1, 'cancel stops the active replay');
  assert.equal(h.app.player.state, 'input');
});

test('new line 0 replacing a draft stops an active replay of the draft and shows the official line', async t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0 } });
  h.start(); h.line(0, { zh: '草稿句。' }); h.audioEvent(0);
  h.endVoice('ended'); await microtasks();
  h.app.action('replay_voice');
  assert.equal(h.audio.played.length, 2);
  assert.equal(h.app.player.state, 'suspended');
  h.line(0, { zh: '正式第一句。' });
  assert.equal(h.audio.stopped.length, 1, 'draft replacement stops the draft replay');
  assert.equal(h.app.player.state, 'waiting_audio');
  h.audioEvent(0);
  assert.equal(h.app.player.state, 'waiting_advance');
  assert.equal(h.app.stage.stage.querySelector('.adv-primary-text').textContent, '「正式第一句。」');
});

test('stage replay lets AUTO toggle without cutting off replay and resumes naturally when replay ends', async t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0, advAutoBaseMs: 0, advAutoPerCharMs: 0 } });
  const stage = h.app.stage.stage;
  const replayBtn = stage.querySelector('.adv-qm-btn-voice');
  const autoBtn = stage.querySelector('.adv-qm-btn-auto');
  const voiceDisplay = stage.querySelector('.adv-voice-display');
  const glyph = stage.querySelector('.adv-click-glyph');

  h.start();
  h.line(0, { zh: '第一句。' });
  h.line(1, { zh: '第二句。' });
  h.audioEvent(0);
  h.audioEvent(1);
  h.done();
  h.endVoice('ended');
  await microtasks();

  // Natural completion with AUTO toggled ON mid-replay
  replayBtn.click();
  assert.equal(h.app.player.state, 'suspended');
  autoBtn.click();
  assert.equal(h.app.player.auto, true);
  assert.equal(autoBtn.getAttribute('aria-pressed'), 'true');
  assert.equal(h.audio.stopped.length, 0, 'toggling AUTO keeps replay voice playing');
  h.clock.tick(5000);
  assert.equal(h.app.player.currentIndex, 0, 'AUTO waits until replay finishes');

  h.endVoice('ended');
  await microtasks();
  assert.equal(h.app.player.state, 'waiting_advance');
  assert.equal(voiceDisplay.classList.contains('is-hidden'), true);
  assert.equal(glyph.classList.contains('is-hidden'), false);
  assert.equal(h.app.player.currentIndex, 0);
  h.clock.tick(1200);
  assert.equal(h.app.player.currentIndex, 1);

  // Natural completion with AUTO toggled OFF mid-replay stays on the same line
  h.endVoice('ended');
  await microtasks();
  replayBtn.click();
  autoBtn.click();
  assert.equal(h.app.player.auto, false);
  assert.equal(autoBtn.getAttribute('aria-pressed'), 'false');
  h.endVoice('ended');
  await microtasks();
  assert.equal(h.app.player.state, 'waiting_advance');
  assert.equal(h.app.player.currentIndex, 1);
  h.clock.tick(5000);
  assert.equal(h.app.player.currentIndex, 1);
});

test('opening panels or overlays during stage replay stops replay and closing does not resume it', async t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0 } });
  const stage = h.app.stage.stage;
  const replayBtn = stage.querySelector('.adv-qm-btn-voice');
  const voiceDisplay = stage.querySelector('.adv-voice-display');
  const toolButton = name => stage.querySelector('.adv-app-tools').children.find(btn => btn.dataset.action === name);

  h.start();
  h.line(0, { zh: '第一句。' });
  h.line(1, { zh: '第二句。' });
  h.audioEvent(0);
  h.done();
  h.endVoice('ended');
  await microtasks();

  const cases = [
    ['config', () => stage.querySelector('.adv-qm-btn-config').click(), () => stage.querySelector('.adv-config-btn-close').click()],
    ['background', () => stage.querySelector('.adv-qm-btn-background').click(), () => stage.querySelector('.adv-bg-close').click()],
    ['log', () => stage.querySelector('.adv-qm-btn-log').click(), () => stage.querySelector('.adv-log-close-btn').click()],
    ['dialog', () => h.overlay(true), () => h.overlay(false)],
    ['sessions', () => toolButton('sessions').click(), () => stage.dispatchEvent({ type: 'keydown', key: 'Escape' })],
  ];

  for (const [label, openPanel, closePanel] of cases) {
    replayBtn.click();
    const playedCount = h.audio.played.length;
    const stoppedBefore = h.audio.stopped.length;
    assert.equal(voiceDisplay.classList.contains('is-hidden'), false, `${label}: replay voice indicator active`);

    openPanel();
    assert.equal(h.audio.stopped.length, stoppedBefore + 1, `${label}: opening stops replay audio`);
    assert.equal(voiceDisplay.classList.contains('is-hidden'), true, `${label}: opening clears voice indicator`);
    assert.equal(h.app.player.state, 'suspended', `${label}: stage remains suspended while open`);

    closePanel();
    assert.equal(h.app.player.state, 'waiting_advance', `${label}: closing restores waiting_advance immediately`);
    assert.equal(h.app.player.currentIndex, 0, `${label}: closing stays on the same line`);
    assert.equal(h.audio.played.length, playedCount, `${label}: closing does not restart replay`);
  }
});

test('closing the settings window over the background panel keeps the stage paused until the panel closes', async t => {
  const h = setup(t, { voice: false });
  h.start();
  h.line(0, { zh: '第一句。' }); h.line(1, { zh: '第二句。' }); h.line(2, { zh: '第三句。' });
  h.clock.tick(1000);
  h.app.action('auto');
  h.app.action('background');
  await microtasks();
  assert.equal(h.app.bgPanel.isOpen, true);
  // A toast action above the stage opens the settings window, then the player closes it.
  h.overlay(true);
  h.overlay(false);
  assert.equal(h.app.bgPanel.isOpen, true);
  assert.equal(h.app.player.state, 'suspended');
  const index = h.app.player.currentIndex;
  h.clock.tick(10000);
  assert.equal(h.app.player.state, 'suspended');
  assert.equal(h.app.player.currentIndex, index, 'AUTO does not run lines behind the open background panel');

  h.app.stage.stage.querySelector('.adv-bg-close').click();
  assert.equal(h.app.bgPanel.isOpen, false);
  assert.notEqual(h.app.player.state, 'suspended');
  h.clock.tick(10000);
  assert.ok(h.app.player.currentIndex > index, 'AUTO goes on once the panel closes');
});

test('closing settings or its reading tab over the background panel keeps sprite suspended and stage controls inert', async t => {
  const h = setup(t, { art: true, voice: false, settings: { advTextIntervalMs: 0 } });
  await microtasks();
  h.start();
  h.line(0, { zh: '第一句。', act: { face: 'smile' } });
  h.loads.forEach(load => load.resolve()); await microtasks(); h.flush();
  const faceShown = () => h.app.textbox.faceSlot.children.some(el => el.classList.contains('is-visible'));
  const tools = h.app.stage.stage.querySelector('.adv-app-tools');
  assert.equal(faceShown(), true);

  h.app.action('background');
  await microtasks();
  assert.equal(h.app.bgPanel.isOpen, true);
  assert.equal(faceShown(), false);
  assert.equal(h.app.stage.textbox.inert, true);
  assert.equal(h.app.stage.quickmenu.inert, true);
  assert.equal(tools.inert, true);

  // Opening and closing the settings window over the background panel must not restore the face crop.
  h.overlay(true);
  h.overlay(false);
  h.loads.forEach(load => load.resolve()); await microtasks(); h.flush();
  assert.equal(faceShown(), false, 'face crop stays hidden while the background panel is still open');

  // Opening and leaving the reading-settings tab inside settings must keep stage controls inert behind the background panel.
  h.overlay(true);
  h.app.configPanel.open();
  h.app.configPanel.close({ revert: false });
  h.overlay(false);
  assert.equal(h.app.bgPanel.isOpen, true);
  assert.equal(h.app.stage.textbox.inert, true);
  assert.equal(h.app.stage.quickmenu.inert, true);
  assert.equal(tools.inert, true);

  h.app.stage.stage.querySelector('.adv-bg-close').click();
  h.loads.forEach(load => load.resolve()); await microtasks(); h.flush();
  assert.equal(h.app.bgPanel.isOpen, false);
  assert.equal(faceShown(), true);
  assert.equal(h.app.stage.textbox.inert, false);
  assert.equal(h.app.stage.quickmenu.inert, false);
  assert.equal(tools.inert, false);
});

test('changing the session voice profile in settings over the background panel keeps the stage paused until the panel closes', async t => {
  const h = setup(t, { voice: false, settings: { voiceProfileId: 1 } });
  h.start();
  h.line(0, { zh: '第一句。' });
  h.clock.tick(1000);
  h.app.action('background');
  await microtasks();
  assert.equal(h.app.bgPanel.isOpen, true);
  assert.equal(h.app.player.state, 'suspended');

  // Voice-error toast opens settings; saving another character resets the turn while the panel is still open.
  h.overlay(true);
  h.sessions[0].settings.voiceProfileId = 2;
  h.switchCharacter(2);
  h.overlay(false);
  assert.equal(h.app.bgPanel.isOpen, true);
  assert.equal(h.app.player.state, 'suspended');

  h.app.stage.stage.querySelector('.adv-bg-close').click();
  assert.equal(h.app.bgPanel.isOpen, false);
  assert.equal(h.app.player.state, 'input');
});

test('typing in input, turning off voice, starting a turn, or returning home stops stage replay', async t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0 } });
  const stage = h.app.stage.stage;
  const replayBtn = stage.querySelector('.adv-qm-btn-voice');
  const voiceDisplay = stage.querySelector('.adv-voice-display');
  const toolButton = name => stage.querySelector('.adv-app-tools').children.find(btn => btn.dataset.action === name);

  // 1. Typing in the input box during replay stops replay
  h.start('turn_edit');
  h.line(0, { zh: '可重播台词。' });
  h.audioEvent(0);
  h.done();
  h.endVoice('ended');
  await microtasks();

  replayBtn.click();
  let stoppedBefore = h.audio.stopped.length;
  toolButton('input').click();
  const input = h.app.textbox.inputElement;
  input.value = '打字中断重播';
  input.dispatchEvent({ type: 'input' });
  assert.equal(h.audio.stopped.length, stoppedBefore + 1);
  assert.equal(voiceDisplay.classList.contains('is-hidden'), true);
  assert.equal(h.app.player.state, 'input');

  // 2. Turning off voice_mode during replay stops replay
  h.start('turn_voice_off');
  h.line(0, { zh: '可重播台词。' });
  h.audioEvent(0);
  h.done();
  h.endVoice('ended');
  await microtasks();

  replayBtn.click();
  stoppedBefore = h.audio.stopped.length;
  toolButton('voice_mode').click();
  assert.equal(h.audio.stopped.length, stoppedBefore + 1);
  assert.equal(voiceDisplay.classList.contains('is-hidden'), true);
  assert.equal(h.app.player.state, 'waiting_advance');
  toolButton('voice_mode').click();

  // 3. turnstart and prepareHome stop replay
  replayBtn.click();
  stoppedBefore = h.audio.stopped.length;
  h.start('turn_home');
  assert.equal(h.audio.stopped.length, stoppedBefore + 1);
  h.line(0, { zh: '回首页前的台词。' });
  h.audioEvent(0);
  h.done();
  h.endVoice('ended');
  await microtasks();

  replayBtn.click();
  stoppedBefore = h.audio.stopped.length;
  h.app.prepareHome();
  assert.equal(h.audio.stopped.length, stoppedBefore + 1);
  assert.equal(h.app.player.state, 'input');
});

test('partial failure exposes its reason and settings without an unsupported retry', t => {
  const h = setup(t); h.start(); h.line(); h.done('error');
  const actions = [...h.app.stage.stage.querySelector('.adv-error-actions').children];
  assert.deepEqual(actions.map(node => node.textContent), ['继续', '去设置']);
  assert.equal(h.app.stage.stage.querySelector('.adv-error-message').textContent, '测试故障');
  actions[0].click();
  assert.equal(h.app.player.state, 'input');
  assert.equal(h.controller.retried.length, 0);
  assert.equal(h.app.stage.stage.querySelector('.adv-player-input-wrap').classList.contains('is-hidden'), false);
});

for (const [code, opened] of [['PROVIDER_ERROR', 'models'], ['OPENAI_RATE_LIMIT', 'settings']]) {
  test(`去设置 after a ${code} error opens the ${opened === 'models' ? 'model' : 'session'} settings`, t => {
    const h = setup(t); h.start(); h.controller.busy = false;
    h.emit('error', { originId: 's_0', error: '提供商调用异常', kind: code });
    h.app.stage.stage.querySelector('.adv-error-actions').children.at(-1).click();
    assert.deepEqual([h.calls.models, h.calls.settings], opened === 'models' ? [1, 0] : [0, 1]);
  });
}

test('error action listeners are disposed on replacement and clearing', t => {
  const h = setup(t); let calls = 0;
  h.app.textbox.showError({ actions: [{ label: 'old', run: () => calls++ }] });
  const old = h.app.stage.stage.querySelector('.adv-error-actions').children[0];
  h.app.textbox.showError({ actions: [{ label: 'new', run: () => calls++ }] });
  assert.equal(old.listeners.get('click').size, 0); old.click(); assert.equal(calls, 0);
  const next = h.app.stage.stage.querySelector('.adv-error-actions').children[0];
  h.app.textbox.clearError(); assert.equal(next.listeners.get('click').size, 0);
  assert.equal(h.app.stage.stage.querySelector('.adv-error-actions').children.length, 0);
});

for (const end of ['done', 'error']) test(`AUTO finishing the reply (${end}) in a hidden tab leaves the last line's face on stage`, async t => {
  const payload = portrait('/smile.png');
  payload.sprites.uniform.cry = { file: '/cry.png', width: 800, height: 1600 };
  payload.faces.cry = { primary: 'sad' }; payload.expressionSets.sad = [{ id: 'cry' }];
  const h = setup(t, { loadPortrait: async () => payload, settings: { advTextIntervalMs: 0 } });
  const resolveLoads = async () => { h.loads.splice(0).forEach(load => load.resolve()); await microtasks(); };
  await microtasks(); await resolveLoads(); h.flush();
  h.start(); h.line(0, { emotion: 'gentle' }); h.audioEvent(0); h.line(1, { emotion: 'sad' }); h.audioEvent(1);
  await resolveLoads(); h.flush();
  assert.equal(h.app.sprite.getLastCommitted().faceUrl, '/smile.png');
  h.app.action('auto');
  // The player switches window: the page stops running animation frames.
  h.doc.hidden = true; h.doc.dispatchEvent({ type: 'visibilitychange' });
  if (end === 'done') h.done();
  h.endVoice('ended'); await microtasks(); h.clock.tick(6000); await resolveLoads();
  assert.equal(h.app.player.currentIndex, 1);
  if (end === 'error') h.done('error');
  else { h.endVoice('ended'); await microtasks(); h.clock.tick(6000); await resolveLoads(); }
  assert.equal(h.app.player.state, end === 'done' ? 'input' : 'error');
  h.doc.hidden = false; h.doc.dispatchEvent({ type: 'visibilitychange' });
  h.flush(); await resolveLoads(); h.flush();
  assert.equal(h.app.sprite.getLastCommitted().faceUrl, '/cry.png');
});

test('empty outfit immediately restores the pack default after a non-default outfit', async t => {
  const payload = portrait(); payload.costumes.push({ id: 'other' });
  payload.sprites.other = { smile: { file: '/other.png', width: 800, height: 1600 } };
  const h = setup(t, { loadPortrait: async () => payload, settings: { advOutfit: 'other' } });
  await microtasks(); h.loads.forEach(load => load.resolve()); await microtasks(); h.flush();
  assert.equal(h.app.sprite.getLastCommitted().state.outfit, 'other');
  h.sessions[0].settings.advOutfit = ''; h.app.update();
  h.loads.forEach(load => load.resolve()); await microtasks(); h.flush();
  assert.equal(h.app.sprite.getLastCommitted().state.outfit, 'uniform');
});

const outfitPack = (faceIds = ['01']) => {
  const costume = id => ({ id, faceRect: { x: 0, y: 0, width: 400, height: 450 }, headAnchor: { x: 200, y: 0 } });
  const faces = id => Object.fromEntries(faceIds.map(f => [f, { file: `/${id}/${f}.png`, width: 800, height: 1600 }]));
  return { enabled: true, defaultCostume: 'uniform', costumes: [costume('uniform'), costume('casual')],
    sprites: { uniform: faces('uniform'), casual: faces('casual') },
    faces: Object.fromEntries(faceIds.map(f => [f, { label: f }])),
    expressionSets: { gentle: faceIds.map((id, i) => ({ id, strength: faceIds.length - i })) } };
};
const settlePortrait = async h => { for (let i = 0; i < 4; i++) { h.loads.forEach(l => l.resolve()); await microtasks(); h.flush(); } };
const previewOutfit = (h, id) => {
  h.app.stage.stage.querySelector('.adv-qm-btn-config').click();
  const select = h.app.configPanel.controls.advOutfit;
  select.value = id; select.dispatchEvent({ type: 'change' });
};

test('previewing an outfit in 设置 does not play the line\'s fx mark or motion again', async t => {
  const h = setup(t, { loadPortrait: async () => outfitPack(), settings: { advTextIntervalMs: 0 } });
  await microtasks(); await settlePortrait(h);
  h.start(); h.line(0, { act: { motion: 'nod', fx: 'heart' } }); h.audioEvent(); await settlePortrait(h);
  const walk = (el, out = []) => { out.push(el); el.children.forEach(c => walk(c, out)); return out; };
  const marks = () => walk(h.app.stage.fx).filter(el => /adv-fx/.test(el.className) && !/staging/.test(el.className)).length;
  const nods = () => walk(h.app.stage.sprite).filter(el => el.classList.contains('adv-motion-nod')).length;
  assert.equal(marks(), 1); assert.equal(nods(), 1);
  h.clock.tick(5000);
  previewOutfit(h, 'casual'); await settlePortrait(h);
  assert.equal(h.app.sprite.getLastCommitted().state.outfit, 'casual');
  assert.equal(marks(), 0, 'the heart mark played again');
  assert.equal(nods(), 0, 'the nod played again');
});

test('the character reacts to what the player said before the reply comes', async t => {
  const h = setup(t, { loadPortrait: async () => outfitPack(), settings: { advTextIntervalMs: 0 } });
  await microtasks(); h.app.update(); await settlePortrait(h);
  const walk = (el, out = []) => { out.push(el); el.children.forEach(c => walk(c, out)); return out; };
  const shown = () => ['nod', 'lean-in'].filter(m => walk(h.app.stage.sprite).some(el => el.classList.contains(`adv-motion-${m}`)));
  const say = (content, retryOf = null) => {
    walk(h.app.stage.sprite).forEach(el => el.dispatchEvent?.({ type: 'animationend' }));
    h.emit('turnstart', { userMessage: { content }, assistantMessage: { id: content, lines: [] }, originId: 's_0', retryOf });
    return shown();
  };
  assert.deepEqual(say('我今天去了海边'), ['nod']);
  assert.deepEqual(say('晚饭也吃过了'), [], 'the same reaction is not repeated at once');
  assert.deepEqual(say('你平时喜欢做什么'), ['lean-in']);
  assert.deepEqual(say('今天好累', { content: '今天好累' }), [], 'a resend is not said again');
  assert.deepEqual(say('知道啦'), ['nod']);
});

test('保存设置 keeps the face the outfit preview showed', async t => {
  const h = setup(t, { loadPortrait: async () => outfitPack(['01', '02', '03']), settings: { advTextIntervalMs: 0 } });
  await microtasks(); await settlePortrait(h);
  h.start(); h.line(0); h.audioEvent(); await settlePortrait(h);
  const shown = () => { const c = h.app.sprite.getLastCommitted(); return `${c.state.outfit}/${c.state.face}`; };
  previewOutfit(h, 'casual'); await settlePortrait(h);
  const previewed = shown();
  assert.match(previewed, /^casual\//);
  h.app.stage.stage.querySelector('.adv-config-btn-save').click(); await settlePortrait(h);
  assert.equal(shown(), previewed, 'the same line changed its face when the outfit was saved');
});

for (const key of ['Enter', ' ']) test(`focused settings button retains native ${JSON.stringify(key)} activation`, t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } }); h.start(); h.line(); h.line(1);
  const button = h.app.stage.stage.querySelector('.adv-qm-btn-config'); button.focus();
  const event = { type: 'keydown', key }; button.dispatchEvent(event);
  assert.equal(Boolean(event.defaultPrevented), false);
  assert.equal(h.app.player.currentIndex, 0);
  // Model the browser default action, which only runs for unprevented keydowns.
  if (!event.defaultPrevented) button.click();
  assert.equal(h.app.configPanel.isOpen, true);
});

test('rejected send keeps draft; accepted send clears it', t => {
  const h = setup(t); const input = h.app.textbox.inputElement;
  input.value = '保留草稿'; h.controller.send = () => false;
  input.dispatchEvent({ type: 'keydown', key: 'Enter' }); assert.equal(input.value, '保留草稿');
  h.controller.send = () => true;
  input.dispatchEvent({ type: 'keydown', key: 'Enter' }); assert.equal(input.value, '');
});

test('unhide restores sprite face to current line', async t => {
  const h = setup(t, { art: true, settings: { advTextIntervalMs: 0 } });
  await microtasks(); h.start(); h.line(0, { act: { face: 'smile' } }); h.audioEvent();
  h.loads.forEach(load => load.resolve()); await microtasks(); h.flush();
  assert.equal(h.app.sprite.getLastCommitted().state.face, 'smile');
  const faceShown = () => h.app.textbox.faceSlot.children.some(el => el.classList.contains('is-visible'));
  h.app.action('hide');
  assert.equal(h.app.player.hidden, true);
  assert.equal(faceShown(), false);
  h.app.action('unhide');
  h.loads.forEach(load => load.resolve()); await microtasks(); h.flush();
  assert.equal(h.app.player.hidden, false);
  assert.equal(h.app.sprite.getLastCommitted().state.face, 'smile');
  assert.equal(faceShown(), true);
});

test('skip is guarded against input and error states; skip-hold-end restores sprite', async t => {
  const h = setup(t, { art: true, settings: { advTextIntervalMs: 0 } });
  await microtasks(); h.start(); h.line(); h.done('error');
  assert.equal(h.app.player.state, 'error');
  h.app.action('skip');
  assert.equal(h.app.player.skip, false);
  h.app.action('skip-hold-start');
  assert.equal(h.app.player.skip, false);

  h.start('turn_normal'); h.line(0, { act: { face: 'smile' } }); h.audioEvent();
  h.loads.forEach(load => load.resolve()); await microtasks(); h.flush();
  assert.equal(h.app.sprite.getLastCommitted().state.face, 'smile');

  const faceShown = () => h.app.textbox.faceSlot.children.some(el => el.classList.contains('is-visible'));
  h.app.action('skip-hold-start');
  assert.equal(h.app.player.skip, true);
  assert.equal(faceShown(), false);
  h.app.action('skip-hold-end');
  assert.equal(h.app.player.skip, false);
  h.loads.forEach(load => load.resolve()); await microtasks(); h.flush();
  assert.equal(h.app.sprite.getLastCommitted().state.face, 'smile');
  assert.equal(faceShown(), true);
});

test('resize during revealing leaves waiting_advance and next advance steps line', t => {
  const h = setup(t, { settings: { advTextIntervalMs: 100 } });
  h.start(); h.line(0); h.audioEvent(0);
  assert.equal(h.app.player.state, 'revealing');
  h.viewport.dispatchEvent({ type: 'resize' });
  assert.equal(h.app.player.state, 'waiting_advance');
  assert.equal(h.app.player.currentIndex, 0);
  h.done();
  h.app.action('advance');
  assert.equal(h.app.player.state, 'input');
});

for (const ready of [false, true]) {
  for (const action of ['resize', 'swap_languages']) {
    test(`${action} preserves the text gate while ${ready ? 'decoding audio' : 'generating audio'}`, t => {
      const h = setup(t, { startNotification: true, settings: { advTextIntervalMs: 0 } });
      h.start(); h.line();
      if (ready) h.audioEvent();
      const primary = h.app.stage.stage.querySelector('.adv-primary-text');
      const subtitle = h.app.stage.stage.querySelector('.adv-subtitle-text');
      assert.equal(primary.textContent, '');
      assert.equal(h.app.player.state, 'waiting_audio');
      if (action === 'resize') h.viewport.dispatchEvent({ type: 'resize' });
      else h.app.action(action);
      assert.equal(primary.textContent, '', 'reflow cannot reveal a sentence before its playback or preview deadline');
      assert.equal(subtitle.textContent, '', 'secondary subtitles obey the same gate');
      assert.equal(h.app.player.state, 'waiting_audio');
      if (!ready) h.audioEvent();
      assert.equal(h.audio.played.length, 1);
      h.audio.played[0].opts.onStart();
      assert.equal(h.app.player.state, 'waiting_advance');
      assert.ok(primary.textContent.includes(action === 'resize' ? '你好世界' : 'こんにちは'));
    });
  }
}

test('opening settings before a new sentence is revealed cannot resurrect the previous reply', t => {
  const h = setup(t, { startNotification: true, settings: { advTextIntervalMs: 0 } });
  const primary = h.app.stage.stage.querySelector('.adv-primary-text');
  h.start('first'); h.line(0, { zh: '上一轮已经结束。' }); h.audioEvent();
  h.audio.played[0].opts.onStart();
  h.done(); h.app.action('advance');
  h.start('next'); h.line(0, { zh: '这一轮仍在等待语音。' });
  assert.equal(primary.textContent, '');
  h.overlay(true);
  assert.equal(primary.textContent, '', 'completing a not-yet-revealed sentence cannot write stale page text');
  h.overlay(false);
  assert.equal(primary.textContent, '');
  h.audioEvent(); h.audio.played.at(-1).opts.onStart();
  assert.ok(primary.textContent.includes('这一轮仍在等待语音'));
});

for (const action of ['resize', 'swap_languages', 'settings']) {
  test(`${action} keeps the thinking view clear between replies`, t => {
    const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } });
    const primary = h.app.stage.stage.querySelector('.adv-primary-text');
    h.start('first'); h.line(0, { zh: '上一轮已经结束。' });
    h.done(); h.app.action('advance');
    h.start('next');
    assert.equal(primary.textContent, '');
    if (action === 'settings') h.overlay(true);
    else if (action === 'resize') h.viewport.dispatchEvent({ type: 'resize' });
    else h.app.action(action);
    assert.equal(primary.textContent, '', 'the previous reply is not the next turn preview');
    if (action === 'settings') h.overlay(false);
    h.line(0, { zh: '这一轮的新内容。' });
    assert.ok(primary.textContent.includes(action === 'swap_languages' ? 'こんにちは' : '这一轮的新内容'));
  });
}

test('stage pointerdown ignores overlay elements and select controls without focusing stage', t => {
  const h = setup(t, { voice: false });
  const select = h.doc.createElement('select');
  h.app.stage.stage.appendChild(select);

  h.app.textbox.inputElement.focus();
  assert.equal(h.doc.activeElement, h.app.textbox.inputElement);

  h.app.stage.stage.dispatchEvent({ type: 'pointerdown', target: select });
  assert.notEqual(h.doc.activeElement, h.app.stage.stage);

  const overlayChild = h.doc.createElement('div');
  h.app.stage.overlay.appendChild(overlayChild);
  h.app.stage.stage.dispatchEvent({ type: 'pointerdown', target: overlayChild });
  assert.notEqual(h.doc.activeElement, h.app.stage.stage);
});

test('clicking the black letterbox keeps keyboard shortcuts working without advancing', t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } });
  const { shell, stage, textbox } = h.app.stage;
  // A browser moves focus to <body> on a mousedown over the non-focusable letterbox unless it is prevented.
  const press = el => {
    const down = { type: 'mousedown', button: 0 }; el.dispatchEvent(down);
    if (!down.defaultPrevented && !stage.contains(el)) h.doc.activeElement = h.doc.body;
    el.dispatchEvent({ type: 'pointerdown', button: 0, pointerType: 'mouse' });
    el.dispatchEvent({ type: 'click', button: 0 });
    return down;
  };
  h.app.textbox.inputElement.focus();
  press(shell);
  assert.ok(h.doc.activeElement === h.app.textbox.inputElement, 'typing focus survives a letterbox click');

  h.start(); h.line(0); h.line(1);
  stage.focus();
  press(shell);
  assert.ok(h.doc.activeElement === stage, 'the stage keeps focus');
  assert.equal(h.app.player.currentIndex, 0, 'a letterbox click does not advance');
  h.doc.activeElement.dispatchEvent({ type: 'keydown', key: ' ' });
  assert.equal(h.app.player.currentIndex, 1);

  h.doc.activeElement = h.doc.body;
  press(shell);
  assert.ok(h.doc.activeElement === stage, 'a letterbox click brings lost focus back to the stage');
  assert.equal(press(textbox).defaultPrevented, undefined, 'presses inside the stage keep their default');
});

test('changing character after a voice selection failure retains explicit retry without sending', t => {
  const h = setup(t); h.start();
  h.controller.busy = false;
  const user = h.sessions[0].messages.at(-1);
  user.failed = { error: '所选音色已不存在', code: 'VOICE_PROFILE_NOT_FOUND' };
  h.emit('error', { originId: h.sessions[0].id, error: user.failed.error, code: user.failed.code });
  h.switchCharacter(2);
  assert.equal(h.app.player.state, 'error');
  assert.equal(h.controller.retried.length, 0);
  const retry = h.app.stage.stage.querySelectorAll('.adv-error-btn').find(button => button.textContent === '重新发送');
  assert.ok(retry);
  retry.click();
  assert.deepEqual(h.controller.retried, [user]);
  assert.equal(h.sessions[0].messages.filter(message => message.role === 'user').length, 1);
});

test('a new input draft takes priority over recovery of an earlier voice selection failure', t => {
  const h = setup(t); h.start(); h.controller.busy = false;
  const user = h.sessions[0].messages.at(-1);
  user.failed = { error: '所选音色已不存在', code: 'VOICE_PROFILE_NOT_FOUND' };
  h.emit('error', { originId: h.sessions[0].id, error: user.failed.error, code: user.failed.code });
  h.app.action('input'); h.app.textbox.setDraft('这条新草稿需要保留');
  h.switchCharacter(2);
  assert.equal(h.app.player.state, 'input');
  assert.equal(h.app.textbox.draft, '这条新草稿需要保留');
  assert.equal(h.controller.retried.length, 0);
});

test('sending moves keyboard focus from the hidden input or retry button to the stage', t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } });
  assert.equal(h.doc.activeElement, h.app.textbox.inputElement);
  h.start();
  assert.equal(h.doc.activeElement, h.app.stage.stage);
  h.done('error');
  const retry = h.app.stage.stage.querySelector('.adv-error-actions').children[0];
  retry.focus();
  h.start('turn_retry');
  assert.equal(h.doc.activeElement, h.app.stage.stage);
  h.done(); h.doc.activeElement = h.doc.body;
  h.start('turn_body');
  assert.equal(h.doc.activeElement, h.app.stage.stage);
});

test('a turn that starts while the sessions drawer is open leaves focus in the drawer', t => {
  const h = setup(t, { voice: false });
  h.app.action('sessions');
  const focused = h.doc.activeElement;
  assert.equal(h.dom.sidebar.parentNode.contains(focused), true);
  h.start();
  assert.equal(h.doc.activeElement, focused);
});

// The real session list inside the ADV drawer. The fake DOM parses no markup, so
// each row gets the title, preview and 删除 nodes that renderSessionList fills in.
function drawerSessionList(h, ids) {
  const { doc } = h, list = doc.createElement('nav'), create = doc.createElement;
  h.dom.sidebar.appendChild(list);
  list.appendChild = child => {
    if (child.nodeType !== 11) return Element.prototype.appendChild.call(list, child);
    for (const node of [...child.children]) Element.prototype.appendChild.call(list, node);
    return child;
  };
  const base = Object.getOwnPropertyDescriptor(Element.prototype, 'innerHTML');
  const render = () => {
    doc.createDocumentFragment = () => Object.assign(create('fragment'), { nodeType: 11 });
    doc.createElement = tag => {
      const el = create(tag);
      Object.defineProperty(el, 'innerHTML', { get: base.get, set(html) {
        base.set.call(el, html);
        if (String(html).includes('si-del')) {
          el.append(...['si-title', 'si-preview'].map(className => Object.assign(create('div'), { className })),
            Object.assign(create('button'), { className: 'si-del' }));
        }
      } });
      return el;
    };
    try {
      renderSessionList(list, { sessions: ids.map(id => ({ id, title: id, updatedAt: 0, messages: [] })), activeId: 's_0',
        onSelect() {}, onDelete(id) { ids = ids.filter(other => other !== id); render(); } });
    } finally { doc.createElement = create; }
  };
  render();
  return { list, render, row: id => list.querySelectorAll('.session-item').find(item => item.dataset.id === id) };
}
// A browser moves focus to <body> when the focused node leaves the page.
const browserFocusFixup = h => { if (!h.doc.activeElement.isConnected) h.doc.activeElement = h.doc.body; };

test('deleting another chat from the sessions drawer keeps focus in it, so Esc still closes it', t => {
  const h = setup(t, { voice: false });
  const sessions = drawerSessionList(h, ['s_0', 's_1', 's_2']);
  h.app.action('sessions');
  const drawer = h.dom.sidebar.parentNode, del = sessions.row('s_1').querySelector('.si-del');
  del.focus(); del.click(); del.click(); browserFocusFixup(h);
  assert.ok(sessions.row('s_1') === undefined);
  assert.ok(h.doc.activeElement === sessions.row('s_2'), 'focus moves to the next row');
  h.doc.activeElement.dispatchEvent({ type: 'keydown', key: 'Escape' });
  assert.ok(!h.app.stage.overlay.contains(drawer), 'Esc closes the drawer');
});

test('a reply that ends while a sessions drawer row or its armed 删除 has focus keeps that focus', t => {
  const h = setup(t, { voice: false });
  const sessions = drawerSessionList(h, ['s_0', 's_1']);
  h.controller.on('done', sessions.render); // main.js redraws the list when a reply ends
  h.app.action('sessions');
  h.start(); sessions.row('s_1').focus(); h.done(); browserFocusFixup(h);
  assert.ok(h.doc.activeElement === sessions.row('s_1'), 'focus stays on the row');
  h.start('turn_1'); sessions.row('s_1').querySelector('.si-del').click(); sessions.row('s_1').querySelector('.si-del').focus();
  h.done(); browserFocusFixup(h);
  assert.ok(h.doc.activeElement === sessions.row('s_1').querySelector('.si-del'), 'focus stays on its 删除');
  assert.equal(h.doc.activeElement.classList.contains('si-del-confirm'), false, 'a redraw still disarms 删除');
});

for (const how of ['button', 'H key']) test(`hiding the window with the quick menu ${how} keeps keyboard focus on the stage`, t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } }); h.start(); h.line(); h.line(1);
  const hideBtn = h.app.stage.stage.querySelector('.adv-qm-btn-hide');
  hideBtn.focus();
  if (how === 'button') hideBtn.click(); // Enter/Space on the focused button
  else hideBtn.dispatchEvent({ type: 'keydown', key: 'h' });
  assert.equal(h.app.player.hidden, true);
  // A browser drops focus from a display:none layer to <body>, where the stage's shortcuts never hear keys.
  for (let n = h.doc.activeElement; n && n !== h.doc; n = n.parentNode) {
    if (n.classList?.contains('is-hidden') || n.hidden) { h.doc.activeElement = h.doc.body; break; }
  }
  assert.ok(h.doc.activeElement === h.app.stage.stage);
  h.doc.activeElement.dispatchEvent({ type: 'keydown', key: 'Enter' });
  assert.equal(h.app.player.hidden, false);
  assert.equal(h.app.stage.stage.classList.contains('is-window-hidden'), false);
});


test('temporary hold-skip is cleared when playback stops skip or player toggles SKIP manually', t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } });
  const skipBtn = h.app.stage.stage.querySelector('.adv-qm-btn-skip');

  // 1. Hold Ctrl alone during playback -> temporarySkip = true, player.skip = true
  h.start('turn_0');
  h.line(0);
  h.done();
  h.app.stage.stage.dispatchEvent({ type: 'keydown', key: 'Control' }); h.clock.tick(300);
  assert.equal(h.app.player.skip, true);

  // 2. Skip runs until turn finishes and player enters input (auto/skip reset to false)
  h.clock.tick(80);
  assert.equal(h.app.player.state, 'input');
  assert.equal(h.app.player.skip, false);

  // 3. Release Ctrl while focus is in input (shortcuts ignores keyup Control inInput)
  assert.equal(h.doc.activeElement, h.app.textbox.inputElement);
  h.app.textbox.inputElement.dispatchEvent({ type: 'keyup', key: 'Control' });

  // 4. Next turn starts; player clicks quick-menu SKIP to turn skip on manually
  h.start('turn_1');
  h.line(0);
  h.line(1);
  skipBtn.click();
  assert.equal(h.app.player.skip, true);

  // 5. Window blur fires skip-hold-end; manual SKIP must stay true
  h.app.stage.stage.dispatchEvent({ type: 'blur' });
  assert.equal(h.app.player.skip, true);

  // Overlay opening (setSkip(false) / suspend) also clears temporarySkip
  skipBtn.click();
  assert.equal(h.app.player.skip, false);
  h.app.stage.stage.dispatchEvent({ type: 'keydown', key: 'Control' }); h.clock.tick(300);
  assert.equal(h.app.player.skip, true);
  h.app.action('log');
  assert.equal(h.app.player.skip, false);
  h.app.action('close_overlay');
  skipBtn.click();
  assert.equal(h.app.player.skip, true);
  h.app.stage.stage.dispatchEvent({ type: 'blur' });
  assert.equal(h.app.player.skip, true);

  // Manual toggle off and back on also clears temporarySkip
  skipBtn.click();
  assert.equal(h.app.player.skip, false);
  h.app.stage.stage.dispatchEvent({ type: 'keydown', key: 'Control' }); h.clock.tick(300);
  assert.equal(h.app.player.skip, true);
  skipBtn.click();
  assert.equal(h.app.player.skip, false);
  skipBtn.click();
  assert.equal(h.app.player.skip, true);
  h.app.stage.stage.dispatchEvent({ type: 'blur' });
  assert.equal(h.app.player.skip, true);
});

// A player zooms the page with Ctrl and +/- (or Ctrl+wheel) while a reply plays: the browser zooms,
// and the line, its voice and AUTO stay as they were.
function playingWithAuto(t) {
  const h = setup(t, { settings: { advTextIntervalMs: 0 } });
  h.start(); h.line(0); h.line(1); h.line(2); h.audioEvent(0); h.audioEvent(1); h.audioEvent(2);
  h.app.action('auto');
  h.app.stage.stage.focus();
  assert.equal(h.app.player.currentIndex, 0);
  assert.equal(h.app.player.auto, true);
  return h;
}

test('Ctrl+= / Ctrl+- / Ctrl+0 zoom leaves the line, its voice and AUTO alone', t => {
  const h = playingWithAuto(t);
  const stage = h.app.stage.stage, stopped = h.audio.stopped.length;
  for (const key of ['=', '-', '0']) {
    stage.dispatchEvent({ type: 'keydown', key: 'Control', ctrlKey: true });
    h.clock.tick(120);
    stage.dispatchEvent({ type: 'keydown', key, ctrlKey: true });
    h.clock.tick(400);
    stage.dispatchEvent({ type: 'keyup', key: 'Control' });
  }
  assert.equal(h.audio.stopped.length, stopped, 'the voice is not cut');
  assert.equal(h.app.player.auto, true, 'AUTO stays on');
  assert.equal(h.app.player.skip, false);
  assert.equal(h.app.player.currentIndex, 0, 'still on the first line');
});

test('Ctrl+wheel zoom does not fast-forward the reply; a short Ctrl tap does not skip a line', t => {
  const h = playingWithAuto(t);
  const stage = h.app.stage.stage, stopped = h.audio.stopped.length;
  stage.dispatchEvent({ type: 'keydown', key: 'Control', ctrlKey: true });
  for (let i = 0; i < 5; i++) { stage.dispatchEvent({ type: 'wheel', deltaY: 100, ctrlKey: true }); h.clock.tick(200); }
  stage.dispatchEvent({ type: 'keyup', key: 'Control' });
  stage.dispatchEvent({ type: 'keydown', key: 'Control', ctrlKey: true });
  h.clock.tick(100);
  stage.dispatchEvent({ type: 'keyup', key: 'Control' });
  h.clock.tick(1000);
  assert.equal(h.audio.stopped.length, stopped, 'the voice is not cut');
  assert.equal(h.app.player.auto, true, 'AUTO stays on');
  assert.equal(h.app.player.currentIndex, 0, 'still on the first line');
});

test('holding Ctrl alone still skips, and a zoom chord during the hold ends the skip', t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } });
  const stage = h.app.stage.stage;
  h.start(); for (let i = 0; i < 20; i++) h.line(i);
  stage.focus();
  stage.dispatchEvent({ type: 'keydown', key: 'Control', ctrlKey: true });
  h.clock.tick(200);
  assert.equal(h.app.player.skip, false, 'not yet: the player may be starting a shortcut');
  h.clock.tick(200);
  assert.equal(h.app.player.skip, true, 'Ctrl held alone for 400 ms skips');
  h.clock.tick(240);
  assert.ok(h.app.player.currentIndex > 0);
  stage.dispatchEvent({ type: 'wheel', deltaY: 100, ctrlKey: true });
  assert.equal(h.app.player.skip, false, 'Ctrl+wheel during the hold ends the skip');
  const index = h.app.player.currentIndex;
  h.clock.tick(1000);
  assert.equal(h.app.player.skip, false);
  assert.equal(h.app.player.currentIndex, index);
  stage.dispatchEvent({ type: 'keyup', key: 'Control' });
  assert.equal(h.app.player.skip, false);
});

test('Ctrl+wheel zoom over the letterbox outside the stage cancels pending and active Ctrl skip', t => {
  const h = playingWithAuto(t);
  const { stage, shell } = h.app.stage, stopped = h.audio.stopped.length;
  stage.dispatchEvent({ type: 'keydown', key: 'Control', ctrlKey: true });
  h.clock.tick(100);
  shell.dispatchEvent({ type: 'wheel', deltaY: 100, ctrlKey: true });
  h.clock.tick(500);
  stage.dispatchEvent({ type: 'keyup', key: 'Control' });
  assert.equal(h.audio.stopped.length, stopped, 'the voice is not cut');
  assert.equal(h.app.player.auto, true, 'AUTO stays on');
  assert.equal(h.app.player.skip, false);
  assert.equal(h.app.player.currentIndex, 0, 'still on the first line');

  stage.dispatchEvent({ type: 'keydown', key: 'Control', ctrlKey: true });
  h.clock.tick(350);
  assert.equal(h.app.player.skip, true, 'holding Ctrl alone skips');
  shell.dispatchEvent({ type: 'wheel', deltaY: 100, ctrlKey: true });
  assert.equal(h.app.player.skip, false, 'Ctrl+wheel over the letterbox ends active hold-skip');
  stage.dispatchEvent({ type: 'keyup', key: 'Control' });
});

test('Shift/Alt/Meta held before Ctrl does not start hold-skip', t => {
  const h = playingWithAuto(t);
  const stage = h.app.stage.stage, stopped = h.audio.stopped.length;
  for (const mod of [{ shiftKey: true }, { altKey: true }, { metaKey: true }]) {
    stage.dispatchEvent({ type: 'keydown', key: 'Control', ctrlKey: true, ...mod });
    h.clock.tick(400);
    stage.dispatchEvent({ type: 'keyup', key: 'Control' });
  }
  assert.equal(h.audio.stopped.length, stopped, 'the voice is not cut');
  assert.equal(h.app.player.auto, true, 'AUTO stays on');
  assert.equal(h.app.player.skip, false);
  assert.equal(h.app.player.currentIndex, 0, 'still on the first line');
});

function mountConversationAdv(t, options = {}) {
  const doc = fakeDocument(); globalThis.document = doc;
  const clock = fakeClock(), requests = [], voiceEnabled = options.voiceEnabled ?? true;
  let seq = 0, setOverlay = () => {}, voiceEnd = null;
  const session = { id: options.sessionId || 's_replay', title: '对话',
    settings: { ...DEFAULT_SESSION_SETTINGS, advEnabled: true, voiceProfileId: 1, ...options.settings },
    messages: [...(options.messages || [])] };
  const audio = { played: [], stopped: [],
    playLine(index, chunks, opts) {
      this.played.push({ index, urls: (chunks || []).map(chunk => chunk?.audio_url || chunk), opts });
      if (options.holdAudio) return new Promise(resolve => { voiceEnd = resolve; });
      return Promise.resolve('ended');
    },
    stopLine(opts) { this.stopped.push(opts || {}); voiceEnd?.('interrupted'); } };
  const controller = createConversation({
    state: { global: { voiceMode: voiceEnabled, voiceOut: voiceEnabled } },
    getActive: () => session, getSession: id => (id === session.id ? session : null),
    addMessage: (role, content) => {
      const message = { id: `m_${++seq}`, role, content, ts: Date.now() };
      session.messages.push(message); return message;
    },
    uid: prefix => `${prefix}_${++seq}`, saveState: () => true, persistSession: async () => {},
    isSessionDeleting: () => false, audioStore: new Map(), putCachedAudioBlob: () => {},
    fetchAndCacheAudio: async () => {}, audioPlayer: { isPlaying: false },
    getCurrentVoice: () => null, stopCurrentVoice: () => {}, fetch: options.fetch,
  });
  const regenerateLineAudio = createLineAudioRecovery({
    getSession: () => session, getVoiceProfiles: () => [{ id: 1, name: '角色A' }], saveState: () => true,
    request: async (url, reqOpts) => {
      const body = JSON.parse(reqOpts.body); requests.push({ url, body });
      const repairUrl = body.message_id === 7 ? '/audio/repair_old_abcdef12.wav' : `/audio/repair_line${body.line_index}_abcdef12.wav`;
      return { session_id: session.id, message_id: body.message_id, line_index: body.line_index,
        voice_profile_id: 1, persisted: body.message_id !== null,
        audio: { status: 'ready', generated_at: Date.now(), voice_profile_id: 1,
          chunks: [{ index: 0, line: body.line_index, audio_url: repairUrl, sentence: body.text }] } };
    },
  });
  const dom = Object.fromEntries(['root', 'sidebar', 'messages', 'input', 'micBtn']
    .map(key => [key, doc.createElement(key === 'input' ? 'textarea' : 'div')]));
  for (const el of Object.values(dom)) doc.body.appendChild(el);
  class Image extends Element { constructor() { super('img', doc); } decode() { return Promise.resolve(); } }
  const openSettings = () => setOverlay(true);
  const app = mountAdv(dom, {
    controller, audio, clock, getSession: () => session, voiceEnabled: () => voiceEnabled,
    getCharacter: () => ({ id: 1, name: '角色A' }), getRecoveryVoice: () => ({ id: 1, name: '角色A' }),
    ImageClass: Image, loadPortrait: async () => null, fetchBackgrounds: async () => ({ backgrounds: [] }),
    raf: () => 1, cancelRaf: () => {},
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    viewport: doc.createElement('div'), onSettings: openSettings, onModelSettings: openSettings,
    subscribeOverlay: fn => { setOverlay = fn; return () => {}; }, regenerateLineAudio,
  });
  t.after(() => { controller.stop(); app.unmount(); delete globalThis.document; });
  return { app, controller, audio, clock, session, requests,
    endVoice: outcome => voiceEnd?.(outcome), setOverlay: open => setOverlay(open) };
}

// One delivered line, then the real chat stream stalls or closes. The stage
// must not offer an in-place resend, and it must not stay locked on the error.
for (const failure of ['idle_timeout', 'dropped_stream']) {
  test(`partial reply after ${failure} returns to input from the error, including after settings`, async (t) => {
    const realSetTimeout = globalThis.setTimeout;
    if (failure === 'idle_timeout') {
      globalThis.setTimeout = (fn, ms, ...args) => realSetTimeout(fn, ms >= 100000 ? 20 : ms, ...args);
    }
    t.after(() => { globalThis.setTimeout = realSetTimeout; });
    const chatRequests = [];
    const linePayload = `event: line\ndata: ${JSON.stringify({
      index: 0, zh: '先收到的半截回复。', ja: '最初の文。', emotion: 'gentle', act: {},
    })}\n\n`;
    const lineBytes = new TextEncoder().encode(linePayload);
    const { app, controller, session, setOverlay } = mountConversationAdv(t, {
      sessionId: 's_partial',
      voiceEnabled: false,
      settings: { advTextIntervalMs: 0 },
      fetch: async (url, opts) => {
        if (url === '/api/chat/prepare') return new Response('{}');
        chatRequests.push({ url, body: opts?.body });
        const first = chatRequests.length === 1;
        return new Response(new ReadableStream({
          start(ctrl) {
            if (first) ctrl.enqueue(lineBytes);
            if (!first || failure === 'dropped_stream') ctrl.close();
            else opts?.signal?.addEventListener('abort', () => {
              try { ctrl.close(); } catch { /* The timeout already won the race. */ }
            }, { once: true });
          },
        }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
      },
    });

    assert.equal(controller.send('你好'), true);
    await new Promise(resolve => realSetTimeout(resolve, failure === 'idle_timeout' ? 80 : 30));
    await microtasks();

    const stage = app.stage.stage;
    const message = stage.querySelector('.adv-error-message')?.textContent || '';
    const labels = [...stage.querySelectorAll('.adv-error-btn')].map(button => button.textContent);
    assert.deepEqual({
      labels,
      promisesResend: /重新发送/.test(message),
      keepsLog: /已收到的台词保留在「对话记录」/.test(message),
    }, {
      labels: ['继续', '去设置'],
      promisesResend: false,
      keepsLog: true,
    });
    assert.match(message, failure === 'idle_timeout' ? /回复等待超时/ : /回复连接提前结束/);
    assert.equal(controller.canRetry(session.messages.find(item => item.role === 'user')), false);
    assert.equal(session.messages.find(item => item.role === 'assistant')?.lines?.[0]?.zh, '先收到的半截回复。');

    stage.querySelectorAll('.adv-error-btn').find(button => button.textContent === '去设置').click();
    assert.equal(app.player.state, 'suspended');
    setOverlay(false);
    assert.equal(app.player.state, 'error');
    const returned = [...stage.querySelectorAll('.adv-error-btn')].map(button => button.textContent);
    assert.deepEqual(returned, ['继续', '去设置']);
    stage.querySelectorAll('.adv-error-btn').find(button => button.textContent === '继续').click();

    assert.equal(app.player.state, 'input');
    assert.equal(stage.querySelector('.adv-error-wrap').classList.contains('is-hidden'), true);
    const inputWrap = stage.querySelector('.adv-player-input-wrap');
    const input = app.textbox.inputElement;
    const send = stage.querySelector('.adv-player-send-btn');
    assert.equal(inputWrap.classList.contains('is-hidden'), false);
    assert.equal(input.disabled, false);
    assert.equal(send.disabled, false);
    app.action('log');
    const logged = [...app.backlog.element.querySelectorAll('.adv-log-primary')].map(el => el.textContent);
    assert.ok(logged.includes('先收到的半截回复。'));
    app.action('close_overlay');
    assert.equal(inputWrap.classList.contains('is-hidden'), false);
    globalThis.setTimeout = realSetTimeout;
    input.value = '接着说';
    input.dispatchEvent({ type: 'input' });
    assert.equal(app.textbox.draft, '接着说');
    input.dispatchEvent({ type: 'keydown', key: 'Enter' });
    assert.deepEqual(session.messages.filter(item => item.role === 'user').map(item => item.content), ['你好', '接着说']);
    await microtasks();
    assert.equal(chatRequests.at(-1).url, '/api/chat/stream');
    assert.equal(JSON.parse(chatRequests.at(-1).body).prompt, '接着说');
    controller.stop();
    await microtasks();
    assert.equal(session.messages.filter(item => item.role === 'assistant').length, 1);
    assert.equal(session.messages.find(item => item.role === 'user').failed, undefined);
  });
}

function sseResponse(events) {
  const payload = events.map(({ event, data }) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`).join('');
  const bytes = new TextEncoder().encode(payload);
  return new Response(new ReadableStream({
    start(controller) { controller.enqueue(bytes); controller.close(); },
  }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
}

// A finished reply stores new line objects. LOG repair must be driven through that
// stored message and the real stage, the same way the voice button does.
async function mountReplyWithFailedAudio(t) {
  const spoken = index => ({ index, zh: `第${index}句`, ja: `文${index}。`, emotion: 'gentle', act: {}, audio: { status: 'failed', chunks: [] } });
  const events = [0, 1].flatMap(index => [
    { event: 'line', data: { index, zh: spoken(index).zh, ja: spoken(index).ja, emotion: 'gentle', act: {} } },
    { event: 'line_audio', data: { line: index, status: 'failed', chunks: [] } },
  ]);
  events.push({ event: 'done', data: { message_id: 101, full_chinese: '第0句第1句', full_japanese: '文0。文1。', lines: [spoken(0), spoken(1)] } });
  const { app, controller, audio, requests, session } = mountConversationAdv(t, {
    messages: [{
      id: 'm_old', serverMessageId: 7, role: 'assistant', content: '旧台词', japanese: '古い台詞。', ts: 1,
      lines: [{ index: 0, zh: '旧台词', ja: '古い台詞。', emotion: 'gentle', act: {}, audio: { status: 'failed', chunks: [] } }],
    }],
    fetch: async () => sseResponse(events),
  });
  assert.equal(controller.send('你好'), true);
  for (let i = 0; i < 50 && controller.busy; i++) await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(controller.busy, false);
  if (app.player.state === 'revealing') app.action('advance');
  assert.equal(app.player.state, 'waiting_advance');
  assert.equal(app.player.currentIndex, 0);
  const currentMessage = session.messages.find(message => message.serverMessageId === 101);
  assert.ok(currentMessage);
  async function repair(index, messageId) {
    app.action('log');
    const listed = [...app.backlog.element.querySelectorAll('.adv-log-entry.is-assistant')]
      .map(node => `${node.dataset.msgId}:${node.dataset.lineIndex}`);
    const entry = [...app.backlog.element.querySelectorAll('.adv-log-entry.is-assistant')].find(node =>
      node.dataset.msgId === String(messageId) && node.dataset.lineIndex === String(index));
    const button = entry?.querySelector('.adv-log-regenerate-btn');
    assert.ok(button, `LOG 没有第 ${index} 句的重新生成按钮，当前条目：${listed.join(',') || '无'}`);
    assert.equal(button.hidden, false);
    assert.equal(button.disabled, false, button.title);
    assert.equal(button.textContent, '用当前音色重新生成');
    await button.onclick({ stopPropagation() {} });
    app.action('close_overlay');
  }
  return { app, audio, requests, session, currentMessage, repair };
}

test('stage replay plays the voice regenerated in LOG for the current line', async t => {
  const stage = await mountReplyWithFailedAudio(t);
  const before = stage.audio.played.length;
  await stage.repair(0, 'm_old');
  stage.app.action('replay_voice');
  await microtasks();
  assert.equal(stage.audio.played.length, before, 'repairing an earlier turn must not replace the line on stage');

  await stage.repair(0, stage.currentMessage.id);
  assert.equal(stage.requests.at(-1).url, '/api/voice/regenerate-line');
  assert.equal(stage.requests.at(-1).body.line_index, 0);
  assert.equal(stage.requests.at(-1).body.message_id, 101);
  assert.equal(stage.audio.played.length, before, 'generating a line must not start stage playback behind LOG');
  stage.app.action('replay_voice');
  await microtasks();
  assert.deepEqual(stage.audio.played.slice(before).map(item => item.urls), [['/audio/repair_line0_abcdef12.wav']]);
});

test('line 1 repaired in LOG plays when the stage reaches it', async t => {
  const stream = fakeChatStream();
  const spoken = index => ({
    index, zh: `第${index}句`, ja: `文${index}。`, emotion: 'gentle', act: {},
    audio: { status: index === 1 ? 'pending' : 'failed', chunks: [] },
  });
  const { app, controller, audio, requests, session } = mountConversationAdv(t, {
    settings: { advTextIntervalMs: 0 },
    fetch: stream.fetch,
  });
  assert.equal(controller.send('你好'), true);
  await tick();
  const reply = stream.requests[0];
  await reply.event('line', { index: 0, zh: '第0句', ja: '文0。', emotion: 'gentle', act: {} });
  await reply.event('line_audio', { line: 0, status: 'failed', chunks: [] });
  await reply.event('line', { index: 1, zh: '第1句', ja: '文1。', emotion: 'gentle', act: {} });
  assert.equal(app.player.state, 'waiting_advance');
  assert.equal(app.player.currentIndex, 0);
  // Line 1 is queued and still unspoken. Advancing is what puts it on stage.
  app.action('advance');
  assert.equal(app.player.currentIndex, 1);
  assert.equal(app.player.state, 'waiting_audio');
  app.action('log');
  assert.equal(app.player.state, 'suspended');
  await reply.event('line_audio', { line: 1, status: 'failed', chunks: [] });
  await reply.onEnd('第0句第1句', {
    message_id: 101, japanese: '文0。文1。', lines: [spoken(0), spoken(1)],
  });
  for (let i = 0; i < 10 && controller.busy; i++) await tick();
  assert.equal(controller.busy, false);
  const currentMessage = session.messages.find(message => message.serverMessageId === 101);
  const entry = [...app.backlog.element.querySelectorAll('.adv-log-entry.is-assistant')].find(node =>
    node.dataset.msgId === String(currentMessage.id) && node.dataset.lineIndex === '1');
  const button = entry?.querySelector('.adv-log-regenerate-btn');
  assert.ok(button, 'line 1 is on stage, so LOG can regenerate it');
  assert.equal(button.disabled, false, button.title);
  await button.onclick({ stopPropagation() {} });
  assert.equal(requests.at(-1).url, '/api/voice/regenerate-line');
  assert.equal(requests.at(-1).body.line_index, 1);
  assert.equal(audio.played.length, 0, 'the repaired line must stay silent while LOG is open');
  app.action('close_overlay');
  assert.equal(app.player.currentIndex, 1);
  assert.deepEqual(audio.played.map(item => ({ index: item.index, urls: item.urls })),
    [{ index: 1, urls: ['/audio/repair_line1_abcdef12.wav'] }]);
  app.action('replay_voice');
  await microtasks();
  assert.deepEqual(audio.played.map(item => item.urls), [
    ['/audio/repair_line1_abcdef12.wav'],
    ['/audio/repair_line1_abcdef12.wav'],
  ]);
});

for (const trigger of ['button', 'Escape']) {
  test(`stop via ${trigger} interrupts a settled multi-line turn on line 0, keeps all 3 lines in history, and still aborts an open stream`, async t => {
    const stream = fakeChatStream();
    const { app, controller, audio, clock, session } = mountConversationAdv(t, {
      holdAudio: true,
      settings: { advTextIntervalMs: 0, advAutoBaseMs: 0, advAutoPerCharMs: 0, advInterruptVoice: false },
      fetch: stream.fetch,
    });
    const stage = app.stage.stage;
    const stopButton = stage.querySelector('.adv-app-tools').children.find(btn => btn.dataset.action === 'stop');
    const triggerStop = () => {
      if (trigger === 'button') stopButton.click();
      else stage.dispatchEvent({ type: 'keydown', key: 'Escape' });
    };

    // 1. Stream finishes all 3 lines while line 0 is still playing on stage
    assert.equal(controller.send('讲三句话'), true);
    await tick();
    const finishedTurn = stream.requests[0];
    const threeLines = [0, 1, 2].map(index => ({
      index,
      zh: `第${index + 1}句。`,
      ja: `文${index + 1}。`,
      emotion: 'gentle',
      act: {},
      audio: { status: 'ready', chunks: [{ index, line: index, audio_url: `/audio/turn1_${index}.wav`, sentence: `文${index + 1}。` }] },
    }));
    for (const item of threeLines) {
      await finishedTurn.event('line', { index: item.index, zh: item.zh, ja: item.ja, emotion: item.emotion, act: item.act });
      await finishedTurn.event('line_audio', { line: item.index, status: 'ready', chunks: item.audio.chunks });
    }
    await finishedTurn.onEnd('第1句。第2句。第3句。', {
      message_id: 201,
      japanese: '文1。文2。文3。',
      lines: threeLines,
    });
    for (let i = 0; i < 10 && controller.busy; i++) await tick();
    assert.equal(controller.busy, false, 'stream has already settled');
    stage.querySelector('.adv-qm-btn-auto').click();
    assert.equal(app.player.currentIndex, 0);
    assert.equal(app.player.isPresenting(), true);
    assert.equal(audio.played.length, 1);
    assert.equal(stage.querySelector('.adv-voice-display').classList.contains('is-hidden'), false);

    triggerStop();
    await microtasks();

    assert.equal(audio.stopped.length, 1, 'current line voice stops immediately');
    assert.equal(stage.querySelector('.adv-voice-display').classList.contains('is-hidden'), true);
    assert.equal(app.player.state, 'input');
    assert.equal(app.player.isPresenting(), false);
    assert.equal(app.player.auto, false);
    assert.equal(stage.querySelector('.adv-player-input-wrap').classList.contains('is-hidden'), false);
    assert.equal(stage.querySelector('.adv-player-send-btn').disabled, false);

    clock.tick(10000);
    await microtasks();
    assert.deepEqual(audio.played.map(item => item.index), [0], 'lines 1 and 2 never play after stop');

    const storedAssistant = session.messages.find(msg => msg.role === 'assistant');
    assert.deepEqual(storedAssistant?.lines?.map(l => l.zh), ['第1句。', '第2句。', '第3句。']);
    app.action('log');
    const logAssistantTexts = [...app.backlog.element.querySelectorAll('.adv-log-entry.is-assistant')]
      .map(el => el.querySelector('.adv-log-primary').textContent);
    assert.deepEqual(logAssistantTexts, ['第1句。', '第2句。', '第3句。']);
    app.action('close_overlay');

    // 2. When stream is still open, stop still cancels the live stream and stops playback
    assert.equal(controller.send('再来一轮'), true);
    await tick();
    const openTurn = stream.requests[1];
    await openTurn.event('line', { index: 0, zh: '未完第一句。', ja: '途中1。', emotion: 'gentle', act: {} });
    await openTurn.event('line_audio', {
      line: 0,
      status: 'ready',
      chunks: [{ index: 0, line: 0, audio_url: '/audio/turn2_0.wav', sentence: '途中1。' }],
    });
    assert.equal(controller.busy, true);
    assert.equal(openTurn.options.signal.aborted, false);
    assert.equal(audio.played.length, 2);
    const stoppedBeforeOpenStop = audio.stopped.length;

    triggerStop();
    await microtasks();

    assert.equal(openTurn.options.signal.aborted, true, 'open stream is cancelled');
    assert.equal(controller.busy, false);
    assert.equal(audio.stopped.length, stoppedBeforeOpenStop + 1);
    assert.equal(app.player.state, 'input');
    assert.equal(stage.querySelector('.adv-player-send-btn').disabled, false);
    const assistantReplies = session.messages.filter(msg => msg.role === 'assistant');
    assert.equal(assistantReplies.length, 2);
    assert.deepEqual(assistantReplies[1].lines?.map(l => l.zh), ['未完第一句。']);
  });
}

for (const c of [
  { label: 'visible', hide: false, around: [] },
  { label: 'hidden then unhidden', hide: true, around: ['h'] },
]) {
  test(`X during a reply error keeps the error box and language: ${c.label}`, t => {
    const h = setup(t, { voice: false }); h.start(); h.line(0);
    h.clock.tick(2000); h.done('error');
    const stage = h.app.stage.stage, q = s => stage.querySelector(s);
    const language = h.sessions[0].settings.advPrimaryLanguage;
    for (const key of c.around) stage.dispatchEvent({ type: 'keydown', key });
    assert.equal(h.app.player.hidden, c.hide); assert.equal(h.app.player.state, 'error');
    stage.dispatchEvent({ type: 'keydown', key: 'x' });
    for (const key of c.around) stage.dispatchEvent({ type: 'keydown', key });
    assert.equal(h.app.player.hidden, false); assert.equal(h.app.player.state, 'error');
    assert.equal(q('.adv-speech-view').classList.contains('is-hidden'), true);
    assert.equal(q('.adv-error-wrap').classList.contains('is-hidden'), false);
    assert.equal(h.sessions[0].settings.advPrimaryLanguage, language);
  });
}

test('settings preview, cancel, and save during a reply error keep the error box', t => {
  const h = setup(t, { voice: false }); h.start(); h.line(0);
  h.clock.tick(2000); h.done('error');
  const stage = h.app.stage.stage, q = s => stage.querySelector(s);
  const primary = h.app.configPanel.controls.advPrimaryLanguage;
  stage.dispatchEvent({ type: 'keydown', key: 'F8' });
  assert.equal(h.app.player.state, 'suspended');
  primary.value = 'ja'; primary.dispatchEvent({ type: 'change' });
  assert.equal(q('.adv-speech-view').classList.contains('is-hidden'), true);
  stage.querySelector('.adv-config-btn-cancel').click();
  assert.equal(h.app.player.state, 'error');
  assert.equal(q('.adv-speech-view').classList.contains('is-hidden'), true);
  assert.equal(q('.adv-error-wrap').classList.contains('is-hidden'), false);
  stage.dispatchEvent({ type: 'keydown', key: 'F8' });
  primary.value = 'ja'; primary.dispatchEvent({ type: 'change' });
  stage.querySelector('.adv-config-btn-save').click();
  assert.equal(h.app.player.state, 'error');
  assert.equal(h.sessions[0].settings.advPrimaryLanguage, 'ja');
  assert.equal(q('.adv-speech-view').classList.contains('is-hidden'), true);
  assert.equal(q('.adv-error-wrap').classList.contains('is-hidden'), false);
});
// r67 R6 / v3.4: the reply text is all in while the last line's voice is still being made.
test('voice tail: the player can write and send right away to skip tail voice, or keep the draft if it settles', async t => {
  const stream = fakeChatStream();
  const { app, controller } = mountConversationAdv(t, { settings: { advTextIntervalMs: 0 }, fetch: stream.fetch });
  assert.equal(controller.send('说两句'), true);
  await tick();
  const reply = stream.requests[0];
  await reply.event('line', { index: 0, zh: '第一句', ja: '一つ目', emotion: 'gentle', act: {} });
  await reply.event('line_audio', { line: 0, status: 'failed', chunks: [] });
  app.action('advance');
  assert.equal(app.player.state, 'waiting_line', 'before the frame the stage still shows the dots');

  await reply.event('progress', { stage: 'voice' });
  assert.equal(app.player.state, 'input');
  const input = app.textbox.inputElement;
  const sendBtn = app.stage.stage.querySelector('.adv-player-send-btn');
  assert.equal(sendBtn.disabled, false, 'sending is enabled in the voice tail');
  assert.equal(input.placeholder, '语音还在准备，可直接发送下一句（发送将跳过剩余语音）');
  assert.equal(sendBtn.title, '发送并跳过剩余语音 (Enter)');
  input.value = '下一句先写好';

  // If the player waits and the reply settles before they send, the draft survives and normal chrome returns.
  await reply.onEnd('第一句', { message_id: 11, japanese: '一つ目', lines: [
    { index: 0, zh: '第一句', ja: '一つ目', emotion: 'gentle', act: {}, audio: { status: 'failed', chunks: [] } },
  ] });
  for (let i = 0; i < 10 && controller.busy; i++) await tick();
  assert.equal(controller.busy, false);
  assert.equal(sendBtn.disabled, false);
  assert.equal(sendBtn.title, '发送 (Enter)');
  assert.equal(input.value, '下一句先写好', 'the draft survives the reply settling');
  input.dispatchEvent({ type: 'keydown', key: 'Enter' });
  await tick();
  assert.equal(stream.requests.length, 2);
  assert.equal(stream.requests[1].interrupt_voice_tail, undefined, 'settled turn does not flag tail interrupt');

  // Sending directly while in the voice tail interrupts Turn 2's tail and starts Turn 3 immediately.
  const second = stream.requests[1];
  await second.event('line', { index: 0, zh: '第二轮台词', ja: '二回目', emotion: 'gentle', act: {} });
  await second.event('line_audio', { line: 0, status: 'failed', chunks: [] });
  app.action('advance');
  await second.event('progress', { stage: 'voice' });
  assert.equal(app.player.state, 'input');
  assert.equal(sendBtn.disabled, false);
  input.value = '直接打断尾句发送';
  input.dispatchEvent({ type: 'keydown', key: 'Enter' });
  await tick();
  assert.equal(stream.requests.length, 3);
  assert.equal(stream.requests[2].prompt, '直接打断尾句发送');
  assert.equal(stream.requests[2].interrupt_voice_tail, true);
});

test('a reply finishing leaves focus alone in the embedded experience settings page', t => {
  // The settings center shows this page inside its own dialog, which owns focus there.
  const h = setup(t, { deps: doc => {
    const host = doc.createElement('div'); doc.body.appendChild(host);
    return { readingSettingsContainer: host, onOpenReadingSettings: undefined };
  } });
  h.start(); h.line(0);
  h.overlay(true);
  h.app.configPanel.open();
  const footerSave = h.doc.createElement('button'); h.doc.body.appendChild(footerSave);
  footerSave.focus();
  h.done();
  assert.ok(h.doc.activeElement === footerSave, `focus moved to ${h.doc.activeElement?.id || h.doc.activeElement?.tagName}`);
});

test('hiding the window lets a replay finish, then holds AUTO until it is shown again', async t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0, advAutoBaseMs: 0, advAutoPerCharMs: 0 } });
  h.start(); h.line(); h.line(1); h.audioEvent(); h.done();
  h.voiceMode(true);
  h.app.action('auto'); h.app.action('replay_voice');
  assert.equal(h.audio.played.length, 1);
  const stopped = h.audio.stopped.length;
  h.app.action('hide');
  assert.equal(h.audio.stopped.length, stopped, 'hiding does not stop the replay');
  h.endVoice('ended'); await microtasks(); h.clock.tick(5000);
  assert.equal(h.app.player.currentIndex, 0, 'AUTO waits while the window is hidden');
  h.app.action('unhide');
  h.clock.tick(1200); assert.equal(h.app.player.currentIndex, 1);
});

test('hidden window ignores A, F and Ctrl so voice and replay finish without skipping', async t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0 } });
  const stage = h.app.stage.stage;
  h.start(); h.line(0); h.line(1); h.audioEvent(0); h.audioEvent(1); h.done();
  const stopped = h.audio.stopped.length;
  h.app.action('hide');
  stage.dispatchEvent({ type: 'keydown', key: 'a' }); assert.equal(h.app.player.auto, false);
  stage.dispatchEvent({ type: 'keydown', key: 'f' }); h.app.player.setSkip(true); h.clock.tick(1000);
  assert.equal(h.audio.stopped.length, stopped);
  assert.equal(h.app.player.currentIndex, 0); assert.equal(h.app.player.skip, false);
  h.endVoice('ended'); await microtasks();
  h.app.action('unhide'); h.app.action('replay_voice'); h.app.action('hide');
  stage.dispatchEvent({ type: 'keydown', key: 'Control' }); h.clock.tick(1000);
  assert.equal(h.audio.stopped.length, stopped); assert.equal(h.app.player.currentIndex, 0);
});

test('hiding cancels a pending advance when interruptVoice is off', async t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0, advInterruptVoice: false } });
  h.start(); h.line(0); h.line(1); h.audioEvent(0); h.audioEvent(1); h.done();
  h.app.action('advance'); h.app.action('hide');
  h.endVoice('ended'); await microtasks();
  assert.equal(h.app.player.currentIndex, 0);
  h.app.action('unhide'); assert.equal(h.app.player.currentIndex, 0);
  h.app.action('advance'); assert.equal(h.app.player.currentIndex, 1);
});

test('hiding while waiting for a line or after cancel still restores with H and right-click', t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } });
  const stage = h.app.stage.stage;
  h.start('t1'); h.line(0); h.app.action('advance'); h.app.action('hide'); h.done();
  assert.equal(h.app.player.state, 'waiting_line');
  stage.dispatchEvent({ type: 'keydown', key: 'h' });
  assert.equal(h.app.player.hidden, false); assert.equal(h.app.player.state, 'input');
  h.start('t2'); h.line(0); h.app.action('hide'); h.done('cancelled');
  assert.equal(h.app.player.state, 'input');
  stage.dispatchEvent({ type: 'contextmenu' }); assert.equal(h.app.player.hidden, false);
});

test('higher affection makes the portrait blush more readily, from the saved level and after each turn', async t => {
  const payload = portrait();
  payload.faces.smile.blush = 'smile_blush';
  payload.sprites.uniform.smile_blush = { file: '/blush.png', width: 800, height: 1600 };
  const asked = [];
  const h = setup(t, { voice: false, loadPortrait: async () => payload, loadAffection: async id => { asked.push(id); return 2; } });
  await microtasks(); h.loads.forEach(load => load.resolve()); await microtasks(); h.flush();
  assert.deepEqual(asked, [1], 'the saved level is read for the shown character');
  const shown = async () => { h.loads.forEach(load => load.resolve()); await microtasks(); h.flush(); return h.app.sprite.getLastCommitted(); };

  h.start('turn_0'); h.line(0, { emotion: 'shy' });
  assert.equal((await shown()).faceUrl, '/blush.png', 'level 2 already blushes on a shy line');
  h.line(1, { emotion: 'gentle' });
  h.app.action('advance'); h.app.action('advance');
  assert.equal((await shown()).faceUrl, '/art.png', 'a gentle line needs level 3');
  h.controller.busy = false;
  h.emit('done', { originId: h.sessions[0].id, message: { id: 'turn_0', content: '你好' },
    meta: { affection: { score: 45, level: 3, points_earned: 2 } } });

  h.start('turn_1'); h.line(0, { emotion: 'gentle' });
  assert.equal((await shown()).faceUrl, '/blush.png', 'the level the turn reached applies to the next reply');
});

test('late loadAffection repaints initial portrait and survives portrait refresh', async t => {
  const payload = portrait();
  payload.faces.smile.blush = 'smile_blush';
  payload.sprites.uniform.smile_blush = { file: '/blush.png', width: 800, height: 1600 };
  let resolveAffection, portraitCalls = 0;
  const h = setup(t, { voice: false,
    loadPortrait: async () => { portraitCalls++; return payload; },
    loadAffection: () => new Promise(resolve => { resolveAffection = resolve; }) });
  await microtasks(); assert.equal(portraitCalls, 1);
  h.loads.splice(0).forEach(load => load.reject(new Error('expired')));
  await microtasks(); assert.equal(portraitCalls, 2);
  h.loads.splice(0).forEach(load => load.resolve()); await microtasks(); h.flush();
  assert.equal(h.app.sprite.getLastCommitted().faceUrl, '/art.png');
  resolveAffection(3); await microtasks();
  h.loads.splice(0).forEach(load => load.resolve()); await microtasks(); h.flush();
  assert.equal(h.app.sprite.getLastCommitted().faceUrl, '/blush.png');
});

test('done affection aborts and supersedes an older in-flight loadAffection', async t => {
  const payload = portrait();
  payload.faces.smile.blush = 'smile_blush';
  payload.sprites.uniform.smile_blush = { file: '/blush.png', width: 800, height: 1600 };
  let resolveAffection, affSignal;
  const h = setup(t, { voice: false, loadPortrait: async () => payload,
    loadAffection: (_id, opts) => { affSignal = opts?.signal; return new Promise(resolve => { resolveAffection = resolve; }); } });
  await microtasks(); h.loads.splice(0).forEach(load => load.resolve()); await microtasks(); h.flush();
  h.start('turn_0'); h.line(0, { emotion: 'gentle' });
  h.controller.busy = false;
  h.emit('done', { originId: h.sessions[0].id, message: { id: 'turn_0', content: '你好' },
    meta: { affection: { score: 45, level: 3, points_earned: 2 } } });
  assert.equal(affSignal?.aborted, true);
  resolveAffection(2); await microtasks();
  h.start('turn_1'); h.line(0, { emotion: 'gentle' });
  h.loads.splice(0).forEach(load => load.resolve()); await microtasks(); h.flush();
  assert.equal(h.app.sprite.getLastCommitted().faceUrl, '/blush.png');
});

test('stage voice_mode button reflects current voice on/off state in visible text', t => {
  const h = setup(t, { voice: true });
  const btn = h.app.stage.stage.querySelector('.adv-app-tools').querySelectorAll('button').find(b => b.dataset.action === 'voice_mode');
  assert.equal(btn.textContent, '语音：开');
  assert.equal(btn.getAttribute('aria-pressed'), 'true');
  btn.click();
  assert.equal(btn.textContent, '语音：关');
  assert.equal(btn.getAttribute('aria-pressed'), 'false');
  btn.click();
  assert.equal(btn.textContent, '语音：开');
  assert.equal(btn.getAttribute('aria-pressed'), 'true');
});

test('重播 and F9 stay silent and disabled while voice is off, like LOG and home', async t => {
  const h = setup(t);
  const replayBtn = h.app.stage.stage.querySelector('.adv-qm-btn-voice');
  h.start(); h.line(); h.audioEvent(); h.done();
  h.clock.tick(1000); h.endVoice('ended'); await microtasks();
  assert.equal(h.audio.played.length, 1);
  assert.equal(replayBtn.disabled, false);
  h.app.action('voice_mode');
  assert.equal(replayBtn.disabled, true, 'stage 语音：关 disables 重播');
  h.app.action('replay_voice'); await microtasks();
  h.app.stage.stage.dispatchEvent({ type: 'keydown', key: 'F9' }); await microtasks();
  assert.equal(h.audio.played.length, 1, 'no replay while voice is off');
  h.app.action('voice_mode');
  assert.equal(replayBtn.disabled, false);
  h.voiceMode(false);
  assert.equal(replayBtn.disabled, true, 'the global voice switch disables 重播 too');
  h.voiceMode(true);
  assert.equal(replayBtn.disabled, false);
  h.app.action('replay_voice'); await microtasks();
  assert.equal(h.audio.played.length, 2, 'voice back on replays the line');
});

test('new line 0 after unmatched close replaces draft stage text, voice, and extra lines', async t => {
  const stream = fakeChatStream();
  const { app, audio, controller, session } = mountConversationAdv(t, {
    holdAudio: true, settings: { advTextIntervalMs: 0 }, fetch: stream.fetch,
  });
  controller.send('你好'); await tick();
  const reply = stream.requests[0];
  const draft = { index: 0, line: 0, audio_url: '/audio/draft0.wav', sentence: '下書き1。' };
  await reply.event('line', { index: 0, zh: '草稿第一句', ja: '下書き1。', emotion: 'gentle', act: {} });
  await reply.event('audio_chunk', draft);
  await reply.event('line_audio', { line: 0, status: 'ready', chunks: [draft] });
  await reply.event('line', { index: 1, zh: '草稿第二句', ja: '下書き2。', emotion: 'gentle', act: {} });

  const official = { index: 1, line: 0, audio_url: '/audio/official0.wav', sentence: 'こんにちは。' };
  await reply.event('line', { index: 0, zh: '你好呀', ja: 'こんにちは。', emotion: 'happy', act: {} });
  await reply.event('audio_chunk', official);
  await reply.event('line_audio', { line: 0, status: 'ready', chunks: [official] });
  await reply.onEnd('你好呀', { japanese: 'こんにちは。', reply_format: 'lines', chunks: [official],
    lines: [{ index: 0, zh: '你好呀', ja: 'こんにちは。', emotion: 'happy', act: {}, audio: { status: 'ready', chunks: [official] } }] });
  for (let i = 0; i < 10 && controller.busy; i++) await tick();

  assert.ok(audio.stopped.length >= 1);
  assert.deepEqual(audio.played.at(-1).urls, ['/audio/official0.wav']);
  assert.equal(app.stage.stage.querySelector('.adv-primary-text').textContent, '「你好呀」');
  const saved = session.messages.find(m => m.role === 'assistant');
  assert.deepEqual(saved.audioUrls, ['/audio/official0.wav']);
  assert.deepEqual(saved.lines.map(l => l.zh), ['你好呀']);
  app.action('advance');
  assert.equal(app.player.state, 'input');
});

test('a mouse click on a quick menu button hands focus back to the stage, so Space advances instead of pressing it again', async t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } });
  const doc = globalThis.document;
  const stage = h.app.stage.stage;
  const autoBtn = stage.querySelector('.adv-qm-btn-auto');

  h.start();
  h.line(0, { zh: '第一句。' });
  h.line(1, { zh: '第二句。' });
  h.line(2, { zh: '第三句。' });
  h.done();
  await microtasks();
  assert.equal(h.app.player.currentIndex, 0);

  // A mouse press focuses the button, then clicks it (detail counts the clicks).
  autoBtn.focus();
  autoBtn.dispatchEvent({ type: 'click', button: 0, detail: 1 });
  assert.equal(h.app.player.auto, true);
  assert.equal(doc.activeElement, stage, 'focus goes back to the stage');

  // Space now reaches the stage as an advance, not as a second press of AUTO.
  doc.activeElement.dispatchEvent({ type: 'keydown', key: ' ' });
  assert.equal(h.app.player.currentIndex, 1);
  assert.equal(h.app.player.auto, true);

  // A keyboard press (detail 0) keeps focus on the button the player tabbed to.
  autoBtn.focus();
  autoBtn.dispatchEvent({ type: 'click', button: 0, detail: 0 });
  assert.equal(h.app.player.auto, false);
  assert.equal(doc.activeElement, autoBtn);

  // The voice switch beside the quick menu does the same.
  const voiceSwitch = stage.querySelectorAll('button').find(button => button.dataset.action === 'voice_mode');
  voiceSwitch.focus();
  voiceSwitch.dispatchEvent({ type: 'click', button: 0, detail: 1 });
  assert.equal(doc.activeElement, stage);
});

test('a mouse click on the quick menu model status button hands focus to the stage before opening model settings', async t => {
  const focusWhenOpened = [];
  const h = setup(t, {
    voice: false,
    settings: { advTextIntervalMs: 0 },
    deps: doc => ({
      onModelSettings: () => {
        focusWhenOpened.push(doc.activeElement);
      },
    }),
  });
  const doc = globalThis.document;
  const stage = h.app.stage.stage;
  const statusBtn = stage.querySelector('.adv-qm-status');

  h.start();
  h.line(0, { zh: '第一句。' });
  h.line(1, { zh: '第二句。' });
  h.done();
  await microtasks();

  // Mouse click hands focus to the stage before the modal records previousFocus.
  statusBtn.focus();
  statusBtn.dispatchEvent({ type: 'click', button: 0, detail: 1 });
  assert.ok(focusWhenOpened[0] === stage, 'focus moves to stage before opening model settings');
  assert.ok(doc.activeElement === stage);

  // Keyboard activation (detail 0) keeps focus on the model status button.
  statusBtn.focus();
  statusBtn.dispatchEvent({ type: 'click', button: 0, detail: 0 });
  assert.ok(focusWhenOpened[1] === statusBtn);
  assert.ok(doc.activeElement === statusBtn);
});

test('a pose stored in the session sticks after a reload and a session switch', async t => {
  const layer = file => ({ canvas: 'base', file, rect: { x: 0, y: 0, width: 800, height: 1600 }, z: 0 });
  const look = (pose, faces) => ({ pose, outfit: 'uniform', body: [`body_${pose}`], defaultFace: 'smile',
    crop: { left: 0, top: 0, width: 800, height: 1600 }, faceRect: { x: 200, y: 100, width: 400, height: 400 },
    headAnchor: { x: 400, y: 100 }, faces: Object.fromEntries(faces.map(id => [id, { layers: [`face_${id}`] }])) });
  const payload = { version: 3, enabled: true, defaultCostume: 'uniform', default_pose: 'a',
    costumes: [{ id: 'uniform', name: '制服' }], poses: { a: {}, b: {} }, canvases: { base: { width: 800, height: 1600 } },
    layers: { body_a: layer('/a.png'), body_b: layer('/b.png'), face_smile: layer('/smile.png'), face_wink: layer('/wink.png') },
    faces: { smile: { primary: 'gentle' }, wink: { primary: 'happy' } },
    looks: { 'a/uniform': look('a', ['smile']), 'b/uniform': look('b', ['smile', 'wink']) },
    expression_sets: { gentle: [{ id: 'smile' }] } };
  const stored = { id: 'reply_0', role: 'assistant', content: '哼。', lines: [
    { index: 0, zh: '哼。', ja: 'ふん。', emotion: 'gentle', act: { pose: 'b' } },
    { index: 1, zh: '才不是。', ja: '違う。', emotion: 'gentle', act: {} },
  ] };
  const h = setup(t, { voice: false, loadPortrait: async () => payload, messages: [[{ id: 'user_0', role: 'user', content: '问题' }, stored]] });
  const shown = async () => { h.loads.splice(0).forEach(load => load.resolve()); await microtasks(); h.flush(); return h.app.sprite.getLastCommitted(); };
  await microtasks();
  assert.equal((await shown()).lookKey, 'b/uniform', 'the page opens in the pose the server carries');
  h.start(); h.line(0, { act: { face: 'wink' } });
  const reply = await shown();
  assert.equal(reply.lookKey, 'b/uniform'); assert.equal(reply.state.face, 'wink', 'a face only pose b has is drawn');
  h.done();
  h.switchSession(1); await microtasks();
  assert.equal((await shown()).lookKey, 'a/uniform', 'a session without a stored pose opens in the default pose');
  h.switchSession(0); await microtasks();
  assert.equal((await shown()).lookKey, 'b/uniform', 'switching back restores the stored pose');
});

test('a stored pose loaded after the first paint updates the idle stage without overriding a live turn', async t => {
  const layer = file => ({ canvas: 'base', file, rect: { x: 0, y: 0, width: 800, height: 1600 }, z: 0 });
  const look = (pose, faces) => ({ pose, outfit: 'uniform', body: [`body_${pose}`], defaultFace: 'smile',
    crop: { left: 0, top: 0, width: 800, height: 1600 }, faceRect: { x: 200, y: 100, width: 400, height: 400 },
    headAnchor: { x: 400, y: 100 }, faces: Object.fromEntries(faces.map(id => [id, { layers: [`face_${id}`] }])) });
  const payload = { version: 3, enabled: true, defaultCostume: 'uniform', default_pose: 'a',
    costumes: [{ id: 'uniform', name: '制服' }], poses: { a: {}, b: {} }, canvases: { base: { width: 800, height: 1600 } },
    layers: { body_a: layer('/a.png'), body_b: layer('/b.png'), face_smile: layer('/smile.png'), face_wink: layer('/wink.png') },
    faces: { smile: { primary: 'gentle' }, wink: { primary: 'happy' } },
    looks: { 'a/uniform': look('a', ['smile']), 'b/uniform': look('b', ['smile', 'wink']) },
    expression_sets: { gentle: [{ id: 'smile' }] } };
  const stored = { id: 'reply_0', role: 'assistant', content: '哼。', lines: [
    { index: 0, zh: '哼。', ja: 'ふん。', emotion: 'gentle', act: { pose: 'b' } },
  ] };
  const h = setup(t, { voice: false, loadPortrait: async () => payload });
  const shown = async () => { h.loads.splice(0).forEach(load => load.resolve()); await microtasks(); h.flush(); return h.app.sprite.getLastCommitted(); };
  await microtasks();
  assert.equal((await shown()).lookKey, 'a/uniform');

  // Switch to a session whose history has not been fetched yet (main.js switchSession / sync).
  h.switchSession(1); await microtasks();
  assert.equal((await shown()).lookKey, 'a/uniform', 'paints the default pose while history is still loading');

  // Server history arrives and main.js calls fullRender() -> advApp.update().
  h.sessions[1].messages = [{ id: 'user_0', role: 'user', content: '问题' }, stored];
  h.app.update(); await microtasks();
  assert.equal((await shown()).lookKey, 'b/uniform', 'late-arriving history restores the stored pose before the next reply');

  // The next reply omits pose and uses a pose-b-only face; a later line switching back to a is not overwritten by update().
  h.start(); h.line(0, { act: { face: 'wink' } });
  const firstLine = await shown();
  assert.equal(firstLine.lookKey, 'b/uniform'); assert.equal(firstLine.state.face, 'wink');
  h.line(1, { act: { pose: 'a' } });
  h.app.action('advance');
  h.app.action('advance');
  assert.equal((await shown()).lookKey, 'a/uniform');
  h.app.update(); await microtasks();
  assert.equal((await shown()).lookKey, 'a/uniform', 'update() during a live turn keeps the turn pose');
  h.done();
});

test('lines received before a max-length cut stay on stage with their voice', async t => {
  const stream = fakeChatStream();
  const { app, controller, audio, endVoice } = mountConversationAdv(t, {
    holdAudio: true, settings: { advTextIntervalMs: 0 }, fetch: stream.fetch,
  });
  assert.equal(controller.send('讲个长故事'), true);
  await tick();
  const reply = stream.requests[0];
  const line = i => ['line', { index: i, zh: `第${i}句。`, ja: `${i}番目の台詞です。`, emotion: 'gentle', act: {} }];
  const voiced = i => ['line_audio', { line: i, status: 'ready',
    chunks: [{ index: i, line: i, audio_url: `/audio/chunk_${i}.wav`, sentence: `${i}番目の台詞です。` }] }];
  await reply.packet([line(0), voiced(0)]);
  await microtasks();
  assert.equal(app.player.currentIndex, 0);
  assert.deepEqual(audio.played.map(item => item.index), [0]);
  // The model kept writing while line 0 was spoken, then hit 最大生成长度.
  await reply.packet([line(1), voiced(1), line(2), voiced(2), ['error', {
    error: '模型输出达到最大长度限制，回复未能完整生成。', error_code: 'stream_truncated_on_length',
    diagnostic_code: 'STREAM_TRUNCATED_ON_LENGTH', status_code: 200,
    summary_zh: '模型输出达到最大长度限制，回复未完整生成',
    action_zh: '建议在「角色与会话 → 对话高级参数」中调大「最大生成长度」。',
  }]]);
  for (let i = 0; i < 5; i++) await tick();
  await microtasks();
  assert.equal(controller.busy, false);
  assert.deepEqual(audio.stopped, [], 'line 0 keeps speaking');
  assert.notEqual(app.player.state, 'error');
  assert.equal(app.stage.stage.querySelector('.adv-error-wrap').classList.contains('is-hidden'), true);
  endVoice('ended');
  await microtasks();
  for (const index of [1, 2]) {
    app.action('advance');
    await microtasks();
    assert.equal(app.player.currentIndex, index);
    assert.deepEqual(audio.played.at(-1).urls, [`/audio/chunk_${index}.wav`]);
    endVoice('ended');
    await microtasks();
  }
  app.action('advance');
  assert.equal(app.player.state, 'input');
});

test('lines logged while the player types away still carry their pose to the stage', async t => {
  const layer = file => ({ canvas: 'base', file, rect: { x: 0, y: 0, width: 800, height: 1600 }, z: 0 });
  const look = (pose, faces) => ({ pose, outfit: 'uniform', body: [`body_${pose}`], defaultFace: 'smile',
    crop: { left: 0, top: 0, width: 800, height: 1600 }, faceRect: { x: 200, y: 100, width: 400, height: 400 },
    headAnchor: { x: 400, y: 100 }, faces: Object.fromEntries(faces.map(id => [id, { layers: [`face_${id}`] }])) });
  const payload = { version: 3, enabled: true, defaultCostume: 'uniform', default_pose: 'a',
    costumes: [{ id: 'uniform', name: '制服' }], poses: { a: {}, b: {} }, canvases: { base: { width: 800, height: 1600 } },
    layers: { body_a: layer('/a.png'), body_b: layer('/b.png'), face_smile: layer('/smile.png'), face_wink: layer('/wink.png') },
    faces: { smile: { primary: 'gentle' }, wink: { primary: 'happy' } },
    looks: { 'a/uniform': look('a', ['smile']), 'b/uniform': look('b', ['smile', 'wink']) },
    expression_sets: { gentle: [{ id: 'smile' }] } };
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 }, loadPortrait: async () => payload });
  const shown = async () => { h.loads.splice(0).forEach(load => load.resolve()); await microtasks(); h.flush(); return h.app.sprite.getLastCommitted(); };
  await microtasks();
  assert.equal((await shown()).lookKey, 'a/uniform');
  // Reply: line 0 plain, line 1 sits down (pose b). The player starts typing while line 0 shows.
  h.start('turn_1');
  h.line(0, {});
  assert.equal((await shown()).lookKey, 'a/uniform');
  h.app.action('input');
  const input = h.app.textbox.inputElement;
  input.value = '等等'; input.dispatchEvent({ type: 'compositionstart' }); input.dispatchEvent({ type: 'compositionend' });
  assert.equal(h.app.player.state, 'input');
  h.line(1, { act: { pose: 'b' } });
  // The saved reply, as the server stores it: its last pose is b, which the next reply starts from.
  h.sessions[0].messages.push({ id: 'turn_1', role: 'assistant', content: 'x', lines: [
    { index: 0, zh: '你好世界。', ja: 'こんにちは。', emotion: 'gentle', act: {} },
    { index: 1, zh: '你好世界。', ja: 'こんにちは。', emotion: 'gentle', act: { pose: 'b' } }] });
  h.done(); await shown();
  // Next reply: no pose (server keeps b) and a face only pose b has, which the server accepts.
  h.start('turn_2');
  h.line(0, { act: { face: 'wink' } });
  const next = await shown();
  assert.equal(next.lookKey, 'b/uniform', 'the stage should be in the pose the server carries');
  assert.equal(next.state.face, 'wink');
});

test('stopping a reply carries the pose of its unread lines to the next reply', async t => {
  const layer = file => ({ canvas: 'base', file, rect: { x: 0, y: 0, width: 800, height: 1600 }, z: 0 });
  const look = (pose, faces) => ({ pose, outfit: 'uniform', body: [`body_${pose}`], defaultFace: 'smile',
    crop: { left: 0, top: 0, width: 800, height: 1600 }, faceRect: { x: 200, y: 100, width: 400, height: 400 },
    headAnchor: { x: 400, y: 100 }, faces: Object.fromEntries(faces.map(id => [id, { layers: [`face_${id}`] }])) });
  const payload = { version: 3, enabled: true, defaultCostume: 'uniform', default_pose: 'a',
    costumes: [{ id: 'uniform', name: '制服' }], poses: { a: {}, b: {} }, canvases: { base: { width: 800, height: 1600 } },
    layers: { body_a: layer('/a.png'), body_b: layer('/b.png'), face_smile: layer('/smile.png'), face_wink: layer('/wink.png') },
    faces: { smile: { primary: 'gentle' }, wink: { primary: 'happy' } },
    looks: { 'a/uniform': look('a', ['smile']), 'b/uniform': look('b', ['smile', 'wink']) },
    expression_sets: { gentle: [{ id: 'smile' }] } };
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 }, loadPortrait: async () => payload });
  const shown = async () => { h.loads.splice(0).forEach(load => load.resolve()); await microtasks(); h.flush(); return h.app.sprite.getLastCommitted(); };
  await microtasks();
  assert.equal((await shown()).lookKey, 'a/uniform');
  // Reply: line 0 plain, line 1 sits down (pose b) and arrives while line 0 is still on stage.
  h.start('turn_1');
  h.line(0, {});
  assert.equal((await shown()).lookKey, 'a/uniform');
  h.line(1, { act: { pose: 'b' } });
  // 停止 while the stream is open: the controller ends the turn as cancelled at once, and the
  // server saves both lines, so the next reply starts from pose b.
  h.controller.stop = () => {
    h.sessions[0].messages.push({ id: 'turn_1_saved', role: 'assistant', content: 'x', lines: [
      { index: 0, zh: '你好世界。', ja: 'こんにちは。', emotion: 'gentle', act: {} },
      { index: 1, zh: '你好世界。', ja: 'こんにちは。', emotion: 'gentle', act: { pose: 'b' } }] });
    h.done('cancelled');
  };
  h.app.action('stop');
  assert.equal(h.app.player.state, 'input');
  // Next reply: no pose (server keeps b) and a face only pose b has, which the server accepts.
  h.start('turn_2');
  h.line(0, { act: { face: 'wink' } });
  const next = await shown();
  assert.equal(next.lookKey, 'b/uniform', 'the stage should be in the pose the server carries');
  assert.equal(next.state.face, 'wink');
});

test('a reply that replaces a draft starts from the pose the turn began in, not the draft pose', async t => {
  const layer = file => ({ canvas: 'base', file, rect: { x: 0, y: 0, width: 800, height: 1600 }, z: 0 });
  const look = pose => ({ pose, outfit: 'uniform', body: [`body_${pose}`], defaultFace: 'smile',
    crop: { left: 0, top: 0, width: 800, height: 1600 }, faceRect: { x: 200, y: 100, width: 400, height: 400 },
    headAnchor: { x: 400, y: 100 }, faces: { smile: { layers: ['face_smile'] } } });
  const payload = { version: 3, enabled: true, defaultCostume: 'uniform', default_pose: 'a',
    costumes: [{ id: 'uniform', name: '制服' }], poses: { a: {}, b: {} }, canvases: { base: { width: 800, height: 1600 } },
    layers: { body_a: layer('/a.png'), body_b: layer('/b.png'), face_smile: layer('/smile.png') },
    faces: { smile: { primary: 'gentle' } },
    looks: { 'a/uniform': look('a'), 'b/uniform': look('b') },
    expression_sets: { gentle: [{ id: 'smile' }] } };
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 }, loadPortrait: async () => payload });
  const shown = async () => { h.loads.splice(0).forEach(load => load.resolve()); await microtasks(); h.flush(); return h.app.sprite.getLastCommitted(); };
  await microtasks();
  assert.equal((await shown()).lookKey, 'a/uniform');
  h.start('turn_1');
  // A draft written before an unmatched </think> sits down; the stage shows it.
  h.line(0, { act: { pose: 'b' } });
  assert.equal((await shown()).lookKey, 'b/uniform');
  h.line(1, {});
  // The real reply starts again at line 0 without a pose; the server resets its pose to the
  // one the turn began with and saves only these lines.
  h.line(0, { zh: '正式回复。' });
  assert.equal((await shown()).lookKey, 'a/uniform', 'the discarded draft pose must not stay on stage');
});

test('lines received before the model connection drops stay on stage with their voice', async t => {
  const stream = fakeChatStream();
  const { app, controller, audio, endVoice } = mountConversationAdv(t, {
    holdAudio: true, settings: { advTextIntervalMs: 0 }, fetch: stream.fetch,
  });
  assert.equal(controller.send('讲个长故事'), true);
  await tick();
  const reply = stream.requests[0];
  const line = i => ['line', { index: i, zh: `第${i}句。`, ja: `${i}番目の台詞です。`, emotion: 'gentle', act: {} }];
  const voiced = i => ['line_audio', { line: i, status: 'ready',
    chunks: [{ index: i, line: i, audio_url: `/audio/chunk_${i}.wav`, sentence: `${i}番目の台詞です。` }] }];
  await reply.packet([line(0), voiced(0)]);
  await microtasks();
  assert.equal(app.player.currentIndex, 0);
  // The server holds a dropped-connection error until lines 1 and 2 are voiced, then sends
  // it while line 0 is still being spoken.
  await reply.packet([line(1), voiced(1), line(2), voiced(2), ['error', {
    error: '上游模型连接意外中断，回复未能完整结束。可以重新发送尝试重试。', error_code: 'stream_incomplete',
    diagnostic_code: 'STREAM_INCOMPLETE', status_code: 200,
  }]]);
  for (let i = 0; i < 5; i++) await tick();
  await microtasks();
  assert.equal(controller.busy, false);
  assert.deepEqual(audio.stopped, [], 'line 0 keeps speaking');
  assert.notEqual(app.player.state, 'error');
});

const layeredPack = () => {
  const rect = { x: 0, y: 0, width: 800, height: 1600 };
  const calibration = { crop: { left: 0, top: 0, width: 800, height: 1600 },
    faceRect: { x: 200, y: 0, width: 400, height: 450 }, headAnchor: { x: 400, y: 0 } };
  return { enabled: true, version: 3, defaultCostume: 'uniform', defaultPose: 'stand',
    costumes: [{ id: 'uniform', ...calibration }], outfits: { uniform: { name: '制服' } },
    poses: { stand: { name: '站', canvas: 'c' } }, canvases: { c: { width: 800, height: 1600 } },
    faces: { smile: { label: '微笑' }, cry: { label: '哭' } },
    expressionSets: { gentle: [{ id: 'smile', strength: 3 }], sad: [{ id: 'cry', strength: 3 }] },
    layers: {
      body: { canvas: 'c', file: '/body.png', rect, z: 0, opacity: 1 },
      f_smile: { canvas: 'c', file: '/smile.png', rect, z: 1, opacity: 1 },
      f_cry: { canvas: 'c', file: '/cry.png', rect, z: 1, opacity: 1 },
    },
    looks: { 'stand/uniform': { pose: 'stand', outfit: 'uniform', ...calibration, body: ['body'], defaultFace: 'smile',
      faces: { smile: { layers: ['f_smile'], eyesClosed: false }, cry: { layers: ['f_cry'], eyesClosed: false } } } },
  };
};

test('the art error notice clears once a later line paints again', async t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 }, loadPortrait: async () => layeredPack() });
  const settle = async () => {
    for (let i = 0; i < 6; i++) {
      for (const load of h.loads.splice(0)) (load.url === '/cry.png' ? load.reject(new Error('404')) : load.resolve());
      await microtasks(); h.flush(); await microtasks();
    }
  };
  await settle();
  const status = h.app.stage.stage.querySelector('.adv-art-status');
  assert.equal(status.hidden, true);
  h.start(); h.line(0, { emotion: 'sad' }); await settle();
  assert.equal(status.hidden, false, 'the missing face layer shows the notice');
  h.line(1, { emotion: 'gentle' }); h.app.action('advance'); await settle();
  assert.equal(h.app.player.currentIndex, 1);
  assert.equal(h.app.sprite.getLastCommitted().state.face, 'smile', 'the next line paints');
  assert.equal(status.hidden, true, 'a painted sprite must not keep saying it cannot be shown');
});

test('switching chats lets the old character fade out where it stands before the new one takes its spot', async t => {
  const h = setup(t, { art: true, deps: () => ({ random: () => 0.5 }) });
  await microtasks(); h.flush();
  const wrapper = h.app.stage.sprite.querySelector('.adv-sprite-staging');
  h.start(); h.line(0, { act: { move: 'closeup' } });
  h.line(1, { act: { move: 'left' } });
  h.app.action('advance'); h.app.action('advance');
  const staged = wrapper.style.transform;
  assert.match(staged, /scale\(1\.24\)/, 'the chat left the character in a closeup');
  // The sprite layer fades out over 125 ms before the next chat's art is swapped in.
  let fadeOut;
  h.app.stage.sprite.animate = (frames) => {
    const animation = { cancel() {}, finished: frames[0].opacity === 1
      ? new Promise(resolve => { fadeOut = resolve; }) : Promise.resolve() };
    return animation;
  };
  h.switchSession(1);
  assert.equal(wrapper.style.transform, staged, 'the leaving character does not snap to the new spot while still visible');
  fadeOut(); await microtasks();
  assert.match(wrapper.style.transform, /scale\(1\)/, 'once faded, the stage resets for the next chat');
  assert.doesNotMatch(wrapper.style.transform, /1\.24/);
});

const sceneLibrary = () => ({
  works: [{ id: 'cafe', name: '星光咖啡馆', default: 'cafe/stella' }],
  backgrounds: [
    {
      key: 'cafe/stella', work: 'cafe', id: 'stella', name: '咖啡店',
      variants: { day: '/bg/stella_day.webp', evening: '/bg/stella_eve.webp', night: '/bg/stella_night.webp' },
    },
    {
      key: 'cafe/park', work: 'cafe', id: 'park', name: '公园',
      variants: { day: '/bg/park_day.webp', evening: '/bg/park_eve.webp', night: '/bg/park_night.webp' },
    },
    {
      key: 'cafe/beach', work: 'cafe', id: 'beach', name: '海边',
      variants: { day: '/bg/beach_day.webp', evening: '/bg/beach_eve.webp', night: '/bg/beach_night.webp' },
    },
  ],
});

function visibleBgUrl(app) {
  const imgs = app.stage.background.querySelectorAll('.adv-bg-image');
  return imgs.find(img => img.classList.contains('is-visible'))?.src || '';
}

test('auto background mode crossfades to valid act.scene respecting time-of-day and ignores unknown scenes', async t => {
  const h = setup(t, {
    voice: false,
    character: { id: 1, name: '夏目', work: 'cafe' },
    settings: { advTextIntervalMs: 0, advBackground: '', advBgTime: 'evening' },
    deps: () => ({ fetchBackgrounds: async () => sceneLibrary() }),
  });
  const resolveAll = async () => {
    await microtasks();
    for (const load of h.loads.splice(0)) load.resolve();
    await microtasks();
  };
  await resolveAll();
  assert.equal(visibleBgUrl(h.app), '/bg/stella_eve.webp', 'auto starts on the work default at evening');

  h.start('turn_scene_1');
  h.line(0, { zh: '我们去公园散步吧。', act: { scene: 'cafe/park' } });
  await resolveAll();
  assert.equal(visibleBgUrl(h.app), '/bg/park_eve.webp', 'valid act.scene smoothly switches to park evening variant');

  // Unknown/hallucinated scene is silently ignored and preserves the active scene.
  h.line(1, { zh: '去火星看看。', act: { scene: 'cafe/mars' } });
  h.app.action('advance');
  await resolveAll();
  assert.equal(visibleBgUrl(h.app), '/bg/park_eve.webp', 'unknown act.scene must not clear or break current background');

  // Bare scene id resolves cleanly against the character work.
  h.line(2, { zh: '再去海边吹吹风。', act: { scene: 'beach' } });
  h.app.action('advance');
  await resolveAll();
  assert.equal(visibleBgUrl(h.app), '/bg/beach_eve.webp', 'bare scene id resolves within character work');

  // Switching time-of-day in bgPanel updates the active scene variant rather than resetting it.
  h.app.action('background');
  const nightBtn = h.app.stage.stage.querySelectorAll('.adv-bg-time').find(btn => btn.dataset.time === 'night');
  assert.ok(nightBtn, 'night time button must exist in bgPanel');
  nightBtn.click();
  await resolveAll();
  assert.equal(visibleBgUrl(h.app), '/bg/beach_night.webp', 'time-of-day switch applies to current scene');

  // Switching sessions resets the dynamic scene so Session A never leaks into Session B.
  h.switchSession(1);
  await resolveAll();
  assert.equal(visibleBgUrl(h.app), '/bg/stella_eve.webp', 'switching sessions returns to default background');
});

test('reopening a chat shows the place its story last went to, not the default', async t => {
  let messages = [];
  const h = setup(t, {
    voice: false,
    character: { id: 1, name: '夏目', work: 'cafe' },
    settings: { advTextIntervalMs: 0, advBackground: '', advBgTime: 'day' },
    deps: () => ({ fetchBackgrounds: async () => sceneLibrary() }),
  });
  const resolveAll = async () => {
    await microtasks();
    for (const load of h.loads.splice(0)) load.resolve();
    await microtasks();
  };
  await resolveAll();
  assert.equal(visibleBgUrl(h.app), '/bg/stella_day.webp');
  messages = [
    { id: 'u1', role: 'user', content: '去公园吧' },
    { id: 'a1', role: 'assistant', lines: [{ index: 0, zh: '到了。', act: { scene: 'cafe/park' } }, { index: 1, zh: '走走吧。', act: {} }] },
    { id: 'a2', role: 'assistant', lines: [{ index: 0, zh: '去火星。', act: { scene: 'cafe/mars' } }] },
    { id: 'a3', role: 'assistant', content: '没有分句的旧消息' },
  ];
  // History arrives after the first paint.
  h.sessions[0].messages = messages;
  h.app.update();
  await resolveAll();
  assert.equal(visibleBgUrl(h.app), '/bg/park_day.webp');

  // A stored line that has not been spoken yet must not move the stage ahead of the voice.
  h.start('turn_not_spoken_yet');
  h.sessions[0].messages = [...messages, { id: 'a4', role: 'assistant', lines: [{ index: 0, zh: '去海边。', act: { scene: 'cafe/beach' } }] }];
  h.app.update();
  await resolveAll();
  assert.equal(visibleBgUrl(h.app), '/bg/park_day.webp');
});

test('a place without a picture keeps the background and says so', async t => {
  const h = setup(t, {
    voice: false,
    character: { id: 1, name: '夏目', work: 'cafe' },
    settings: { advTextIntervalMs: 0, advBackground: '', advBgTime: 'day' },
    deps: () => ({ fetchBackgrounds: async () => sceneLibrary() }),
  });
  await microtasks();
  for (const load of h.loads.splice(0)) load.resolve();
  h.start('turn_place');
  h.line(0, { zh: '到水族馆了。', act: { place: '水族馆' } });
  await microtasks();
  assert.equal(visibleBgUrl(h.app), '/bg/stella_day.webp');
  assert.deepEqual(h.app.stageNotice.current, { kind: 'place', badge: '水族馆', title: '还没有这里的背景图，画面先不变' });
});

test('manually pinned background and none mode always ignore act.scene', async t => {
  // 1. Manually pinned background
  const pinned = setup(t, {
    voice: false,
    character: { id: 1, name: '夏目', work: 'cafe' },
    settings: { advTextIntervalMs: 0, advBackground: 'cafe/stella', advBgTime: 'day' },
    deps: () => ({ fetchBackgrounds: async () => sceneLibrary() }),
  });
  const resolveLoads = async h => {
    await microtasks();
    for (const load of h.loads.splice(0)) load.resolve();
    await microtasks();
  };
  await resolveLoads(pinned);
  assert.equal(visibleBgUrl(pinned.app), '/bg/stella_day.webp');

  pinned.start('turn_pinned');
  pinned.line(0, { zh: '去公园吧。', act: { scene: 'cafe/park' } });
  await resolveLoads(pinned);
  assert.equal(visibleBgUrl(pinned.app), '/bg/stella_day.webp', 'pinned background must never be overridden by act.scene');

  // 2. Background set to "none" (plain sky)
  const none = setup(t, {
    voice: false,
    character: { id: 1, name: '夏目', work: 'cafe' },
    settings: { advTextIntervalMs: 0, advBackground: 'none', advBgTime: 'day' },
    deps: () => ({ fetchBackgrounds: async () => sceneLibrary() }),
  });
  await resolveLoads(none);
  assert.equal(visibleBgUrl(none.app), '');

  none.start('turn_none');
  none.line(0, { zh: '去公园吧。', act: { scene: 'cafe/park' } });
  await resolveLoads(none);
  assert.equal(visibleBgUrl(none.app), '', 'none mode must keep plain sky and ignore act.scene');
});

test('offline demo mode ignores act.scene and keeps its fixed demo background untouched', async t => {
  const demo = setup(t, {
    voice: false,
    character: { id: 'demo_shiori', name: '澄川 栞', work: 'cafe' },
    settings: { advTextIntervalMs: 0, advBackground: '', advBgTime: 'evening' },
    deps: () => ({
      fetchBackgrounds: async () => sceneLibrary(),
      demoMode: { endMessage: '演示结束', onReplay: () => {}, onImportCharacter: () => {}, onExit: () => {} },
    }),
  });
  await microtasks();
  for (const load of demo.loads.splice(0)) load.resolve();
  await microtasks();
  assert.equal(visibleBgUrl(demo.app), '/bg/stella_eve.webp');

  demo.start('turn_demo');
  demo.line(0, { zh: '演示台词。', act: { scene: 'cafe/park' } });
  await microtasks();
  for (const load of demo.loads.splice(0)) load.resolve();
  await microtasks();
  assert.equal(visibleBgUrl(demo.app), '/bg/stella_eve.webp', 'offline demo mode must never switch background via act.scene');
});

test('mid-turn user reset or pin via bgPanel is never undone by draft replacement', async t => {
  const h = setup(t, {
    voice: false,
    character: { id: 1, name: '夏目', work: 'cafe' },
    settings: { advTextIntervalMs: 0, advBackground: '', advBgTime: 'day' },
    deps: () => ({ fetchBackgrounds: async () => sceneLibrary() }),
  });
  const resolveAll = async () => {
    await microtasks();
    for (const load of h.loads.splice(0)) load.resolve();
    await microtasks();
  };
  await resolveAll();
  assert.equal(visibleBgUrl(h.app), '/bg/stella_day.webp');

  // Turn 1 switches auto scene to park.
  h.start('turn_scene_before_draft');
  h.line(0, { zh: '到公园了。', act: { scene: 'cafe/park' } });
  h.done();
  await resolveAll();
  assert.equal(visibleBgUrl(h.app), '/bg/park_day.webp');

  // Turn 2 starts while park is active, emits a draft line, then user clicks 自动 in bgPanel
  // to reset back to the default background mid-turn.
  h.start('turn_draft_reset');
  h.line(0, { zh: '草稿台词。', act: { scene: 'cafe/beach' } });
  await resolveAll();
  assert.equal(visibleBgUrl(h.app), '/bg/beach_day.webp');

  h.app.action('background');
  const autoTile = h.app.stage.stage.querySelectorAll('.adv-bg-tile').find(btn => btn.dataset.background === '');
  assert.ok(autoTile, 'auto tile must exist in bgPanel');
  autoTile.click();
  h.app.action('close_overlay');
  await resolveAll();
  assert.equal(visibleBgUrl(h.app), '/bg/stella_day.webp', '自动 shows the character default while no stored reply went elsewhere');

  // Draft replacement arrives (new line 0 without scene): must NOT restore stale park scene!
  h.line(0, { zh: '正式回复。' });
  await resolveAll();
  assert.equal(visibleBgUrl(h.app), '/bg/stella_day.webp', 'draft replacement must keep user mid-turn reset');

  // Now pin a manual background mid-turn before another draft replacement.
  h.line(1, { zh: '下一句。' });
  h.app.action('background');
  const beachTile = h.app.stage.stage.querySelectorAll('.adv-bg-tile').find(btn => btn.dataset.background === 'cafe/beach');
  assert.ok(beachTile, 'beach tile must exist in bgPanel');
  beachTile.click();
  h.app.action('close_overlay');
  await resolveAll();
  assert.equal(visibleBgUrl(h.app), '/bg/beach_day.webp');

  h.line(0, { zh: '再次替换草稿。', act: { scene: 'cafe/park' } });
  await resolveAll();
  assert.equal(visibleBgUrl(h.app), '/bg/beach_day.webp', 'manual pin mid-turn must survive draft replacement');
});

test('安静久了主动开口 waits at an empty input box, not while typing, recording, reading the log or at home', t => {
  let recording = false;
  const h = setup(t, { settings: { advIdleOpening: '2' }, messages: [[{ id: 'm_1', role: 'assistant', content: '早安' }]],
    deps: () => ({ isMicActive: () => recording }) });
  const quiet = () => h.clock.tick(120000);
  const root = h.app.stage.stage;
  h.app.textbox.setDraft('写到一半'); quiet(); h.app.textbox.setDraft('');
  recording = true; quiet(); recording = false;
  root.classList.add('is-home'); quiet(); root.classList.remove('is-home');
  h.app.action('log'); assert.ok(h.app.backlog); quiet();
  assert.deepEqual(h.controller.sent, []);
});

test('安静久了主动开口 lets the character speak from the input box', t => {
  const h = setup(t, { settings: { advIdleOpening: '2' }, messages: [[{ id: 'm_1', role: 'assistant', content: '早安' }]] });
  h.clock.tick(120000);
  assert.deepEqual(h.controller.sent, ['……']);
});
