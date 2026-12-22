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
