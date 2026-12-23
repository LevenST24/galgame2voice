import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import { createListAvatar } from '../frontend/src/adv/avatar.js';
import { Element } from './helpers/adv_dom.mjs';

const settle = () => new Promise(resolve => setImmediate(resolve));
const art = file => ({ rect: { x: 10, y: 0, width: 100, height: 100 }, layers: [{ file, width: 200, height: 400 }] });

function setup(t) {
  const doc = { createElement: tag => new Element(tag, doc) };
  doc.body = new Element('body', doc);
  globalThis.document = doc;
  t.after(() => { delete globalThis.document; delete globalThis.IntersectionObserver; });
  return doc;
}

test('a row shows the first letter, then the character\'s head', async t => {
  const doc = setup(t);
  const frame = createListAvatar({ initial: '栞', who: 'a', load: async () => art('/a.png') });
  doc.body.appendChild(frame);
  assert.equal(frame.textContent, '栞');
  await settle();
  assert.equal(frame.children[0].src, '/a.png');
  assert.equal(frame.children[0].style.left, '-10%');
  frame.children[0].onerror();
  assert.equal(frame.textContent, '栞');
  assert.equal(frame.children.length, 0);
});

test('redrawing the list keeps the picture, another character starts over', async t => {
  const doc = setup(t);
  const load = async () => art('/a.png');
  const first = createListAvatar({ initial: '栞', who: 'a', load });
  doc.body.appendChild(first); await settle();
  const picture = first.children[0];
  const again = createListAvatar({ initial: '栞', who: 'a', previous: first, load });
  await settle();
  assert.equal(again, first);
  assert.equal(again.children[0], picture);
  assert.notEqual(createListAvatar({ initial: '琉', who: 'b', previous: first, load }), first);
});

test('rows out of sight ask for no picture, and a failed request leaves the letter', async t => {
  const doc = setup(t);
  let show, asked = 0;
  globalThis.IntersectionObserver = class { constructor(fn) { show = fn; } observe() {} unobserve() {} };
  const frame = createListAvatar({ initial: '栞', who: 'a', load: async () => { asked++; throw new Error('offline'); } });
  doc.body.appendChild(frame); await settle();
  assert.equal(asked, 0);
  show([{ target: frame, isIntersecting: true }]); await settle();
  assert.equal(asked, 1);
  assert.equal(frame.textContent, '栞');
});

test('the chat list is given the pictures the home page uses', () => {
  const main = readFileSync(new URL('../frontend/src/main.js', import.meta.url), 'utf8');
  assert.match(main, /renderSessionList\(dom\.sessionList,[^\n]*getAvatar: s => portraits\.avatar\(s\)/);
});
