import assert from 'node:assert/strict';
import test from 'node:test';
import { fakeDocument, microtasks } from './helpers/adv_dom.mjs';
import { createPersonaWriter } from '../frontend/src/controllers/persona_writer.js';

function setup({ text = '', answer = { persona: '你是小夜。' } } = {}) {
  const doc = fakeDocument();
  const textarea = doc.createElement('textarea');
  textarea.value = text;
  doc.body.appendChild(textarea);
  // The stand-in DOM fills in an event's target, which a real Event does not allow.
  const dispatch = textarea.dispatchEvent.bind(textarea);
  textarea.dispatchEvent = event => dispatch({ type: event.type });
  const h = { textarea, name: '小夜', answer, requests: [], toasts: [], typed: 0 };
  textarea.addEventListener('input', () => { h.typed += 1; });
  const writer = createPersonaWriter({
    textarea, doc, getName: () => h.name,
    showToast: (message, kind) => h.toasts.push([message, kind]),
    request: async (url, options) => {
      h.requests.push([url, JSON.parse(options.body)]);
      const result = await h.answer;
      if (result instanceof Error) throw result;
      return result;
    },
  });
  [h.idea, h.write, h.undo] = writer.element.children;
  return h;
}

test('a few words fill the box, and the old text can come back until it is edited', async () => {
  const h = setup({ text: '开咖啡店。' });
  h.idea.value = ' 毒舌 ';
  h.write.click();
  assert.equal(h.write.disabled, true);
  await microtasks();
  assert.deepEqual(h.requests, [['/api/characters/persona-draft', { name: '小夜', idea: '毒舌', current: '开咖啡店。' }]]);
  assert.deepEqual([h.textarea.value, h.typed], ['你是小夜。', 1], 'the page learns of it as if it were typed');
  assert.deepEqual([h.write.disabled, h.undo.hidden, h.toasts[0][1]], [false, false, 'success']);
  h.undo.click();
  assert.deepEqual([h.textarea.value, h.undo.hidden], ['开咖啡店。', true]);
  h.write.click(); await microtasks();
  h.textarea.value = '你是小夜，猫派。';
  h.textarea.dispatchEvent({ type: 'input' });
  assert.equal(h.undo.hidden, true);
});

test('nothing to go on asks nothing; an answer never lands on another character or newer words; a failure says why', async () => {
  const idle = setup();
  idle.write.click();
  idle.textarea.disabled = true; idle.idea.value = '毒舌';
  idle.write.click(); await microtasks();
  assert.deepEqual([idle.requests.length, idle.toasts.length], [0, 2]);
  for (const [change, told, answer] of [
    [h => { h.name = '菲莉'; }, /没有放进去/], [h => { h.textarea.value = '新写的'; }, /没有放进去/],
    [() => {}, /^没能写出来：密钥不对。$/, new Error('没能写出来：密钥不对。')],
  ]) {
    const h = setup({ text: '原来的', answer });
    h.write.click(); change(h);
    const now = h.textarea.value;
    await microtasks();
    assert.deepEqual([h.textarea.value, h.write.disabled], [now, false]);
    assert.match(h.toasts[0][0], told);
  }
});
