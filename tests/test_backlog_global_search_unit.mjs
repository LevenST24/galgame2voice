import test from 'node:test';
import assert from 'node:assert/strict';

import {
  GLOBAL_SEARCH_EMPTY_PROMPT,
  formatSearchTimestamp,
  appendHighlightedText,
  renderGlobalSearchHit,
  createGlobalSearchController,
  lastCharacterLine,
  resolveHistoryHitLine,
} from '../frontend/src/adv/backlog_global_search.js';
import { GREETING } from '../frontend/src/store.js';

function createMockDoc({ withCreateTextNode = true } = {}) {
  const makeNode = (tag) => {
    const attrs = new Map();
    const node = {
      tagName: tag.toUpperCase(),
      type: '',
      className: '',
      textContent: '',
      hidden: false,
      disabled: false,
      scrollTop: 0,
      dataset: {},
      children: [],
      onclick: null,
      parentNode: null,
      setAttribute(k, v) { attrs.set(k, String(v)); },
      getAttribute(k) { return attrs.get(k) ?? null; },
      appendChild(child) {
        child.parentNode = node;
        node.children.push(child);
        return child;
      },
      insertBefore(newNode, refNode) {
        newNode.parentNode = node;
        const idx = node.children.indexOf(refNode);
        if (idx >= 0) node.children.splice(idx, 0, newNode);
        else node.children.push(newNode);
        return newNode;
      },
      replaceChildren(...nodes) {
        node.children = [];
        for (const n of nodes) node.appendChild(n);
      },
      remove() {
        if (!node.parentNode) return;
        const idx = node.parentNode.children.indexOf(node);
        if (idx >= 0) node.parentNode.children.splice(idx, 1);
        node.parentNode = null;
      },
    };
    return node;
  };
  const doc = {
    createElement: (tag) => makeNode(tag),
  };
  if (withCreateTextNode) {
    doc.createTextNode = (text) => ({ nodeType: 3, textContent: String(text), parentNode: null });
  }
  return doc;
}

test('formatSearchTimestamp handles empty, invalid, and valid timestamps', () => {
  assert.equal(formatSearchTimestamp(null), '');
  assert.equal(formatSearchTimestamp(undefined), '');
  assert.equal(formatSearchTimestamp(''), '');
  assert.equal(formatSearchTimestamp('not-a-date'), 'not-a-date');

  const d = new Date(2026, 0, 5, 8, 9, 0);
  assert.equal(formatSearchTimestamp(d.getTime()), '2026-01-05 08:09');
});

test('appendHighlightedText handles empty query, case-insensitive matches, no-match, and span fallback', () => {
  const doc = createMockDoc();

  const p1 = doc.createElement('div');
  appendHighlightedText(p1, null, '   ', doc);
  assert.equal(p1.textContent, '');
  assert.equal(p1.children.length, 0);

  const p2 = doc.createElement('div');
  appendHighlightedText(p2, 'Hello World hello', 'HELLO', doc);
  assert.equal(p2.children.length, 3);
  assert.equal(p2.children[0].tagName, 'MARK');
  assert.equal(p2.children[0].textContent, 'Hello');
  assert.equal(p2.children[1].nodeType, 3);
  assert.equal(p2.children[1].textContent, ' World ');
  assert.equal(p2.children[2].tagName, 'MARK');
  assert.equal(p2.children[2].textContent, 'hello');

  const p3 = doc.createElement('div');
  appendHighlightedText(p3, 'Plain text', 'xyz', doc);
  assert.equal(p3.textContent, 'Plain text');

  const docNoTextNode = createMockDoc({ withCreateTextNode: false });
  const p4 = docNoTextNode.createElement('div');
  appendHighlightedText(p4, 'aXb', 'x', docNoTextNode);
  assert.equal(p4.children.length, 3);
  assert.equal(p4.children[0].tagName, 'SPAN');
  assert.equal(p4.children[0].textContent, 'a');
  assert.equal(p4.children[1].tagName, 'MARK');
  assert.equal(p4.children[1].textContent, 'X');
  assert.equal(p4.children[2].tagName, 'SPAN');
  assert.equal(p4.children[2].textContent, 'b');
});

