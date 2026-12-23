import assert from 'node:assert/strict';
import test from 'node:test';
import { createTabTitle } from '../frontend/src/adv/tab_title.js';

function page() {
  const target = () => {
    const fns = new Map();
    return { fns, addEventListener: (type, fn) => fns.set(type, fn), removeEventListener: type => fns.delete(type) };
  };
  const doc = { ...target(), title: 'Gal2Voice', visibilityState: 'visible', focused: true, hasFocus() { return this.focused; } };
  const win = target(), events = target();
  const controller = { on(type, fn) { events.addEventListener(type, fn); return () => events.removeEventListener(type); } };
  const stop = createTabTitle({ doc, win, controller, getCharacter: () => ({ name: '菲莉' }) });
  return { doc, win, events, stop, emit: type => events.fns.get(type)({}) };
}

test('the title says who answered only while the player is elsewhere', () => {
  const h = page();
  h.emit('line');
  assert.equal(h.doc.title, 'Gal2Voice');
  h.doc.visibilityState = 'hidden';
  h.emit('line'); h.emit('line');
  assert.equal(h.doc.title, '● 菲莉 回复了');
  h.doc.visibilityState = 'visible';
  h.doc.fns.get('visibilitychange')();
  assert.equal(h.doc.title, 'Gal2Voice');
});

test('a visible window behind another one counts as elsewhere, and a failed reply says so', () => {
  const h = page();
  h.doc.focused = false;
  h.emit('error');
  assert.equal(h.doc.title, '● 回复没有完成');
  h.win.fns.get('focus')();
  assert.equal(h.doc.title, 'Gal2Voice');
  h.emit('line');
  h.stop();
  assert.equal(h.doc.title, 'Gal2Voice');
  assert.deepEqual([h.doc.fns.size, h.win.fns.size, h.events.fns.size], [0, 0, 0]);
});
