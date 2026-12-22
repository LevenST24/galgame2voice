import assert from 'node:assert/strict';
import test from 'node:test';
import { fakeDocument } from './helpers/adv_dom.mjs';
import { createThinkingTip } from '../frontend/src/adv/thinking_tip.js';

function setup(t, storage) {
  const doc = fakeDocument();
  const root = doc.createElement('div');
  root.id = 'toastRoot';
  doc.body.appendChild(root);
  const byId = doc.getElementById?.bind(doc);
  doc.getElementById = (id) => (id === 'toastRoot' ? root : byId?.(id) ?? null);
  const before = { document: globalThis.document, localStorage: globalThis.localStorage };
  globalThis.document = doc;
  Object.defineProperty(globalThis, 'localStorage', { value: storage, configurable: true, writable: true });
  t.mock.timers.enable({ apis: ['setTimeout'] });
  t.after(() => { globalThis.document = before.document; globalThis.localStorage = before.localStorage; });
  return () => root.children.map((el) => el.dataset.msg);
}

function memoryStorage() {
  const map = new Map();
  return { getItem: (k) => map.get(k) ?? null, setItem: (k, v) => map.set(k, String(v)) };
}

test('a long think is pointed out once, also after a reload', (t) => {
  const toasts = setup(t, memoryStorage());
  let opened = 0;
  const tip = createThinkingTip(() => { opened += 1; });
  tip({ llm_thinking_ms: null, reasoning_effort: null });
  tip({ llm_thinking_ms: 4900, reasoning_effort: null });
  assert.deepEqual(toasts(), []);
  tip({ llm_thinking_ms: 12400, reasoning_effort: null });
  assert.equal(toasts().length, 1);
  assert.match(toasts()[0], /思考了 12 秒.*「思考强度」设为「关闭」（本机 Ollama 要 0\.12\.4 或更高版本），或换一个不思考的模型/);
  tip({ llm_thinking_ms: 9000, reasoning_effort: null });
  createThinkingTip(() => {})({ llm_thinking_ms: 9000, reasoning_effort: 'high' });
  assert.equal(toasts().length, 1);
  // Turned down and still thinking: another model is what helps, and that is said once too.
  tip({ llm_thinking_ms: 9000, reasoning_effort: 'none' });
  tip({ llm_thinking_ms: 9000, reasoning_effort: 'none' });
  assert.equal(toasts().length, 2);
  assert.match(toasts()[1], /Ollama 要 0\.12\.4 或更高版本才关得掉.*换一个不思考的模型/);
});

test('an effort that is only lowered does not send the player to update Ollama', (t) => {
  const toasts = setup(t, memoryStorage());
  createThinkingTip(() => {})({ llm_thinking_ms: 9000, reasoning_effort: 'low' });
  assert.match(toasts()[0], /已经调低.*换一个不思考的模型/);
  assert.doesNotMatch(toasts()[0], /Ollama/);
});

test('blocked storage does not repeat the tip every turn, and the demo never shows it', (t) => {
  const blocked = () => { throw new Error('blocked'); };
  const toasts = setup(t, { getItem: blocked, setItem: blocked });
  const tip = createThinkingTip(() => {});
  tip({ llm_thinking_ms: 9000 });
  tip({ llm_thinking_ms: 9000 });
  assert.equal(toasts().length, 1);
  createThinkingTip(null)({ llm_thinking_ms: 9000 });
  assert.equal(toasts().length, 1);
});
