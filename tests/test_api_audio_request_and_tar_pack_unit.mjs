import assert from 'node:assert/strict';
import test from 'node:test';

import {
  activateProvider,
  clearProviderKey,
  fetchProviders,
  fetchSystemVersion,
  forkSession,
  providerTestResultFromError,
  renameSession,
  saveProvider,
  searchChatMessages,
  testProviderConnection,
} from '../frontend/src/api.js';
import { withAudioDeadline } from '../frontend/src/audio_request.js';
import { packTarBlob } from '../frontend/src/tar_pack.js';

function withMockFetch(handler, fn) {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = handler;
  return Promise.resolve().then(fn).finally(() => {
    globalThis.fetch = originalFetch;
  });
}

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

// --- api.js ---

test('providerTestResultFromError rethrows errors without HTTP status', () => {
  const err = new Error('network down');
  assert.throws(() => providerTestResultFromError(err), (e) => e === err);
});

test('providerTestResultFromError maps HTTP error with full diagnostic data and defaults', () => {
  const fullErr = Object.assign(new Error('bad gateway'), {
    status: 502,
    data: {
      error: 'Upstream failed',
      error_code: 'UPSTREAM_502',
      error_title: 'Gateway Error',
      diagnostic: 'trace-1',
      status_code: 502,
      diagnostic_code: 'D502',
      summary_zh: '上游错误',
      action_zh: '请重试',
      retryable: true,
    },
  });
  assert.deepEqual(providerTestResultFromError(fullErr), {
    success: false,
    message: 'bad gateway',
    error: 'Upstream failed',
    error_code: 'UPSTREAM_502',
    error_title: 'Gateway Error',
    diagnostic: 'trace-1',
    status_code: 502,
    latency_ms: 0,
    diagnostic_code: 'D502',
    summary_zh: '上游错误',
    action_zh: '请重试',
    retryable: true,
  });

  const minimalErr = Object.assign(new Error('timeout'), { status: 504 });
  assert.deepEqual(providerTestResultFromError(minimalErr), {
    success: false,
    message: 'timeout',
    error: 'timeout',
    error_code: null,
    error_title: null,
    diagnostic: null,
    status_code: 504,
    latency_ms: 0,
    diagnostic_code: null,
    summary_zh: null,
    action_zh: null,
    retryable: null,
  });
});

test('api provider endpoints construct expected URLs, methods, and payloads', async () => {
  const calls = [];
  await withMockFetch(async (url, init = {}) => {
    calls.push({ url: String(url), method: init.method || 'GET', body: init.body, headers: init.headers });
    return jsonResponse({ ok: true });
  }, async () => {
    await fetchProviders();
    await saveProvider({ id: 'openai', api_key: 'sk-1' });
    await clearProviderKey('a/b');
    await activateProvider('a b');
    await fetchSystemVersion();
    await fetchSystemVersion(false);
  });

  assert.equal(calls[0].url, '/api/providers');
  assert.equal(calls[0].method, 'GET');

  assert.equal(calls[1].url, '/api/providers');
  assert.equal(calls[1].method, 'POST');
  assert.equal(calls[1].body, JSON.stringify({ id: 'openai', api_key: 'sk-1' }));

  assert.equal(calls[2].url, '/api/providers/a%2Fb/api_key');
  assert.equal(calls[2].method, 'DELETE');

  assert.equal(calls[3].url, '/api/providers/a%20b/activate');
  assert.equal(calls[3].method, 'POST');

  assert.equal(calls[4].url, '/api/system/version?check_remote=true');
  assert.equal(calls[5].url, '/api/system/version?check_remote=false');
});

test('testProviderConnection returns response on success, maps HTTP errors, and rethrows network errors', async () => {
  const ac = new AbortController();
  await withMockFetch(async (_url, init) => {
    assert.ok(init.signal);
    return jsonResponse({ success: true, latency_ms: 12 });
  }, async () => {
    const res = await testProviderConnection({ id: 'openai' }, { signal: ac.signal });
    assert.deepEqual(res, { success: true, latency_ms: 12 });
  });

  await withMockFetch(async () => jsonResponse({ error: 'invalid key', error_code: 'AUTH' }, 401), async () => {
    const res = await testProviderConnection({ id: 'openai' });
    assert.equal(res.success, false);
    assert.equal(res.status_code, 401);
    assert.equal(res.error_code, 'AUTH');
  });

  await withMockFetch(async () => {
    throw new TypeError('Failed to fetch');
  }, async () => {
    await assert.rejects(() => testProviderConnection({ id: 'openai' }), /无法连接本机服务/);
  });
});

test('searchChatMessages builds query parameters and omits invalid optional filters', async () => {
  const urls = [];
  await withMockFetch(async (url) => {
    urls.push(String(url));
    return jsonResponse({ items: [] });
  }, async () => {
    await searchChatMessages({ q: 'hello', characterId: 42, role: 'user', limit: 10, offset: 20 });
    await searchChatMessages({ q: null, characterId: '', role: 'system' });
    await searchChatMessages({ q: 'hello', limit: 30, cursor: 'abc_-1' });
  });

  assert.equal(urls[0], '/api/chat/search?q=hello&character_id=42&role=user&limit=10&offset=20');
  assert.equal(urls[1], '/api/chat/search?q=&limit=30&offset=0');
  assert.equal(urls[2], '/api/chat/search?q=hello&limit=30&cursor=abc_-1');
});

