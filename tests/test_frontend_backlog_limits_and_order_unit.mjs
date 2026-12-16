import assert from 'node:assert/strict';
import test from 'node:test';
import { createBacklog } from '../frontend/src/adv/backlog.js';
import { DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { fakeDocument, microtasks } from './helpers/adv_dom.mjs';

if (typeof globalThis.navigator === 'undefined') {
  globalThis.navigator = { clipboard: { writeText: async () => {} } };
}

function setupBacklog(t, sessionOrGetter, options = {}) {
  const doc = fakeDocument();
  const root = doc.createElement('div');
  doc.body.appendChild(root);
  const getSession = typeof sessionOrGetter === 'function' ? sessionOrGetter : () => sessionOrGetter;
  const log = createBacklog(root, {
    getSession,
    getSettings: () => DEFAULT_SESSION_SETTINGS,
    getCharacter: () => ({ name: '角色' }),
    voiceEnabled: () => true,
    ...options,
  });
  t.after(() => log.destroy());
  return { doc, root, log };
}

test('backlog preserves chronological order for large histories and deduplicates live message', (t) => {
  const messages = [];
  for (let i = 0; i < 240; i += 1) {
    messages.push({
      id: `m_${i}`,
      role: i % 2 === 0 ? 'user' : 'assistant',
      content: `Line ${i}`,
      ts: 1700000000000 + i * 1000,
    });
  }
  let liveMessage = {
    id: 'm_239',
    role: 'assistant',
    content: 'Line 239',
    ts: 1700000000000 + 239 * 1000,
  };
  const session = { id: 'large', hasMoreHistory: false, messages };
  const { log } = setupBacklog(t, session, {
    getLiveMessage: () => liveMessage,
  });

  const list = log.element.querySelector('.adv-log-list');
  const renderedIds = list.children.map((el) => el.dataset.msgId).filter(Boolean);
  assert.equal(renderedIds.length, 240);
  assert.equal(renderedIds[0], 'm_0');
  assert.equal(renderedIds[239], 'm_239');

  liveMessage = {
    id: 'm_live',
    role: 'assistant',
    content: 'Live trailing line',
    ts: 1700000000000 + 240 * 1000,
  };
  log.renderAll();
  const withLiveIds = list.children.map((el) => el.dataset.msgId).filter(Boolean);
  assert.equal(withLiveIds.length, 241);
  assert.equal(withLiveIds[240], 'm_live');
});

test('backlog paging button respects busy state and updates after loading older history', async (t) => {
  const session = {
    id: 'paged',
    hasMoreHistory: true,
    loadingOlder: false,
    messages: [
      { id: 'm_2', role: 'user', content: 'Recent question', ts: 2000 },
      { id: 'm_3', role: 'assistant', content: 'Recent answer', ts: 3000 },
    ],
  };
  const controller = { busy: true };
  let loadCalls = 0;
  const { log } = setupBacklog(t, session, {
    controller,
    loadOlderHistory: async (target) => {
      loadCalls += 1;
      target.messages.unshift({ id: 'm_1', role: 'user', content: 'Older question', ts: 1000 });
      target.hasMoreHistory = false;
    },
  });

  const moreBtn = log.element.querySelector('.adv-log-more-btn');
  assert.equal(moreBtn.hidden, false);
  assert.equal(moreBtn.disabled, true);

  moreBtn.click();
  await microtasks();
  assert.equal(loadCalls, 0);

  controller.busy = false;
  log.renderAll();
  assert.equal(moreBtn.disabled, false);

  moreBtn.click();
  await microtasks();
  assert.equal(loadCalls, 1);
  assert.equal(moreBtn.hidden, true);

  const list = log.element.querySelector('.adv-log-list');
  const renderedIds = list.children.map((el) => el.dataset.msgId).filter(Boolean);
  assert.deepEqual(renderedIds, ['m_1', 'm_2', 'm_3']);
});

test('backlog sanitizes HTML-like payloads in user and assistant messages', (t) => {
  const xssUser = '<script>alert("xss")</script>';
  const xssAssistant = '<img src=x onerror="alert(1)">Hello';
  const session = {
    id: 'sanitize',
    hasMoreHistory: false,
    messages: [
      { id: 'u1', role: 'user', content: xssUser, ts: 1000 },
      { id: 'a1', role: 'assistant', content: xssAssistant, ts: 2000 },
    ],
  };
  const { log } = setupBacklog(t, session);

  const list = log.element.querySelector('.adv-log-list');
  assert.equal(list.querySelectorAll('script').length, 0);
  assert.equal(list.querySelectorAll('img').length, 0);
  const collectText = (node) => [
    node.textContent || '',
    ...(node.children || []).flatMap(collectText),
  ].join('\n');
  const allText = collectText(list);
  assert.ok(allText.includes(xssUser));
  assert.ok(allText.includes(xssAssistant));
});
