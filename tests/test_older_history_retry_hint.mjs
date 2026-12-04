import assert from 'node:assert/strict';
import test from 'node:test';
import { setup } from './helpers/adv_main.mjs';
import { tick } from './helpers/chat_stream.mjs';

test('a failed older-history load in the LOG points at the button, and the button retries', async t => {
  let fail = true; let requests = 0; const toasts = [];
  const h = setup(t, {
    fetchPage: async () => {
      requests++;
      if (fail) throw new Error('offline');
      return { messages: [{ id: 10, role: 'user', content_chinese: '更早消息' }], has_more: false, oldest_id: 10 };
    },
    callbacks: { showToast: text => toasts.push(text) },
  });
  Object.assign(h.getActive(), { messages: [{ id: 'm_20', role: 'user', content: '已有消息' }], oldestMessageId: 20, hasMoreHistory: true });
  h.app.adv.action('log');
  const log = h.app.adv.backlog;

  await log.moreButton.click(); await tick();
  assert.equal(requests, 1);
  assert.equal(toasts.length, 1);
  assert.match(toasts[0], /点「加载更早的记录」重试/);
  assert.doesNotMatch(toasts[0], /滚动/);
  assert.equal(log.moreButton.hidden, false);
  assert.equal(log.moreButton.disabled, false);
  assert.equal(log.moreButton.textContent, '加载更早的记录');

  fail = false;
  await log.moreButton.click(); await tick();
  assert.equal(requests, 2);
  const texts = log.element.querySelectorAll('.adv-log-primary').map(e => e.textContent);
  assert.ok(texts.includes('更早消息'));
});