test('renameSession and forkSession encode sessionId and sanitize payloads', async () => {
  const calls = [];
  await withMockFetch(async (url, init) => {
    calls.push({ url: String(url), method: init.method, body: JSON.parse(init.body) });
    return jsonResponse({ ok: true });
  }, async () => {
    await renameSession('s/1', '  New Title  ');
    await forkSession('s/1', { upToMessageId: 5, title: '  Branch  ' });
    await forkSession('s/1', { upToMessageId: 0, title: '   ' });
  });

  assert.equal(calls[0].url, '/api/chat/sessions/s%2F1');
  assert.equal(calls[0].method, 'PATCH');
  assert.deepEqual(calls[0].body, { title: 'New Title' });

  assert.equal(calls[1].url, '/api/chat/sessions/s%2F1/fork');
  assert.equal(calls[1].method, 'POST');
  assert.deepEqual(calls[1].body, { up_to_message_id: 5, title: 'Branch' });

  assert.deepEqual(calls[2].body, {});
});

// --- audio_request.js ---

test('withAudioDeadline resolves when operation completes before timeout', async () => {
  const result = await withAudioDeadline(async (signal) => {
    assert.equal(signal.aborted, false);
    return 'ok';
  }, { timeoutMs: 200 });
  assert.equal(result, 'ok');
});

test('withAudioDeadline rejects immediately if signal is already aborted', async () => {
  const ac = new AbortController();
  ac.abort();
  let called = false;
  await assert.rejects(
    () => withAudioDeadline(async () => { called = true; return 'x'; }, { signal: ac.signal }),
    (err) => err.name === 'AbortError',
  );
  assert.equal(called, false);
});

test('withAudioDeadline aborts inner signal when external signal aborts mid-flight', async () => {
  const ac = new AbortController();
  let innerSignal;
  const promise = withAudioDeadline((signal) => {
    innerSignal = signal;
    return new Promise(() => {});
  }, { signal: ac.signal, timeoutMs: 5000 });

  ac.abort();
  await assert.rejects(() => promise, (err) => err.name === 'AbortError');
  assert.equal(innerSignal.aborted, true);
});

test('withAudioDeadline rejects with AUDIO_TIMEOUT when timeoutMs elapses', async () => {
  let innerSignal;
  await assert.rejects(
    () => withAudioDeadline((signal) => {
      innerSignal = signal;
      return new Promise(() => {});
    }, { timeoutMs: 20 }),
    (err) => err.code === 'AUDIO_TIMEOUT',
  );
  assert.equal(innerSignal.aborted, true);
});

// --- tar_pack.js ---

test('packTarBlob returns 1024-byte zero trailer for empty or nullish entries', async () => {
  const blob = packTarBlob([]);
  assert.equal(blob.type, 'application/x-tar');
  const buf = new Uint8Array(await blob.arrayBuffer());
  assert.equal(buf.length, 1024);
  assert.equal(buf.every((b) => b === 0), true);

  const skipped = packTarBlob([{ path: 'ignored.txt', file: null }]);
  assert.equal(skipped.size, 1024);
});

test('packTarBlob validates entry paths and file sizes', () => {
  const dummy = new Blob(['x']);
  assert.throws(() => packTarBlob([{ path: '///', file: dummy }]), /空路径/);
  assert.throws(() => packTarBlob([{ path: 'a\0b.txt', file: dummy }]), /非法字符/);
  assert.throws(() => packTarBlob([{ path: '../secret.txt', file: dummy }]), /不合法/);
  assert.throws(() => packTarBlob([{ path: 'a/./b.txt', file: dummy }]), /不合法/);

  const huge = { size: 0o77777777777 + 1, lastModified: 0 };
  assert.throws(() => packTarBlob([{ path: 'huge.bin', file: huge }]), /8 GiB/);

  const tooLong = `${'a'.repeat(16 * 1024 + 1)}.txt`;
  assert.throws(() => packTarBlob([{ path: tooLong, file: dummy }]), /过长/);
});

test('packTarBlob writes valid ustar header, normalizes backslashes, and pads to 512-byte blocks', async () => {
  const content = new TextEncoder().encode('hello');
  const file = new Blob([content]);
  const blob = packTarBlob([{ path: '\\dir\\sub\\hi.txt', file }]);
  const buf = new Uint8Array(await blob.arrayBuffer());

  // 512 header + 512 data block + 1024 EOF trailer = 2048
  assert.equal(buf.length, 2048);
  const dec = new TextDecoder();
  assert.equal(dec.decode(buf.subarray(0, 15)), 'dir/sub/hi.txt\0');
  assert.equal(dec.decode(buf.subarray(257, 265)), 'ustar\x0000');
  assert.equal(String.fromCharCode(buf[156]), '0');
  assert.equal(dec.decode(buf.subarray(512, 517)), 'hello');

  // Verify ustar checksum
  let sum = 0;
  for (let i = 0; i < 512; i++) {
    sum += (i >= 148 && i < 156) ? 0x20 : buf[i];
  }
  const storedChk = parseInt(dec.decode(buf.subarray(148, 154)), 8);
  assert.equal(storedChk, sum);
});

test('packTarBlob emits pax header for paths exceeding ustar name/prefix limits', async () => {
  const longName = `${'x'.repeat(120)}.wav`;
  const blob = packTarBlob([{ path: longName, file: new Blob(['ab']) }]);
  const buf = new Uint8Array(await blob.arrayBuffer());
  const dec = new TextDecoder();

  assert.equal(dec.decode(buf.subarray(0, 14)), '././@PaxHeader');
  assert.equal(String.fromCharCode(buf[156]), 'x');
  const paxPayload = dec.decode(buf.subarray(512, 1024));
  assert.equal(paxPayload.includes(`path=${longName}\n`), true);
});