test('renderGlobalSearchHit renders user/assistant roles, metadata, and click handler', () => {
  const doc = createMockDoc();
  let selected = null;
  let stopped = false;

  const userHit = {
    role: 'user',
    session_id: 's1',
    message_id: 42,
    session_title: '',
    snippet: 'Test snippet',
    created_at: new Date(2026, 2, 10, 14, 5).getTime(),
  };
  const el = renderGlobalSearchHit(userHit, 'snippet', doc, {
    playerName: 'Alice',
    onSelect: (h) => { selected = h; },
  });

  assert.equal(el.className, 'adv-log-entry adv-log-hit is-user');
  assert.equal(el.dataset.sessionId, 's1');
  assert.equal(el.dataset.messageId, '42');
  assert.equal(el.getAttribute('data-session-id'), 's1');
  const header = el.children[0];
  assert.equal(header.children[0].textContent, 'Alice');
  assert.equal(header.children[1].textContent, '2026-03-10 14:05');
  const textWrap = el.children[1];
  assert.equal(textWrap.children[0].textContent, '未命名对话');

  el.onclick({ stopPropagation: () => { stopped = true; } });
  assert.equal(stopped, true);
  assert.equal(selected, userHit);

  const assistantEl = renderGlobalSearchHit(
    { role: 'assistant', session_id: 's2', message_id: 'm2', session_title: 'My Chat', snippet: 'Hi' },
    'hi',
    doc,
    { onSelect: () => {} },
  );
  assert.equal(assistantEl.className, 'adv-log-entry adv-log-hit is-assistant');
  assert.equal(assistantEl.children[0].children.length, 1);
  assert.equal(assistantEl.children[0].children[0].textContent, '角色');
  assert.equal(assistantEl.children[1].children[0].textContent, 'My Chat');
});

test('createGlobalSearchController handles empty query, results, pagination, and errors', async () => {
  const doc = createMockDoc();
  const listEl = doc.createElement('div');
  const countEl = doc.createElement('span');
  const calls = [];
  let mode = 'page1';

  const ctrl = createGlobalSearchController({
    doc,
    listEl,
    countEl,
    debounceMs: 5,
    getRoleFilter: () => 'assistant',
    getPlayerName: () => 'Player',
    onSelectHit: () => {},
    searchChatMessages: async (params) => {
      calls.push(params);
      if (mode === 'empty') return { total: 0, results: [], has_more: false };
      if (mode === 'error') throw new Error('network down');
      if (mode === 'abort') {
        const err = new Error('aborted');
        err.name = 'AbortError';
        throw err;
      }
      if (!params.cursor) {
        return {
          total: 2,
          has_more: true,
          next_cursor: 'c1',
          results: [{ role: 'assistant', session_id: 's1', message_id: '1', snippet: 'hello 1' }],
        };
      }
      if (mode === 'more-error') throw new Error('more failed');
      return {
        total: 2,
        has_more: false,
        results: [{ role: 'user', session_id: 's1', message_id: '2', snippet: 'hello 2' }],
      };
    },
  });

  // Inactive runQuery is ignored
  ctrl.runQuery('hello');
  assert.equal(listEl.children.length, 0);

  // Activate with blank query shows prompt
  ctrl.activate('   ');
  assert.equal(ctrl.isActive(), true);
  assert.equal(countEl.hidden, true);
  assert.equal(listEl.children[0].textContent, GLOBAL_SEARCH_EMPTY_PROMPT);

  // Paginated search
  ctrl.runQuery(' hello ');
  assert.equal(listEl.children[0].textContent, '正在搜索全部会话…');
  await new Promise((r) => setTimeout(r, 25));

  assert.equal(calls.length, 1);
  assert.equal(calls[0].q, 'hello');
  assert.equal(calls[0].role, 'assistant');
  assert.equal(countEl.hidden, false);
  assert.equal(countEl.textContent, '共 2 条匹配');
  assert.equal(listEl.children.length, 2);
  const moreBtn = listEl.children[1];
  assert.equal(moreBtn.className, 'adv-log-more-btn');

  // Load more failure -> retry label
  mode = 'more-error';
  await moreBtn.onclick({ stopPropagation() {} });
  assert.equal(moreBtn.disabled, false);
  assert.equal(moreBtn.textContent, '加载更多匹配（点击重试）');

  // Load more success -> removes button
  mode = 'page2';
  await moreBtn.onclick({ stopPropagation() {} });
  assert.equal(listEl.children.length, 2);
  assert.equal(listEl.children[1].dataset.messageId, '2');

  // Empty results
  mode = 'empty';
  ctrl.runQuery('nothing');
  await new Promise((r) => setTimeout(r, 25));
  assert.equal(countEl.textContent, '共 0 条匹配');
  assert.equal(listEl.children[0].textContent, '没有找到匹配的对话记录');

  // Error results
  mode = 'error';
  ctrl.runQuery('boom');
  await new Promise((r) => setTimeout(r, 25));
  assert.equal(countEl.hidden, true);
  assert.equal(listEl.children[0].textContent, '搜索失败：network down');

  // Destroy cancels further queries
  ctrl.destroy();
  assert.equal(ctrl.isActive(), false);
  ctrl.activate('after-destroy');
  assert.equal(ctrl.isActive(), false);
});

