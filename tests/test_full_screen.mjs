import assert from 'node:assert/strict';
import test from 'node:test';
import { createFullScreenButton } from '../frontend/src/adv/full_screen.js';
import { Element } from './helpers/adv_dom.mjs';

const settle = () => new Promise(resolve => setImmediate(resolve));

function setup({ enabled = true, refuse = false } = {}) {
  const calls = [];
  const target = new EventTarget();
  const doc = {
    fullscreenEnabled: enabled, fullscreenElement: null,
    createElement: tag => new Element(tag, doc),
    addEventListener: (...a) => target.addEventListener(...a),
    defaultView: { navigator: { keyboard: { lock: async keys => calls.push(['lock', ...keys]), unlock: () => calls.push(['unlock']) } } },
  };
  const change = element => { doc.fullscreenElement = element; target.dispatchEvent(new Event('fullscreenchange')); };
  doc.documentElement = { requestFullscreen: async () => {
    if (refuse) throw new TypeError('refused');
    calls.push(['enter']); change(doc.documentElement);
  } };
  doc.exitFullscreen = async () => { calls.push(['leave']); change(null); };
  const listen = (el, type, fn) => el.addEventListener(type, fn);
  return { doc, calls, listen, change };
}

test('the button enters and leaves full screen, and says which it will do', async () => {
  const h = setup();
  const button = createFullScreenButton(h.doc, h.listen);
  assert.equal(button.textContent, '全屏');
  button.click(); await settle();
  assert.deepEqual(h.calls, [['enter'], ['lock', 'Escape']]);
  assert.equal(button.textContent, '退出全屏');
  button.click(); await settle();
  assert.deepEqual(h.calls.slice(2), [['unlock'], ['leave']]);
  assert.equal(button.textContent, '全屏');
});

test('leaving with the browser\'s own key updates the button', async () => {
  const h = setup();
  const button = createFullScreenButton(h.doc, h.listen, { icon: true });
  button.click(); await settle();
  assert.equal(button.title, '退出全屏');
  h.change(null);
  assert.equal(button.getAttribute('aria-label'), '全屏');
});

test('no button where the browser has no full screen; a refusal changes nothing', async () => {
  assert.equal(createFullScreenButton(setup({ enabled: false }).doc, () => {}), null);
  const h = setup({ refuse: true });
  const button = createFullScreenButton(h.doc, h.listen);
  button.click(); await settle();
  assert.deepEqual(h.calls, []);
  assert.equal(button.textContent, '全屏');
});
