import assert from 'node:assert/strict';
import test from 'node:test';
import { createBacklog } from '../frontend/src/adv/backlog.js';
import { fakeDocument } from './helpers/adv_dom.mjs';
import { conversationHarness } from './helpers/js_a_cases.mjs';

function answered() {
  const app = conversationHarness();
  const question = { id: 'm_1', role: 'user', content: '吃什么', ts: 1 };
  const reply = { id: 'm_2', role: 'assistant', content: '吃面吧', japanese: '', ts: 2 };
  app.session.messages.push(question, reply);
  const ends = [];
  for (const type of ['done', 'error', 'cancelled']) app.conversation.on(type, event => ends.push([type, event]));
  return { ...app, question, reply, ends };
}

test('换个回答 asks the same question again and puts the new reply in place of the old one', async () => {
  const app = answered();
  assert.equal(app.conversation.redo(app.reply), true);
  assert.deepEqual(app.session.messages, [app.question]);
  const body = JSON.parse(app.stream.requests[0].options.body);
  assert.equal(body.prompt, '吃什么');
  assert.equal(body.redo_reply_id, 2);
  assert.equal(body.resend, undefined);
  await app.stream.requests[0].onEnd('去吃寿司', { message_id: 3 });
  assert.deepEqual(app.session.messages.map(m => m.content), ['吃什么', '去吃寿司']);
  assert.equal(app.ends[0][0], 'done');
});

test('the old reply stays when the new one fails or is stopped before any words', async () => {
  for (const [type, end] of [
    ['error', app => app.stream.requests[0].onEnd('')],
    ['cancelled', app => app.conversation.stop()],
  ]) {
    const app = answered();
    app.conversation.redo(app.reply);
    await end(app);
    assert.deepEqual(app.session.messages, [app.question, app.reply]);
    assert.equal(app.question.failed, undefined);
    assert.equal(app.ends[0][0], type);
    if (type === 'error') assert.match(app.ends[0][1].error, /原来那条还在.*请点「记录」里的「换个回答」/);
    assert.equal(app.conversation.canRedo(app.reply), true);
  }
});

test('only the last saved reply to a question can be asked for again', async () => {
  const app = answered();
  assert.equal(app.conversation.canRedo(app.question), false);
  const unsaved = { id: 'local', role: 'assistant', content: '没保存' };
  app.session.messages.push({ id: 'm_3', role: 'user', content: '再问' }, unsaved);
  assert.equal(app.conversation.canRedo(app.reply), false);
  assert.equal(app.conversation.redo(unsaved), false);
  assert.equal(app.stream.requests.length, 0);
});

test('the log offers 换个回答 once, on the last reply', () => {
  const doc = fakeDocument(), root = doc.createElement('div');
  doc.body.appendChild(root);
  const line = (index, zh) => ({ index, zh, ja: '', emotion: 'gentle', act: {}, audio: { status: 'skipped', chunks: [] } });
  const messages = [
    { id: 'm_1', role: 'user', content: '一' }, { id: 'm_2', role: 'assistant', content: '甲', lines: [line(0, '甲')] },
    { id: 'm_3', role: 'user', content: '二' },
    { id: 'm_4', role: 'assistant', content: '乙丙', lines: [line(0, '乙'), line(1, '丙')] },
  ];
  const asked = []; let closed = 0;
  const log = createBacklog(root, {
    getSession: () => ({ id: 's', messages }), getSettings: () => ({}), getCharacter: () => ({ name: '角色' }),
    onClose: () => { closed += 1; },
    controller: { canRedo: msg => msg === messages[3], redo: msg => { asked.push(msg); return asked.length > 1; } },
  });
  const buttons = log.element.querySelectorAll('.adv-log-fork').filter(button => button.textContent === '换个回答');
  assert.equal(buttons.length, 1);
  buttons[0].click();
  assert.equal(closed, 0, 'the log stays open while a reply is still running');
  buttons[0].click();
  assert.equal(closed, 1);
  assert.deepEqual(asked, [messages[3], messages[3]]);
  log.destroy?.();
});

test('改这句 sends the new words in place of the old question and its reply', async () => {
  const app = answered();
  Object.assign(app.question, { voiceKey: 'user_m_1', dur: 2 });
  assert.equal(app.conversation.canEdit(app.question), true);
  assert.equal(app.conversation.canEdit(app.reply), false);
  assert.equal(app.conversation.edit(app.question, '   '), false);
  assert.deepEqual(app.session.messages, [app.question, app.reply]);
  assert.equal(app.conversation.edit(app.question, ' 喝什么 '), true);
  assert.deepEqual(app.session.messages, [{ id: 'm_1', role: 'user', content: '喝什么', ts: 1 }], 'the old recording goes too');
  const body = JSON.parse(app.stream.requests[0].options.body);
  assert.deepEqual([body.prompt, body.redo_reply_id, body.redo_edited, body.resend], ['喝什么', 2, true, undefined]);
  await app.stream.requests[0].onEnd('喝茶', { message_id: 3 });
  assert.deepEqual(app.session.messages.map(m => m.content), ['喝什么', '喝茶']);
});

