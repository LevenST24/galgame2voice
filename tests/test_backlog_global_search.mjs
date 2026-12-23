import assert from 'node:assert/strict';
import test from 'node:test';
import { lastCharacterLine, resolveHistoryHitLine } from '../frontend/src/adv/backlog_global_search.js';
import { GREETING } from '../frontend/src/store.js';
import { microtasks } from './helpers/adv_dom.mjs';
import { mountApp, openLog } from './helpers/adv_log_app.mjs';

const hit = (id, snippet, extra) => ({ message_id: id, session_id: 's_other', role: 'assistant', snippet, ...extra });

// 「跨会话」 against a server the test answers.
function openSearch(t) {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const asked = [];
  const h = openLog(t, { id: 's', messages: [{ id: 'u', role: 'user', content: '本地消息' }] }, {
    getSettings: () => ({ advPlayerName: '旅人' }),
    searchChatMessages: params => new Promise((resolve, reject) => asked.push({ ...params, resolve, reject })) });
  h.tab('global');
  const answer = async (results, extra) => {
    asked.at(-1).resolve({ total: results.length, results, ...extra });
    await microtasks();
  };
  return { ...h, asked, answer };
}

test('跨会话 asks the server once typing stops, for the character only when that is chosen', async t => {
  const h = openSearch(t);
  assert.match(h.empty(), /输入/);
  h.search('红');
  t.mock.timers.tick(249);
  h.search('红茶');
  t.mock.timers.tick(250);
  h.tab('assistant');
  assert.equal(h.asked[0].signal.aborted, true);
  t.mock.timers.tick(250);
  assert.deepEqual(h.asked.map(({ q, role }) => [q, role]), [['红茶', null], ['红茶', 'assistant']]);
  h.asked[0].resolve({ results: [hit('m_0', '旧的答案'), hit('m_9', '旧的答案')] });
  await h.answer([hit('m_1', '一起喝红茶吧')], { total: 7 });
  assert.deepEqual([h.texts().length, h.one('#advLogFilterCount').textContent], [1, '共 7 条匹配']);
  h.tab('global');
  h.log.resetFilter();
  assert.deepEqual(h.texts(), ['本地消息']);
  h.tab('global');
  h.search('再来');
  t.mock.timers.tick(250);
  h.log.closeButton.click();
  assert.equal(h.asked.at(-1).signal.aborted, true);
});

test('hits show their chat and time as plain text, mark the words, and open that chat', async t => {
  const h = openSearch(t), evil = '<img src=x onerror=alert(1)>', extra = { session_title: evil, role: 'user' };
  h.search('Tea');
  t.mock.timers.tick(250);
  extra.created_at = new Date(2026, 4, 1, 12, 30).toISOString();
  await h.answer([hit('m_1', `${evil} tea 和 TEA`, extra), hit('m_2', '没有')]);
  const [first, second] = h.all('.adv-log-hit');
  const text = selector => first.querySelector(selector).textContent;
  assert.deepEqual([text('.adv-log-speaker'), text('.adv-log-hit-title')], ['旅人', evil]);
  assert.match(text('.adv-log-hit-meta'), /12:30/);
  assert.deepEqual(first.querySelectorAll('mark').map(mark => mark.textContent), ['tea', 'TEA']);
  assert.ok(first.querySelectorAll('span').some(span => span.textContent.includes(evil)));
  assert.equal(second.querySelector('.adv-log-primary').textContent, '没有');
  first.click();
  assert.deepEqual([h.calls.closed, h.calls.jumps], [1, [['s_other', 'm_1']]]);
});

test('more hits are loaded after the last one, again if it failed; nothing found and errors are said', async t => {
  const h = openSearch(t), more = () => h.one('.adv-log-more-btn');
  h.search('匹配');
  t.mock.timers.tick(250);
  await h.answer([hit('m_1', '第一页匹配')], { has_more: true, next_cursor: 'after-m_1' });
  more().click();
  h.asked[1].reject(new Error('offline'));
  await microtasks();
  assert.match(more().textContent, /重试/);
  more().click();
  assert.equal(h.asked[2].cursor, 'after-m_1');
  await h.answer([hit('m_2', '第二页匹配')], { has_more: false });
  assert.deepEqual([h.all('.adv-log-hit').length, more()], [2, undefined]);
  h.search('无匹配');
  t.mock.timers.tick(250);
  await h.answer([]);
  assert.equal(h.empty(), '没有找到匹配的对话记录');
  h.search('出错');
  t.mock.timers.tick(250);
  h.asked.at(-1).reject(new Error('服务暂时不可用'));
  await microtasks();
  assert.equal(h.empty(), '搜索失败：服务暂时不可用');
});

const history = [
  { id: 'm_1', role: 'assistant', content: GREETING, noVoice: true },
  { id: 'm_10', role: 'user', content: '你还记得吗' },
  { id: 'local', serverMessageId: 42, role: 'assistant', lines: [{ zh: '藏着关键词的台词', ja: '一' }, { zh: '第二句' }] },
  { id: 'm_30', role: 'assistant', content: '   ' },
];

test('a hit opens on the very line that was found, or on the newest one', () => {
  for (const [found, role, zh] of [
    [{ message_id: 42, snippet: '…藏着关键词…' }, 'assistant', '藏着关键词的台词'],
    [{ message_id: '42', snippet: '' }, 'assistant', '第二句'],
    [{ message_id: 42, snippet: '…一' }, 'assistant', '藏着关键词的台词'],
    [{ message_id: 'm_998', snippet: '更早的话' }, 'assistant', '更早的话'],
    [{ message_id: '10' }, 'user', '你还记得吗'],
    [{ message_id: 'm_999', role: 'user', snippet: '更早的话' }, 'user', '更早的话'],
    [null, 'assistant', '第二句'],
  ]) {
    const { line, role: speaker } = resolveHistoryHitLine(history, found);
    assert.deepEqual([speaker, line.zh], [role, zh]);
  }
  assert.equal(resolveHistoryHitLine([], null), null);
  for (const unanswered of [1, 2]) assert.equal(lastCharacterLine(history.slice(0, unanswered)), null);
  assert.equal(lastCharacterLine(history, '菲莉').line.zh, '第二句');
});

test('the stage shows the line that was jumped to instead of the input box', t => {
  const h = mountApp(t, { voice: false, messages: history });
  assert.equal(h.app.showHistoryMessage({ message_id: 42, snippet: '…藏着关键词…' }), true);
  assert.equal(h.q('.adv-primary-text').textContent, '「藏着关键词的台词」');
  assert.ok(h.q('.adv-player-input-wrap').classList.contains('is-hidden'));
});
