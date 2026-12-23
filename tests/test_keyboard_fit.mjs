import assert from 'node:assert/strict';
import test from 'node:test';
import { createKeyboardFit } from '../frontend/src/adv/keyboard_fit.js';

const box = () => ({ style: { setProperty(k, v) { this[k] = v; } } });

function setup({ portrait = true } = {}) {
  const view = Object.assign(new EventTarget(), { height: 844, offsetTop: 0, scale: 1 });
  globalThis.window = { visualViewport: view, matchMedia: () => ({ matches: portrait }) };
  const shell = box(), stage = box(), field = {};
  const doc = { documentElement: { clientHeight: 844 }, activeElement: field };
  const root = { ownerDocument: doc, closest: s => (s === '.adv-shell' ? shell : stage) };
  createKeyboardFit({ field, root, listen: (el, type, fn) => el.addEventListener(type, fn) });
  const show = (height, more = {}) => { Object.assign(view, { height, ...more }); view.dispatchEvent(new Event('resize')); };
  return { shell, stage, doc, field, show };
}
test.after(() => { delete globalThis.window; });

test('the stage takes the visible part while the keyboard is up, and the whole screen after', () => {
  const { shell, stage, doc, show } = setup();
  show(500, { offsetTop: 40 });
  assert.deepEqual([shell.style.top, shell.style.height, stage.style.height, stage.style['--stage-vh']],
    ['40px', '500px', '500px', '5px']);
  // A tap on a button moves the focus: nothing may jump under the finger.
  doc.activeElement = {};
  show(500, { offsetTop: 0 });
  assert.equal(stage.style.height, '500px');
  show(844);
  assert.deepEqual([shell.style.top, shell.style.bottom, shell.style.height, stage.style.height, stage.style['--stage-vh']],
    ['', '', '', '', '']);
});

test('browser bars, pinch zoom, other fields and sideways phones leave the stage alone', () => {
  const a = setup();
  a.show(780);
  a.show(400, { scale: 2 });
  a.doc.activeElement = {};
  a.show(500, { scale: 1 });
  assert.equal(a.stage.style.height, undefined);
  const b = setup({ portrait: false });
  b.show(500);
  assert.equal(b.stage.style.height, undefined);
});

test('a browser without a visual viewport is left as it is', () => {
  globalThis.window = {};
  assert.doesNotThrow(() => createKeyboardFit({ field: {}, root: {}, listen: assert.fail }));
});