test('an edit without a new reply puts everything back and keeps the new words for another try', async () => {
  const app = answered();
  app.conversation.edit(app.question, '喝什么');
  await app.stream.requests[0].onEnd('');
  assert.deepEqual(app.session.messages, [app.question, app.reply]);
  assert.equal(app.question.content, '吃什么');
  assert.match(app.ends[0][1].error, /「记录」里的「改这句」/);
  assert.equal(app.conversation.editText(app.question), '喝什么');
});

test('a message left without a reply can be edited too, as a new question', () => {
  const app = conversationHarness();
  const failed = { id: 'local', role: 'user', content: '打错', ts: 1, failed: { error: '中断', code: 'cancelled' }, serverQuestionId: 9 };
  app.session.messages.push(failed);
  assert.equal(app.conversation.edit(failed, '打对'), true);
  assert.deepEqual(app.session.messages, [{ id: 'local', role: 'user', content: '打对', ts: 1 }]);
  const body = JSON.parse(app.stream.requests[0].options.body);
  assert.deepEqual([body.prompt, body.redo_reply_id, body.redo_edited, body.retry_of_message_id], ['打对', undefined, undefined, undefined]);
  app.conversation.stop();
});

test('the log opens the last question for editing in place', () => {
  const doc = fakeDocument(), root = doc.createElement('div');
  doc.body.appendChild(root);
  const messages = [
    { id: 'm_1', role: 'user', content: '一' }, { id: 'm_2', role: 'assistant', content: '甲' },
    { id: 'm_3', role: 'user', content: '二' }, { id: 'm_4', role: 'assistant', content: '乙' },
  ];
  const sent = []; let closed = 0;
  const log = createBacklog(root, {
    getSession: () => ({ id: 's', messages }), getSettings: () => ({}), getCharacter: () => ({ name: '角色' }),
    onClose: () => { closed += 1; },
    controller: { canEdit: msg => msg === messages[2], edit: (msg, text) => { sent.push([msg, text]); return true; } },
  });
  const buttons = log.element.querySelectorAll('.adv-log-edit-btn');
  assert.equal(buttons.length, 1);
  const editor = () => log.element.querySelector('.adv-log-edit');
  assert.equal(editor(), null);
  buttons[0].click();
  const input = editor().querySelector('textarea');
  assert.equal(input.value, '二');
  const key = (props) => input.onkeydown({ preventDefault() {}, stopPropagation() {}, ...props });
  key({ key: 'Escape' });
  assert.equal(editor(), null);
  assert.equal(closed, 0, 'Esc closes the editor, not the log');
  buttons[0].click();
  input.value = '三';
  key({ key: 'Enter', isComposing: true });
  key({ key: 'Enter', shiftKey: true });
  assert.equal(sent.length, 0);
  key({ key: 'Enter' });
  assert.deepEqual(sent, [[messages[2], '三']]);
  assert.equal(closed, 1);
  log.destroy?.();
});

test('换回上一个 brings the replaced reply back, and can be undone too', async () => {
  const app = answered();
  assert.equal(app.conversation.canSwap(app.reply), false);
  app.conversation.redo(app.reply);
  await app.stream.requests[0].onEnd('去吃寿司', { message_id: 3 });
  const newer = app.session.messages[1];
  assert.equal(app.conversation.canSwap(newer), true);

  const swapping = app.conversation.swap(newer);
  const request = app.swaps[0];
  assert.equal(request.url, '/api/chat/sessions/s/swap-reply');
  assert.deepEqual(JSON.parse(request.options.body), { reply_id: 3 });
  request.answer(200, { message_id: 2 });
  assert.equal(await swapping, app.reply);
  assert.deepEqual(app.session.messages, [app.question, app.reply]);
  assert.equal(app.conversation.canSwap(app.reply), true);
});

test('a reply that can no longer be swapped stays, with a notice', async () => {
  const app = answered();
  app.conversation.redo(app.reply);
  await app.stream.requests[0].onEnd('去吃寿司', { message_id: 3 });
  const newer = app.session.messages[1];
  const swapping = app.conversation.swap(newer);
  app.swaps[0].answer(409, {});
  assert.equal(await swapping, null);
  assert.equal(app.session.messages[1], newer);
  assert.match(app.blocked[0], /现在这条还在/);
});

test('the log closes and shows the reply that came back', async () => {
  const doc = fakeDocument(), root = doc.createElement('div');
  doc.body.appendChild(root);
  const messages = [{ id: 'm_1', role: 'user', content: '一' }, { id: 'm_2', role: 'assistant', content: '甲' }];
  const calls = [];
  const log = createBacklog(root, {
    getSession: () => ({ id: 's', messages }), getSettings: () => ({}), getCharacter: () => ({ name: '角色' }),
    onClose: () => calls.push('close'), onJumpSession: id => calls.push(id),
    controller: { canSwap: msg => msg === messages[1], swap: async msg => { calls.push(msg.id); return messages[1]; } },
  });
  const buttons = [...log.element.querySelectorAll('.adv-log-fork')].filter(b => b.textContent === '换回上一个');
  assert.equal(buttons.length, 1);
  await buttons[0].onclick({ stopPropagation() {} });
  assert.deepEqual(calls, ['m_2', 'close', 's']);
  log.destroy();
});
