import { afterEach, beforeEach, describe, it } from 'node:test';
import assert from 'node:assert/strict';

import { waitForEngine } from '../frontend/src/controllers/engine_recovery.js';

const originalFetch = globalThis.fetch;
const originalNavigatorDescriptor = Object.getOwnPropertyDescriptor(globalThis, 'navigator');

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

beforeEach(() => {
  if (!globalThis.navigator) {
    Object.defineProperty(globalThis, 'navigator', {
      value: { onLine: true },
      configurable: true,
      writable: true,
    });
  }
});

afterEach(() => {
  globalThis.fetch = originalFetch;
  if (originalNavigatorDescriptor) {
    Object.defineProperty(globalThis, 'navigator', originalNavigatorDescriptor);
  } else {
    delete globalThis.navigator;
  }
});

describe('waitForEngine', () => {
  it('resolves immediately when engine is ready and reports progress', async () => {
    const progress = [];
    globalThis.fetch = async () => jsonResponse({ ready: true, state: 'ready', message: '在线' });

    const res = await waitForEngine({
      timeoutMs: 500,
      intervalMs: 10,
      onProgress: (s) => progress.push(s),
    });

    assert.equal(res.ready, true);
    assert.equal(res.state, 'ready');
    assert.equal(progress.length, 1);
    assert.equal(progress[0].state, 'ready');
  });

  it('retries through starting, 503, 429, and invalid payloads until ready', async () => {
    const progress = [];
    let calls = 0;
    globalThis.fetch = async () => {
      calls += 1;
      if (calls === 1) return jsonResponse({ ready: false, state: 'starting', message: '启动中' });
      if (calls === 2) return jsonResponse({ detail: 'busy' }, 503);
      if (calls === 3) return jsonResponse({ detail: 'rate limit' }, 429);
      if (calls === 4) return jsonResponse({ ready: true, state: 'starting' }); // invalid: ready !== (state === 'ready')
      return jsonResponse({ ready: true, state: 'ready', message: '已就绪' });
    };

    const res = await waitForEngine({
      timeoutMs: 2000,
      intervalMs: 5,
      onProgress: (s) => progress.push(s.state),
    });

    assert.equal(res.state, 'ready');
    assert.deepEqual(progress, ['starting', 'checking', 'checking', 'checking', 'ready']);
  });

  it('throws immediately on 4xx non-429 errors without retrying', async () => {
    let calls = 0;
    globalThis.fetch = async () => {
      calls += 1;
      return jsonResponse({ detail: 'unauthorized' }, 401);
    };

    await assert.rejects(
      () => waitForEngine({ timeoutMs: 500, intervalMs: 5 }),
      (err) => err.status === 401
    );
    assert.equal(calls, 1);
  });

  it('throws ENGINE_NOT_READY when state is failed or unavailable', async () => {
    globalThis.fetch = async () => jsonResponse({
      ready: false,
      state: 'failed',
      message: '模型加载失败',
    });

    await assert.rejects(
      () => waitForEngine({ timeoutMs: 500, intervalMs: 5 }),
      (err) => err.code === 'ENGINE_NOT_READY' && err.engineState === 'failed' && err.message === '模型加载失败'
    );
  });

  it('aborts cleanly when signal is aborted during sleep', async () => {
    const ac = new AbortController();
    globalThis.fetch = async () => {
      setTimeout(() => ac.abort(), 10);
      return jsonResponse({ ready: false, state: 'starting', message: '启动中' });
    };

    await assert.rejects(
      () => waitForEngine({ timeoutMs: 2000, intervalMs: 500, signal: ac.signal }),
      (err) => err.name === 'AbortError'
    );
  });

  it('returns checking timeout message when lastState is checking at deadline', async () => {
    globalThis.fetch = async () => jsonResponse({ detail: 'down' }, 502);

    const res = await waitForEngine({ timeoutMs: 30, intervalMs: 10 });
    assert.equal(res.ready, false);
    assert.equal(res.state, 'checking');
    assert.match(res.message, /暂时无法确认语音引擎状态/);
  });

  it('returns loading_slow timeout message when lastState is starting at deadline', async () => {
    globalThis.fetch = async () => jsonResponse({ ready: false, state: 'starting', message: '启动中' });

    const res = await waitForEngine({ timeoutMs: 30, intervalMs: 10 });
    assert.equal(res.ready, false);
    assert.equal(res.state, 'loading_slow');
    assert.match(res.message, /引擎加载时间较长/);
  });
});
