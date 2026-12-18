import test from 'node:test';
import assert from 'node:assert/strict';

import { resolveTurnReplyIdentity } from '../frontend/src/controllers/turn_reply_identity.js';
import {
  PERSONA_MAX_CHARS,
  VOICE_NAME_MAX_CHARS,
  PROMPT_TEXT_MAX_CHARS,
  charCount,
  tooLongMessage,
  askOwnVoiceSameName,
} from '../frontend/src/controllers/voice_custom.js';

// ---------------------------------------------------------------------------
// turn_reply_identity.js
// ---------------------------------------------------------------------------

test('resolveTurnReplyIdentity rejects invalid sessionId values', async () => {
  for (const bad of ['', '   ', null, undefined, 123, {}]) {
    await assert.rejects(
      () => resolveTurnReplyIdentity({
        sessionId: /** @type {any} */ (bad),
        userMessageId: 1,
        request: async () => { throw new Error('should not be called'); },
      }),
      /无效的会话标识/,
    );
  }
});

test('resolveTurnReplyIdentity rejects invalid userMessageId values', async () => {
  for (const bad of [0, -1, 1.5, NaN, Infinity, Number.MAX_SAFE_INTEGER + 1, '1', null]) {
    await assert.rejects(
      () => resolveTurnReplyIdentity({
        sessionId: 'sess-1',
        userMessageId: /** @type {any} */ (bad),
        request: async () => { throw new Error('should not be called'); },
      }),
      /无效的用户消息标识/,
    );
  }
});

test('resolveTurnReplyIdentity throws AbortError immediately when signal is pre-aborted', async () => {
  const controller = new AbortController();
  controller.abort();
  let called = false;
  await assert.rejects(
    () => resolveTurnReplyIdentity({
      sessionId: 'sess-1',
      userMessageId: 10,
      signal: controller.signal,
      request: async () => {
        called = true;
        return null;
      },
    }),
    (err) => err?.name === 'AbortError',
  );
  assert.equal(called, false);
});

test('resolveTurnReplyIdentity propagates checkCurrent failure before request and before return', async () => {
  await assert.rejects(
    () => resolveTurnReplyIdentity({
      sessionId: 'sess-1',
      userMessageId: 10,
      checkCurrent: () => { throw new Error('stale-before'); },
      request: async () => ({ status: 'ready', session_id: 'sess-1', user_message_id: 10, message_id: 20 }),
    }),
    /stale-before/,
  );

  let checks = 0;
  await assert.rejects(
    () => resolveTurnReplyIdentity({
      sessionId: 'sess-1',
      userMessageId: 10,
      checkCurrent: () => {
        checks += 1;
        if (checks === 3) throw new Error('stale-after');
      },
      request: async () => ({ status: 'ready', session_id: 'sess-1', user_message_id: 10, message_id: 20 }),
    }),
    /stale-after/,
  );
});

test('resolveTurnReplyIdentity returns ready result and verifies query parameters', async () => {
  let seenUrl = '';
  const payload = { status: 'ready', session_id: 'sess-1', user_message_id: 42, message_id: 99, extra: 'ok' };
  const result = await resolveTurnReplyIdentity({
    sessionId: 'sess-1',
    userMessageId: 42,
    request: async (url) => {
      seenUrl = String(url);
      return payload;
    },
  });
  assert.equal(seenUrl, '/api/chat/turn-reply?session_id=sess-1&user_message_id=42');
  assert.deepEqual(result, { status: 'ready', messageId: 99, data: payload });
});

test('resolveTurnReplyIdentity rejects ready payload with invalid message_id or mismatched echo keys', async () => {
  await assert.rejects(
    () => resolveTurnReplyIdentity({
      sessionId: 'sess-1',
      userMessageId: 10,
      request: async () => ({ status: 'ready', session_id: 'other', user_message_id: 10, message_id: 20 }),
    }),
    /不匹配/,
  );

  await assert.rejects(
    () => resolveTurnReplyIdentity({
      sessionId: 'sess-1',
      userMessageId: 10,
      request: async () => ({ status: 'ready', session_id: 'sess-1', user_message_id: 11, message_id: 20 }),
    }),
    /不匹配/,
  );

  for (const badId of [0, -5, 1.2, '20', null]) {
    await assert.rejects(
      () => resolveTurnReplyIdentity({
        sessionId: 'sess-1',
        userMessageId: 10,
        request: async () => ({ status: 'ready', session_id: 'sess-1', user_message_id: 10, message_id: badId }),
      }),
      /有效的回复编号/,
    );
  }
});

test('resolveTurnReplyIdentity handles unanswered, gone, ambiguous, and unknown statuses', async () => {
  const unanswered = await resolveTurnReplyIdentity({
    sessionId: 'sess-1',
    userMessageId: 10,
    request: async () => ({ status: 'unanswered', session_id: 'sess-1', user_message_id: 10 }),
  });
  assert.deepEqual(unanswered, { status: 'unanswered' });

  await assert.rejects(
    () => resolveTurnReplyIdentity({
      sessionId: 'sess-1',
      userMessageId: 10,
      request: async () => ({ status: 'gone', session_id: 'sess-1', user_message_id: 10 }),
    }),
    /对话已被删除或清空/,
  );

  await assert.rejects(
    () => resolveTurnReplyIdentity({
      sessionId: 'sess-1',
      userMessageId: 10,
      request: async () => ({ status: 'ambiguous', session_id: 'sess-1', user_message_id: 10 }),
    }),
    /存在多条匹配的回复记录/,
  );

  await assert.rejects(
    () => resolveTurnReplyIdentity({
      sessionId: 'sess-1',
      userMessageId: 10,
      request: async () => ({ status: 'unexpected', session_id: 'sess-1', user_message_id: 10 }),
    }),
    /未知的回复状态/,
  );
});

