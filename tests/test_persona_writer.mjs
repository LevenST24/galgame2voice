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

test('a few words fill the box, and the old text can come back', async () => {
  const h = setup({ text: '开咖啡店。' });
  h.idea.value = ' 毒舌 ';
  h.write.click();
  assert.equal(h.write.disabled, true);
  await microtasks();
  assert.deepEqual(h.requests, [['/api/characters/persona-draft', { name: '小夜', idea: '毒舌', current: '开咖啡店。' }]]);
  assert.equal(h.textarea.value, '你是小夜。');
  assert.equal(h.typed, 1, 'the page learns of it as if it were typed');
  assert.deepEqual([h.write.disabled, h.undo.hidden, h.toasts[0][1]], [false, false, 'success']);
  h.undo.click();
  assert.equal(h.textarea.value, '开咖啡店。');
  assert.equal(h.undo.hidden, true);
});

test('the old text is not offered over later edits', async () => {
  const h = setup({ text: '开咖啡店。' });
  h.write.click(); await microtasks();
  h.textarea.value = '你是小夜，猫派。';
  h.textarea.dispatchEvent({ type: 'input' });
  assert.equal(h.undo.hidden, true);
});

test('nothing to go on, or no character chosen, asks nothing', async () => {
  const h = setup();
  h.write.click();
  h.textarea.disabled = true; h.idea.value = '毒舌';
  h.write.click(); await microtasks();
  assert.equal(h.requests.length, 0);
  assert.equal(h.toasts.length, 2);
});

test('an answer never lands on another character or on newer words', async () => {
  for (const change of [h => { h.name = '菲莉'; }, h => { h.textarea.value = '新写的'; }]) {
    const h = setup({ text: '原来的' });
    h.write.click(); change(h);
    const now = h.textarea.value;
    await microtasks();
    assert.equal(h.textarea.value, now);
    assert.match(h.toasts[0][0], /没有放进去/);
  }
});

test('a failure keeps the text and says why', async () => {
  const h = setup({ text: '原来的', answer: new Error('没能写出来：密钥不对。') });
  h.write.click(); await microtasks();
  assert.equal(h.textarea.value, '原来的');
  assert.deepEqual(h.toasts, [['没能写出来：密钥不对。', 'error']]);
  assert.equal(h.write.disabled, false);
});
