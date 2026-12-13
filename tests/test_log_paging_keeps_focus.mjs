import assert from 'node:assert/strict';
import test from 'node:test';
import { createBacklog } from '../frontend/src/adv/backlog.js';
import { fakeDocument, microtasks } from './helpers/adv_dom.mjs';

// A keyboard player pages back with Enter on 加载更早的记录. Focus must stay on that
// button: if it moves to 关闭, the next Enter closes the LOG instead of loading more.
test('LOG keeps focus on 加载更早的记录 after a page loads, so the next Enter loads the next page', async t => {
  const doc = fakeDocument(), root = doc.createElement('div');
  doc.body.appendChild(root);
  const session = {
    id: 's', hasMoreHistory: true,
    messages: [{ id: 'm_new', role: 'user', content: '新消息', ts: 3000 }],
  };
  let loads = 0;
  const log = createBacklog(root, {
    getSession: () => session,
    getSettings: () => ({}),
    voiceEnabled: () => true,
    loadOlderHistory: async s => {
      loads += 1;
      s.messages = [{ id: `m_old_${loads}`, role: 'user', content: `更早的消息${loads}`, ts: 1000 }, ...s.messages];
    },
    onClose: () => log.destroy(),
  });
  t.after(() => log.destroy());

  const more = log.moreButton;
  more.focus();
  more.click();
  await microtasks();
  assert.equal(loads, 1);
  assert.equal(log.listElement.querySelectorAll('.adv-log-entry')[0].querySelector('.adv-log-primary').textContent, '更早的消息1');
  assert.equal(more.hidden, false);
  assert.equal(more.disabled, false);

  assert.equal(doc.activeElement === more, true, 'focus stays on the paging button');
});