test('resolveTurnReplyIdentity retries pending then succeeds, and reports terminal pending/unavailable/timeout', async () => {
  let calls = 0;
  const ok = await resolveTurnReplyIdentity({
    sessionId: 'sess-1',
    userMessageId: 10,
    maxAttempts: 3,
    delayMs: 1,
    totalBudgetMs: 1000,
    request: async () => {
      calls += 1;
      if (calls === 1) return { status: 'pending', session_id: 'sess-1', user_message_id: 10 };
      return { status: 'ready', session_id: 'sess-1', user_message_id: 10, message_id: 77 };
    },
  });
  assert.equal(calls, 2);
  assert.equal(ok.status, 'ready');
  assert.equal(/** @type {any} */ (ok).messageId, 77);

  await assert.rejects(
    () => resolveTurnReplyIdentity({
      sessionId: 'sess-1',
      userMessageId: 10,
      maxAttempts: 2,
      delayMs: 1,
      totalBudgetMs: 1000,
      request: async () => ({ status: 'pending', session_id: 'sess-1', user_message_id: 10 }),
    }),
    /中断回复尚未就绪/,
  );

  await assert.rejects(
    () => resolveTurnReplyIdentity({
      sessionId: 'sess-1',
      userMessageId: 10,
      maxAttempts: 2,
      delayMs: 1,
      totalBudgetMs: 1000,
      request: async () => ({ status: 'unavailable', session_id: 'sess-1', user_message_id: 10 }),
    }),
    /服务暂不可读/,
  );

  await assert.rejects(
    () => resolveTurnReplyIdentity({
      sessionId: 'sess-1',
      userMessageId: 10,
      maxAttempts: 2,
      delayMs: 1,
      totalBudgetMs: 1000,
      request: async () => {
        const err = new Error('timed out');
        /** @type {any} */ (err).code = 'REQUEST_TIMEOUT';
        throw err;
      },
    }),
    /查询中断回复超时/,
  );
});

test('resolveTurnReplyIdentity rethrows 401/403 immediately without retrying', async () => {
  for (const status of [401, 403]) {
    let attempts = 0;
    await assert.rejects(
      () => resolveTurnReplyIdentity({
        sessionId: 'sess-1',
        userMessageId: 10,
        maxAttempts: 3,
        delayMs: 1,
        request: async () => {
          attempts += 1;
          const err = new Error(`HTTP ${status}`);
          /** @type {any} */ (err).status = status;
          throw err;
        },
      }),
      (err) => err?.status === status,
    );
    assert.equal(attempts, 1);
  }
});

test('resolveTurnReplyIdentity aborts during backoff sleep', async () => {
  const controller = new AbortController();
  const promise = resolveTurnReplyIdentity({
    sessionId: 'sess-1',
    userMessageId: 10,
    signal: controller.signal,
    maxAttempts: 2,
    delayMs: 200,
    totalBudgetMs: 1000,
    request: async () => ({ status: 'pending', session_id: 'sess-1', user_message_id: 10 }),
  });
  setTimeout(() => controller.abort(), 10);
  await assert.rejects(promise, (err) => err?.name === 'AbortError');
});

// ---------------------------------------------------------------------------
// voice_custom.js
// ---------------------------------------------------------------------------

test('voice_custom charCount and tooLongMessage handle code points and limits', () => {
  assert.equal(PERSONA_MAX_CHARS, 20000);
  assert.equal(VOICE_NAME_MAX_CHARS, 100);
  assert.equal(PROMPT_TEXT_MAX_CHARS, 500);

  assert.equal(charCount(''), 0);
  assert.equal(charCount('abc'), 3);
  assert.equal(charCount('中文'), 2);
  // Surrogate pair emoji counts as 1 code point, not 2 UTF-16 code units.
  assert.equal('😀'.length, 2);
  assert.equal(charCount('😀'), 1);
  assert.equal(charCount('a😀中'), 3);

  assert.equal(
    tooLongMessage('音色名称', 100, 'a'.repeat(101)),
    '「音色名称」最多 100 字，现在有 101 字，请删减后再保存。',
  );
});

test('askOwnVoiceSameName falls back to window.confirm when modal elements are absent', async () => {
  const prevWindow = globalThis.window;
  const prevDocument = globalThis.document;
  try {
    globalThis.document = /** @type {any} */ ({ getElementById: () => null });

    const prompts = [];
    globalThis.window = /** @type {any} */ ({
      confirm: (msg) => {
        prompts.push(msg);
        return true;
      },
    });
    assert.equal(await askOwnVoiceSameName({ names: ['Sakura'], suffix: '（自定义）' }), 'keep_both');
    assert.equal(prompts.length, 1);
    assert.match(prompts[0], /「Sakura」/);
    assert.match(prompts[0], /「Sakura（自定义）」/);

    let callIndex = 0;
    globalThis.window = /** @type {any} */ ({
      confirm: () => {
        callIndex += 1;
        return callIndex === 2;
      },
    });
    assert.equal(await askOwnVoiceSameName({}), 'replace');

    globalThis.window = /** @type {any} */ ({ confirm: () => false });
    assert.equal(await askOwnVoiceSameName({ names: ['A', 'B'] }), null);
  } finally {
    globalThis.window = prevWindow;
    globalThis.document = prevDocument;
  }
});
