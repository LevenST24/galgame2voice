import assert from 'node:assert/strict';
import test from 'node:test';
import { mountAdv } from '../frontend/src/adv/adv_app.js';
import { DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { fakeDocument, fakeClock } from './helpers/adv_dom.mjs';

// A tap on the sessions drawer's 关闭 closes it and nothing else. The drawer is gone before the
// click bubbles on to the stage, which would otherwise read the tap as an advance and turn the
// page the player came back to before they saw it.
function setup(t) {
  const doc = fakeDocument(); globalThis.document = doc;
  const clock = fakeClock(), listeners = new Map();
  const session = { id: 's_0', settings: { ...DEFAULT_SESSION_SETTINGS, advEnabled: true }, messages: [] };
  const controller = {
    busy: false,
    on(type, fn) { if (!listeners.has(type)) listeners.set(type, new Set()); listeners.get(type).add(fn); return () => listeners.get(type).delete(fn); },
    send() { return true; }, canRetry() { return false; }, retry() {}, stop() {},
  };
  const audio = { playLine: () => new Promise(() => {}), stopLine() {} };
  const dom = Object.fromEntries(['root', 'sidebar', 'messages', 'input', 'micBtn'].map(key => [key, doc.createElement(key === 'input' ? 'textarea' : 'div')]));
  for (const el of Object.values(dom)) doc.body.appendChild(el);
  const mql = { matches: false, addEventListener() {}, removeEventListener() {} };
  const app = mountAdv(dom, { controller, audio, clock, getSession: () => session, voiceEnabled: () => false,
    getCharacter: () => ({ id: 1, name: '测试角色' }), loadPortrait: async () => null,
    raf: () => 0, cancelRaf() {}, matchMedia: () => mql, viewport: doc.createElement('div') });
  t.after(() => app.unmount());
  const emit = (type, event) => { for (const fn of [...listeners.get(type) || []]) fn(event); };
  return { app, dom, clock, emit, session };
}

test('tapping 关闭 on the sessions drawer does not also advance the line behind it', t => {
  const h = setup(t);
  h.emit('turnstart', { originId: 's_0', assistantMessage: { id: 'turn' } });
  for (const index of [0, 1]) h.emit('line', { messageId: 'turn', line: { index, zh: `第${index}句`, ja: '', emotion: 'gentle', act: {} } });
  h.clock.tick(5000);
  if (h.app.player.state === 'revealing') h.app.action('advance');
  assert.equal(h.app.player.state, 'waiting_advance');
  assert.equal(h.app.player.currentIndex, 0);

  h.app.action('sessions');
  const drawer = h.dom.sidebar.parentNode;
  assert.equal(drawer.className, 'adv-drawer adv-drawer-sessions');
  const close = [...drawer.children].find(node => node.textContent === '关闭');
  close.click();

  assert.notEqual(h.dom.sidebar.parentNode, drawer, 'the drawer closed');
  assert.equal(h.app.player.currentIndex, 0, 'the line on stage is still the one the player left');
  assert.equal(h.app.player.state, 'waiting_advance');
});
