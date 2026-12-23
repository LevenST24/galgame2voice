import assert from 'node:assert/strict';
import test from 'node:test';
import { microtasks } from './helpers/adv_dom.mjs';
import { openLog } from './helpers/adv_log_app.mjs';
import { conversationHarness } from './helpers/js_a_cases.mjs';

test('only the last exchange can be changed, and a question left without a reply can be asked anew', () => {
  const { conversation, session, stream } = conversationHarness();
  const messages = [{ id: 'm_1', role: 'user', content: '吃什么' }, { id: 'm_2', role: 'assistant', content: '吃面吧' },
    { id: 'm_3', role: 'user', content: '再问' }, { id: 'local', role: 'assistant', content: '没保存' }];
  const can = count => {
    session.messages = messages.slice(0, count);
    return messages.map(msg => [conversation.canRedo(msg), conversation.canEdit(msg)].map(Number).join(''));
  };
  assert.deepEqual(can(2).slice(0, 2), ['01', '10']);
  assert.deepEqual(can(4), ['00', '00', '00', '00'], 'neither older ones nor a reply that is not saved yet');
  const failed = { id: 'local', role: 'user', content: '打错', failed: { error: '中断' }, serverQuestionId: 9 };
  session.messages = [failed];
  assert.equal(conversation.edit(failed, '打对'), true);
  const { prompt, redo_edited, retry_of_message_id } = JSON.parse(stream.requests[0].options.body);
  assert.deepEqual([prompt, redo_edited, retry_of_message_id], ['打对', undefined, undefined]);
  conversation.stop();
});

const line = (index, zh) => ({ index, zh, ja: '', act: {}, audio: { status: 'skipped', chunks: [] } });
const chat = () => [
  { id: 'm_1', role: 'user', content: '一' }, { id: 'm_2', role: 'assistant', content: '甲', japanese: 'こう' },
  { id: 'm_3', role: 'user', content: '二' }, { id: 'm_4', role: 'assistant', lines: [line(0, '乙'), line(1, '丙')] },
  { id: 'live', role: 'assistant', lines: [line(0, '还没存')] },
];

test('the log offers each change once, where it belongs, and shows the reply that came back', async t => {
  const messages = chat(), forks = [], last = msg => msg === messages[3];
  let running = true;
  const h = openLog(t, { id: 's', messages }, {
    onForkFromMessage: async ({ sessionId, messageId }) => forks.push([sessionId, messageId]),
    controller: { canRedo: last, redo: () => !running, canSwap: last, swap: async msg => (running ? null : msg) } });
  const press = async (label, offered) => {
    const buttons = h.all('button').filter(button => button.textContent === label);
    assert.equal(buttons.length, offered);
    buttons[0].click();
    await microtasks();
    return h.calls.closed;
  };
  assert.equal(await press('换个回答', 1) + await press('换回上一个', 1), 0, 'the log stays open while a reply is running');
  running = false;
  assert.deepEqual([await press('换个回答', 1), await press('换回上一个', 1), await press('分支', 2)], [1, 2, 3]);
  assert.deepEqual([h.calls.jumps, forks], [[['s', undefined]], [['s', 2]]]);
});

test('the log opens the last question for editing in place', t => {
  const messages = chat(), sent = [];
  const h = openLog(t, { id: 's', messages }, {
    controller: { canEdit: msg => msg === messages[2], edit: (msg, text) => sent.push([msg.id, text]) } });
  assert.equal(h.all('.adv-log-edit-btn').length, 1);
  const edit = () => {
    h.button('改这句').click();
    return h.one('textarea');
  };
  const key = (input, props) => input.onkeydown({ preventDefault() {}, stopPropagation() {}, ...props });
  assert.equal(edit().value, '二');
  key(h.one('textarea'), { key: 'Escape' });
  assert.deepEqual([h.all('textarea').length, h.calls.closed], [0, 0], 'Esc closes the editor, not the log');
  const input = edit();
  input.value = '三';
  key(input, { key: 'Enter', isComposing: true });
  key(input, { key: 'Enter', shiftKey: true });
  assert.deepEqual(sent, []);
  key(input, { key: 'Enter' });
  assert.deepEqual([sent, h.calls.closed], [[['m_3', '三']], 1]);
});