test('resolveHistoryHitLine resolves by id, m_ prefix, snippet fallback, and latest valid message', () => {
  assert.equal(resolveHistoryHitLine(null, null), null);
  assert.equal(resolveHistoryHitLine([], null), null);

  const messages = [
    { id: 'm_10', role: 'user', content: 'hi there' },
    {
      id: 'm_20',
      serverMessageId: 200,
      role: 'assistant',
      lines: [
        { zh: '第一句', ja: '一', emotion: 'happy', act: { a: 1 } },
        { zh: '第二句', ja: '二', emotion: 'sad', act: {} },
      ],
    },
    { id: 'm_30', role: 'assistant', content: '   ' },
  ];

  // Match by m_-stripped id and snippet needle
  const r1 = resolveHistoryHitLine(messages, { message_id: '20', snippet: '…第一句...' });
  assert.deepEqual(r1, {
    role: 'assistant',
    line: { zh: '第一句', ja: '一', emotion: 'happy', act: { a: 1 } },
  });

  // Match by serverMessageId
  const r2 = resolveHistoryHitLine(messages, { message_id: 200, snippet: '' });
  assert.deepEqual(r2, {
    role: 'assistant',
    line: { zh: '第二句', ja: '二', emotion: 'sad', act: {} },
  });

  // Missing message_id with snippet returns snippet fallback
  const r3 = resolveHistoryHitLine(messages, { message_id: '999', role: 'user', snippet: 'lost msg' });
  assert.deepEqual(r3, {
    role: 'user',
    line: { zh: 'lost msg', ja: '', emotion: 'gentle', act: {} },
  });

  // No hit -> picks latest non-empty message (m_20, skipping empty m_30)
  const r4 = resolveHistoryHitLine(messages, null);
  assert.deepEqual(r4, {
    role: 'assistant',
    line: { zh: '第二句', ja: '二', emotion: 'sad', act: {} },
  });
});

test('lastCharacterLine gives the newest reply, never the how-to line or an unanswered message', () => {
  const howTo = { id: 'm_1', role: 'assistant', content: GREETING, noVoice: true };
  const reply = { id: 'm_2', role: 'assistant', lines: [{ zh: '第一句' }, { zh: '第二句', ja: '二' }] };
  assert.equal(lastCharacterLine([]), null);
  assert.equal(lastCharacterLine([howTo]), null);
  assert.equal(lastCharacterLine([howTo, reply], '菲莉').line.zh, '第二句');
  assert.equal(lastCharacterLine([howTo, reply], '菲莉').speaker, '菲莉');
  assert.equal(lastCharacterLine([reply, { id: 'm_3', role: 'user', content: '在吗' }]), null);
});
