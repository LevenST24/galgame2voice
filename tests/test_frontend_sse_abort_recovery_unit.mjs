import assert from 'node:assert/strict';
import test from 'node:test';
import { streamChat } from '../frontend/src/ai.js';
import {
  extractServerId,
  isUnpersistedLocalReply,
  mapBackendMessage,
  retainLocalOnlyMessages,
} from '../frontend/src/session_sync.js';
import { fakeClock, microtasks } from './helpers/adv_dom.mjs';

function createControlledStream(t, { ok = true, status = 200, headers = {}, jsonBody = null } = {}) {
  const clock = fakeClock();
  t.mock.method(globalThis, 'setTimeout', clock.setTimeout);
  t.mock.method(globalThis, 'clearTimeout', clock.clearTimeout);
  t.mock.method(globalThis.performance, 'now', clock.now);

  let pending = null;
  let fail = null;
  let signal = null;
  let cancelled = 0;
  let released = 0;

  const reader = {
    read: () => new Promise((resolve, reject) => {
      pending = resolve;
      fail = reject;
    }),
    async cancel() {
      cancelled += 1;
      pending?.({ done: true });
      pending = null;
    },
    releaseLock() {
      released += 1;
    },
  };

  const chunks = [];
  const audio = [];
  const events = [];
  const ends = [];

  const stop = streamChat({
    prompt: 'hello',
    sessionId: 's_test',
    idleTimeoutMs: 5000,
    fetch: async (_url, options) => {
      signal = options.signal;
      if (!ok) {
        return {
          ok: false,
          status,
          headers: new Headers(headers),
          json: async () => jsonBody ?? {},
        };
      }
      return {
        ok: true,
        status,
        headers: new Headers(headers),
        body: { getReader: () => reader },
      };
    },
    onChunk: (full, delta) => chunks.push({ full, delta }),
    onAudio: (url, meta) => audio.push({ url, meta }),
    onEvent: (event, data) => events.push({ event, data }),
    onEnd: (text, meta) => ends.push({ text, ...meta }),
  });

  t.after(async () => {
    stop();
    await microtasks();
  });

  const pushRaw = async (text) => {
    const resolve = pending;
    pending = null;
    fail = null;
    assert.ok(resolve, 'reader.read() must be pending before pushing');
    resolve({ done: false, value: new TextEncoder().encode(text) });
    await microtasks();
  };

  const closeStream = async () => {
    const resolve = pending;
    pending = null;
    fail = null;
    assert.ok(resolve, 'reader.read() must be pending before closing');
    resolve({ done: true });
    await microtasks();
  };

  const dropStream = async (err) => {
    const reject = fail;
    pending = null;
    fail = null;
    assert.ok(reject, 'reader.read() must be pending before dropping');
    reject(err);
    await microtasks();
  };

  return {
    stop,
    chunks,
    audio,
    events,
    ends,
    pushRaw,
    closeStream,
    dropStream,
    get signal() { return signal; },
    get cancelled() { return cancelled; },
    get released() { return released; },
  };
}

test('SSE parser handles split frames, CRLF delimiters, audio_chunk, and done metadata', async (t) => {
  const h = createControlledStream(t);
  await microtasks();

  // Split across two reads with CRLF and a comment line
  await h.pushRaw(': keep-alive\r\n\r\nevent: text\r\ndata: {"delta_chi');
  await h.pushRaw('nese":"你好"}\r\n\r\n');
  assert.equal(h.chunks.length, 1);
  assert.deepEqual(h.chunks[0], { full: '你好', delta: '你好' });

  // Malformed JSON frame is ignored without crashing
  await h.pushRaw('event: text\ndata: {bad_json\n\n');
  assert.equal(h.chunks.length, 1);

  // audio_chunk + done
  await h.pushRaw('event: audio_chunk\ndata: {"audio_url":"/audio/1.wav","sentence":"你好","emotion":"happy"}\n\n');
  assert.equal(h.audio.length, 1);
  assert.equal(h.audio[0].url, '/audio/1.wav');

  await h.pushRaw('event: done\ndata: {"message_id":42}\n\n');
  assert.equal(h.ends.length, 1);
  assert.equal(h.ends[0].text, '你好');
  assert.equal(h.ends[0].messageId, 42);
  assert.equal(h.released, 1);
});

test('abort/stop-generation mid-turn cancels reader, aborts fetch, and settles once with partial text', async (t) => {
  const h = createControlledStream(t);
  await microtasks();

  await h.pushRaw('event: text\ndata: {"delta_chinese":"第一句。"}\n\n');
  assert.equal(h.chunks.length, 1);

  h.stop();
  h.stop(); // idempotent
  await microtasks();

  assert.equal(h.signal.aborted, true);
  assert.equal(h.cancelled, 1);
  assert.equal(h.released, 1);
  assert.equal(h.ends.length, 1);
  assert.equal(h.ends[0].cancelled, true);
  assert.equal(h.ends[0].text, '第一句。');
});

test('network drop mid-turn after receiving reply preserves text and reports connection drop', async (t) => {
  const h = createControlledStream(t);
  await microtasks();

  await h.pushRaw('event: text\ndata: {"delta_chinese":"半截回复"}\n\n');
  await h.dropStream(new TypeError('network error'));

  assert.equal(h.ends.length, 1);
  assert.equal(h.ends[0].text, '半截回复');
  assert.equal(h.ends[0].cancelled, false);
  assert.match(h.ends[0].error, /连接中断/);
  assert.equal(h.released, 1);
});

test('SSE error event formats turn_unavailable and preserves receivedReply context', async (t) => {
  const h = createControlledStream(t);
  await microtasks();

  await h.pushRaw('event: error\ndata: {"error_code":"turn_unavailable"}\n\n');
  assert.equal(h.ends.length, 1);
  assert.match(h.ends[0].error, /对话已被删除或清空/);
});

test('session_sync helpers handle 409 turnConflict and retain local-only messages', () => {
  const unpersisted = { role: 'assistant', content: 'hi', serverUserMessageId: 10 };
  assert.equal(isUnpersistedLocalReply(unpersisted), true);

  const conflicted = { ...unpersisted, turnConflict: true };
  assert.equal(isUnpersistedLocalReply(conflicted), false);

  const persisted = mapBackendMessage({
    id: 99,
    role: 'assistant',
    content_chinese: '你好',
    content_japanese: 'こんにちは',
    created_at: 1700000000,
  });
  assert.equal(extractServerId(persisted), 99);
  assert.equal(isUnpersistedLocalReply(persisted), false);

  const localFailed = { id: 'tmp_1', role: 'user', content: 'retry me', failed: true };
  const retained = retainLocalOnlyMessages([persisted, localFailed]);
  assert.deepEqual(retained, [localFailed]);
});
