import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createDraftStore } from '../frontend/src/adv/draft_store.js';

function page() {
  const stored = new Map(), handlers = {};
  return { stored, leave: () => handlers.pagehide(), listen: (_, type, fn) => { handlers[type] = fn; },
    sessionStorage: { getItem: key => stored.get(key) ?? null, setItem: (key, value) => stored.set(key, value),
      removeItem: key => stored.delete(key) } };
}

test('unsent text comes back after a reload, for the open chat and the others', () => {
  const p = page();
  const before = createDraftStore({ current: () => ['b', '写了一半'], listen: p.listen, page: p });
  before.set('a', '另一个聊天'); before.set('c', '  ');
  p.leave();
  const after = createDraftStore({ current: () => ['b', ''], listen: p.listen, page: p });
  assert.deepEqual([...after], [['a', '另一个聊天'], ['b', '写了一半']]);
});

test('text that was sent or deleted does not come back', () => {
  const p = page(); let text = '写了一半';
  createDraftStore({ current: () => ['a', text], listen: p.listen, page: p });
  p.leave(); text = ''; p.leave();
  assert.equal(p.stored.size, 0);
});

test('blocked or damaged storage and the demo start without drafts', () => {
  const p = page(); p.stored.set('g2v_adv_drafts', '{oops');
  assert.equal(createDraftStore({ current: () => ['a', ''], listen: p.listen, page: p }).size, 0);
  const blocked = { get sessionStorage() { throw new Error('denied'); } };
  createDraftStore({ current: () => ['a', 'x'], listen: p.listen, page: blocked });
  assert.doesNotThrow(p.leave);
  assert.equal(createDraftStore({ current: () => ['a', 'x'], listen() { assert.fail(); }, page: p, disabled: true }).size, 0);
});
