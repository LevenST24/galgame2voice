import assert from 'node:assert/strict';
import test from 'node:test';
import { mountAdv } from '../frontend/src/adv/adv_app.js';
import { DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { fakeDocument, fakeClock } from './helpers/adv_dom.mjs';

function setup(t) {
  const doc = fakeDocument(); globalThis.document = doc;
  const clock = fakeClock(), listeners = new Map();
  const session = { id: 's_0', settings: { ...DEFAULT_SESSION_SETTINGS, advEnabled: true }, messages: [] };
  const controller = {
    busy: false,
    on(type, fn) { if (!listeners.has(type)) listeners.set(type, new Set()); listeners.get(type).add(fn); return () => listeners.get(type).delete(fn); },
    send() { return false; }, canRetry() { return false; }, retry() {}, stop() {},
  };
  const audio = { playLine() { return new Promise(() => {}); }, stopLine() {} };
  const dom = Object.fromEntries(['root', 'sidebar', 'messages', 'input', 'micBtn'].map(key => [key, doc.createElement(key === 'input' ? 'textarea' : 'div')]));
  for (const el of Object.values(dom)) doc.body.appendChild(el);
  const mql = { matches: false, addEventListener() {}, removeEventListener() {} };
  const app = mountAdv(dom, { controller, audio, clock, getSession: () => session, voiceEnabled: () => true,
    getCharacter: () => ({ id: 1, name: '测试角色' }), loadPortrait: async () => null,
    raf: () => 0, cancelRaf: () => {}, matchMedia: () => mql, viewport: doc.createElement('div'),
    saveSettings: patch => { Object.assign(session.settings, patch); } });
  t.after(() => app.unmount());
  const emit = (type, event) => { for (const fn of [...listeners.get(type) || []]) fn(event); };
  const start = () => {
    controller.busy = true;
    const userMessage = { id: 'user_0', role: 'user', content: '问题' };
    session.messages.push(userMessage);
    emit('turnstart', { originId: session.id, assistantMessage: { id: 'turn_0' }, userMessage });
  };
  return { app, session, emit, start };
}

test('the waiting ellipsis comes back after the hidden window opened and closed LOG', t => {
  const h = setup(t);
  h.start();
  const dots = h.app.stage.stage.querySelector('.adv-thinking-dots');
  assert.equal(h.app.player.state, 'waiting_line');
  assert.equal(dots.classList.contains('is-hidden'), false, 'the reply is being written: the ellipsis shows');

  h.app.action('hide');
  h.app.action('log');
  assert.equal(h.app.player.state, 'suspended');
  h.app.action('close_overlay');
  h.app.action('unhide');
  assert.equal(h.app.player.hidden, false);
  assert.equal(h.app.player.state, 'waiting_line', 'still waiting for the first line');

  assert.equal(dots.classList.contains('is-hidden'), false, 'the ellipsis should show again while the reply is still coming');
});

