import test from 'node:test';
import assert from 'node:assert/strict';

import {
  earliestServerMessageId,
  fetchSessionHistoryPage,
} from '../frontend/src/session_api.js';
import {
  mapBackendMessage,
  mergeServerHistory,
  olderMessagesToKeep,
} from '../frontend/src/session_sync.js';

test('earliestServerMessageId returns the smallest positive m_<id> or null', () => {
  assert.equal(earliestServerMessageId([]), null);
  assert.equal(earliestServerMessageId([{ id: 'local_1' }, { id: 'm_0' }]), null);
  assert.equal(
    earliestServerMessageId([
      { id: 'local_1' },
      { id: 'm_42' },
      { id: 'm_15' },
      { id: 'm_99' },
    ]),
    15,
  );
});

test('fetchSessionHistoryPage includes before_id only for positive integers', async (t) => {
  const originalFetch = globalThis.fetch;
  const requestedUrls = [];

  globalThis.fetch = async (url) => {
    requestedUrls.push(String(url));
    return {
      ok: true,
      status: 200,
      headers: { get: () => 'application/json' },
      json: async () => ({ messages: [], has_more: false }),
      text: async () => JSON.stringify({ messages: [], has_more: false }),
    };
  };
  t.after(() => {
    globalThis.fetch = originalFetch;
  });

  await fetchSessionHistoryPage('sess-1', { limit: 50 });
  await fetchSessionHistoryPage('sess-1', { limit: 50, beforeId: 0 });
  await fetchSessionHistoryPage('sess-1', { limit: 50, beforeId: -3 });
  await fetchSessionHistoryPage('sess-1', { limit: 50, beforeId: 120 });

  assert.equal(requestedUrls.length, 4);
  assert.equal(requestedUrls[0].includes('before_id='), false);
  assert.equal(requestedUrls[1].includes('before_id='), false);
  assert.equal(requestedUrls[2].includes('before_id='), false);
  assert.equal(requestedUrls[3].includes('before_id=120'), true);
});

test('olderMessagesToKeep preserves older pages only when freshOldestId overlaps', () => {
  const messages = [
    { id: 'm_10', role: 'user', content: 'old 1' },
    { id: 'm_11', role: 'assistant', content: 'old 2' },
    { id: 'm_20', role: 'user', content: 'overlap' },
    { id: 'm_21', role: 'assistant', content: 'latest' },
  ];

  assert.deepEqual(
    olderMessagesToKeep({ messages, oldestMessageId: 10 }, 20, true).map((m) => m.id),
    ['m_10', 'm_11'],
  );

  // No overlap when freshOldestId is not in messages
  assert.deepEqual(
    olderMessagesToKeep({ messages, oldestMessageId: 10 }, 19, true),
    [],
  );

  // Disabled when hasMore is false or oldestMessageId >= freshOldestId
  assert.deepEqual(
    olderMessagesToKeep({ messages, oldestMessageId: 10 }, 20, false),
    [],
  );
  assert.deepEqual(
    olderMessagesToKeep({ messages, oldestMessageId: 20 }, 20, true),
    [],
  );
});

test('mergeServerHistory deduplicates by server id and preserves chronological order', () => {
  const localMessages = [
    { id: 'm_10', serverMessageId: 10, role: 'user', content: 'hi' },
    { id: 'm_11', serverMessageId: 11, role: 'assistant', content: 'hello' },
  ];
  const incoming = [
    mapBackendMessage({ id: 10, role: 'user', content: 'hi' }),
    mapBackendMessage({ id: 11, role: 'assistant', content: 'hello' }),
    mapBackendMessage({ id: 12, role: 'user', content: 'next' }),
  ];

  let nextUid = 1;
  const merged = mergeServerHistory(localMessages, incoming, {
    audioStore: null,
    uid: () => `local_${nextUid++}`,
  });

  assert.deepEqual(
    merged.map((m) => m.role),
    ['user', 'assistant', 'user'],
  );
});
