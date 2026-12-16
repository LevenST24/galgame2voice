import test from 'node:test';
import assert from 'node:assert/strict';

const { createConversation } = await import('../frontend/src/conversation.js');

function createHarness(overrides = {}) {
  const session = {
    id: 's_1',
    title: '新对话',
    messages: [],
    settings: { systemPrompt: '', voiceProfileId: null, temperature: 0.7, topP: 1, maxTokens: 1024, maxContext: 20 },
    loadingOlder: false,
    updatedAt: 1000,
  };
  const state = { sessions: [session], activeId: session.id, global: { voiceMode: false, ttsPreset: '' } };
  let idSeq = 0;
  const blockedMessages = [];
  let micCleared = 0;
  let savedCount = 0;
  let persistedCount = 0;

  const conv = createConversation({
    state,
    getActive: () => state.sessions.find(s => s.id === state.activeId) || null,
    getSession: (id) => state.sessions.find(s => s.id === id) || null,
    addMessage: (role, content, sessionId = state.activeId) => {
      const target = state.sessions.find(s => s.id === sessionId);
      const msg = { id: `m_local_${++idSeq}`, role, content, ts: Date.now(), lines: [] };
      target.messages.push(msg);
      return msg;
    },
    uid: (prefix = 'id') => `${prefix}_${++idSeq}`,
    saveState: () => { savedCount += 1; return true; },
    persistSession: async () => { persistedCount += 1; },
    isSessionDeleting: () => false,
    audioStore: new Map(),
    putCachedAudioBlob: async () => {},
    fetchAndCacheAudio: async () => new Blob(['a']),
    audioPlayer: { isPlaying: false, stopLine: () => {} },
    getCurrentVoice: () => null,
    stopCurrentVoice: () => {},
    clearMicTimers: () => { micCleared += 1; },
    takePendingVoice: null,
    deferMicSend: () => false,
    beforeSend: () => {},
    onBlocked: (msg) => { blockedMessages.push(msg); },
    fetch: async () => new Response('', { status: 200 }),
    ...overrides,
  });

  return {
    conv,
    state,
    session,
    blockedMessages,
    getMicCleared: () => micCleared,
    getSavedCount: () => savedCount,
    getPersistedCount: () => persistedCount,
  };
}

test('conversation: send guards block empty, missing session, loadingOlder, deleting, >4000 chars, and deferMicSend', () => {
  // Empty text
  {
    const h = createHarness();
    assert.equal(h.conv.send('   '), false);
    assert.equal(h.blockedMessages.length, 0);
  }

  // No active session
  {
    const h = createHarness();
    h.state.activeId = null;
    assert.equal(h.conv.send('hello'), false);
    assert.equal(h.getMicCleared(), 1);
  }

  // loadingOlder
  {
    const h = createHarness();
    h.session.loadingOlder = true;
    assert.equal(h.conv.busyReason, 'loading_older');
    assert.equal(h.conv.busy, true);
    assert.equal(h.conv.canSend, false);
    assert.equal(h.conv.send('hello'), false);
    assert.equal(h.blockedMessages.length, 1);
  }

  // isSessionDeleting
  {
    const h = createHarness({ isSessionDeleting: () => true });
    assert.equal(h.conv.busyReason, 'deleting');
    assert.equal(h.conv.canSend, false);
    assert.equal(h.conv.send('hello'), false);
    assert.equal(h.blockedMessages.length, 1);
  }

  // > 4000 chars
  {
    const h = createHarness();
    assert.equal(h.conv.send('a'.repeat(4001)), false);
    assert.equal(h.blockedMessages.length, 1);
    assert.match(h.blockedMessages[0], /4000/);
  }

  // deferMicSend
  {
    const h = createHarness({ deferMicSend: () => true });
    assert.equal(h.conv.send('hello'), false);
    assert.equal(h.session.messages.length, 0);
  }
});

test('conversation: send streams SSE response and emits turnstart, text, done', async () => {
  const sseBody = [
    'event: delta\ndata: {"delta":"你好"}\n\n',
    'event: done\ndata: {"chinese":"你好","server_message_id":101,"server_user_message_id":100}\n\n',
  ].join('');
  const stream = new ReadableStream({
    start(controller) {
      controller.enqueue(new TextEncoder().encode(sseBody));
      controller.close();
    },
  });

  const h = createHarness({
    fetch: async () => new Response(stream, {
      status: 200,
      headers: { 'Content-Type': 'text/event-stream' },
    }),
  });

  const events = [];
  h.conv.on('turnstart', (e) => events.push(['turnstart', e]));
  h.conv.on('text', (e) => events.push(['text', e]));
  const donePromise = new Promise((resolve, reject) => {
    h.conv.on('done', (e) => { events.push(['done', e]); resolve(e); });
    h.conv.on('error', (e) => { reject(new Error(`unexpected error event: ${e?.error?.message || e?.error || 'unknown'}`)); });
  });

  const started = h.conv.send('早安');
  assert.equal(started, true);
  assert.equal(h.conv.busyReason, 'replying');

  const doneEvent = await donePromise;
  assert.equal(h.conv.busyReason, null);
  assert.equal(doneEvent.message.content, '你好');
  assert.ok(events.some(([type]) => type === 'turnstart'));
  assert.ok(events.some(([type]) => type === 'text'));
  assert.ok(h.getSavedCount() >= 1);
});

test('conversation: stop() cancels an in-flight turn and emits cancelled', async () => {
  let fetchSignal = null;
  const h = createHarness({
    fetch: (_url, init) => {
      fetchSignal = init?.signal;
      return new Promise((_resolve, reject) => {
        init?.signal?.addEventListener('abort', () => {
          reject(new DOMException('Aborted', 'AbortError'));
        });
      });
    },
  });

  const cancelledPromise = new Promise((resolve) => {
    h.conv.on('cancelled', (e) => resolve(e));
  });

  assert.equal(h.conv.send('测试取消'), true);
  assert.equal(h.conv.busy, true);
  h.conv.stop();
  assert.equal(fetchSignal?.aborted, true);

  const cancelled = await cancelledPromise;
  assert.equal(h.conv.busy, false);
  assert.equal(cancelled.kind, null);
});

test('conversation: event listener errors are caught without breaking other listeners', () => {
  const h = createHarness();
  let secondCalled = false;
  const origError = console.error;
  console.error = () => {};
  try {
    h.conv.on('turnstart', () => { throw new Error('boom'); });
    h.conv.on('turnstart', () => { secondCalled = true; });
    h.conv.send('hello');
    assert.equal(secondCalled, true);
  } finally {
    console.error = origError;
  }
});
