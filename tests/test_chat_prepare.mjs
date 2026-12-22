import assert from 'node:assert/strict';
import test from 'node:test';
import { createConversation } from '../frontend/src/conversation.js';

test('typing opens the model connection at most every 20 seconds, and a failure stays quiet', async (t) => {
  let now = 1000;
  t.mock.method(performance, 'now', () => now);
  const calls = [];
  const conversation = createConversation({
    getActive: () => null,
    fetch: async (url, options) => { calls.push([url, options.method]); throw new Error('offline'); },
  });
  conversation.prepare();
  conversation.prepare();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls, [['/api/chat/prepare', 'POST']]);
  now += 20000;
  conversation.prepare();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls.length, 2);
});
