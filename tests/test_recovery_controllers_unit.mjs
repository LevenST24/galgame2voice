import assert from 'node:assert/strict';
import test from 'node:test';

import { runSettingsMutation, saveConfirmedConfig } from '../frontend/src/controllers/config_recovery.js';
import { waitForEngine } from '../frontend/src/controllers/engine_recovery.js';
import { activateConfirmedProvider, saveConfirmedProvider } from '../frontend/src/controllers/provider_recovery.js';

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function withMockFetch(handler, fn) {
  const originalFetch = globalThis.fetch;
  globalThis.fetch = handler;
  return Promise.resolve().then(fn).finally(() => {
    globalThis.fetch = originalFetch;
  });
}

// --- config_recovery.js ---

test('runSettingsMutation executes immediately when idle and serializes concurrent operations', async () => {
  const order = [];
  let releaseFirst;
  const firstGate = new Promise((resolve) => { releaseFirst = resolve; });

  const p1 = runSettingsMutation(async () => {
    order.push('first:start');
    await firstGate;
    order.push('first:end');
    return 'r1';
  });
  const p2 = runSettingsMutation(async () => {
    order.push('second:run');
    return 'r2';
  });

  assert.deepEqual(order, ['first:start']);
  releaseFirst();
  assert.deepEqual(await Promise.all([p1, p2]), ['r1', 'r2']);
  assert.deepEqual(order, ['first:start', 'first:end', 'second:run']);
});

test('runSettingsMutation skips queued mutations with CONFIG_WRITE_SKIPPED after a failure, then recovers', async () => {
  const rootCause = new Error('boom');
  let releaseFirst;
  const firstGate = new Promise((resolve) => { releaseFirst = resolve; });
  let queuedInvoked = false;

  const p1 = runSettingsMutation(async () => {
    await firstGate;
    throw rootCause;
  });
  const p2 = runSettingsMutation(async () => {
    queuedInvoked = true;
    return 'should-not-run';
  });

  releaseFirst();
  await assert.rejects(p1, (err) => err === rootCause);
  await assert.rejects(p2, (err) => err.code === 'CONFIG_WRITE_SKIPPED' && err.cause === rootCause);
  assert.equal(queuedInvoked, false);

  const recovered = await runSettingsMutation(async () => 'recovered');
  assert.equal(recovered, 'recovered');
});

test('runSettingsMutation handles synchronous throw in operation', async () => {
  await assert.rejects(
    runSettingsMutation(() => { throw new Error('sync fail'); }),
    (err) => err.message === 'sync fail',
  );
});

test('saveConfirmedConfig deep-clones payload and returns POST response on success', async () => {
  const calls = [];
  const payload = { gpt_sovits_url: 'http://127.0.0.1:9880', volume: 0.8 };
  await withMockFetch(async (url, init) => {
    calls.push({ url, method: init.method, body: JSON.parse(init.body) });
    return jsonResponse({ ok: true, settings: payload });
  }, async () => {
    const promise = saveConfirmedConfig(payload);
    payload.volume = 0.1; // Mutating after call must not affect cloned snapshot
    const res = await promise;
    assert.equal(res.ok, true);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, '/api/config');
    assert.equal(calls[0].method, 'POST');
    assert.equal(calls[0].body.volume, 0.8);
  });
});

test('saveConfirmedConfig verifies via GET after network disconnect or 5xx and confirms matching settings', async () => {
  // Network disconnect (!error.status) -> confirmed_after_disconnect: true
  await withMockFetch(async (_url, init) => {
    if (init.method === 'POST') throw new TypeError('Failed to fetch');
    return jsonResponse({ settings: { volume: 0.75, extra: 'ignored' } });
  }, async () => {
    const res = await saveConfirmedConfig({ volume: 0.75, omitted: undefined });
    assert.equal(res.confirmed_after_disconnect, true);
    assert.equal(res.settings.volume, 0.75);
  });

  // 502 Bad Gateway -> confirmed_after_disconnect: false
  await withMockFetch(async (_url, init) => {
    if (init.method === 'POST') return jsonResponse({ detail: 'bad gateway' }, 502);
    return jsonResponse({ settings: { volume: 0.9 } });
  }, async () => {
    const res = await saveConfirmedConfig({ volume: 0.9 });
    assert.equal(res.confirmed_after_disconnect, false);
  });
});

test('saveConfirmedConfig rethrows when GET verification mismatches, fails, or error is 4xx/AbortError', async () => {
  // Mismatched settings on GET
  await withMockFetch(async (_url, init) => {
    if (init.method === 'POST') return jsonResponse({ detail: 'err' }, 500);
    return jsonResponse({ settings: { volume: 0.2 } });
  }, async () => {
    await assert.rejects(saveConfirmedConfig({ volume: 0.9 }), (err) => err.status === 500);
  });

  // 400 Bad Request does not trigger GET
  let getCalled = false;
  await withMockFetch(async (_url, init) => {
    if (init.method === 'POST') return jsonResponse({ detail: 'invalid' }, 400);
    getCalled = true;
    return jsonResponse({ settings: { volume: 0.9 } });
  }, async () => {
    await assert.rejects(saveConfirmedConfig({ volume: 0.9 }), (err) => err.status === 400);
    assert.equal(getCalled, false);
  });

  // AbortError does not trigger GET
  await withMockFetch(async (_url, init) => {
    if (init.method === 'POST') {
      const err = new Error('aborted');
      err.name = 'AbortError';
      throw err;
    }
    getCalled = true;
    return jsonResponse({ settings: {} });
  }, async () => {
    await assert.rejects(saveConfirmedConfig({ volume: 0.9 }), (err) => err.name === 'AbortError');
    assert.equal(getCalled, false);
  });
});

// --- engine_recovery.js ---

test('waitForEngine rejects immediately if signal is already aborted', async () => {
  const controller = new AbortController();
  controller.abort();
  let fetched = false;
  await withMockFetch(async () => {
    fetched = true;
    return jsonResponse({ ready: true, state: 'ready' });
  }, async () => {
    await assert.rejects(
      waitForEngine({ signal: controller.signal }),
      (err) => err.name === 'AbortError',
    );
    assert.equal(fetched, false);
  });
});

test('waitForEngine polls through starting, invalid shapes, and 5xx/429 until ready', async () => {
  const responses = [
    () => jsonResponse({ ready: false, state: 'starting', message: 'booting' }),
    () => jsonResponse({ ready: true, state: 'starting' }), // invalid: ready !== (state === 'ready') -> checking
    () => jsonResponse({ detail: 'busy' }, 429), // 429 -> checking
    () => jsonResponse({ detail: 'down' }, 503), // 5xx -> checking
    () => jsonResponse({ ready: true, state: 'ready', message: 'ok' }),
  ];
  let idx = 0;
  const progress = [];

  await withMockFetch(async () => responses[idx++](), async () => {
    const result = await waitForEngine({
      timeoutMs: 2000,
      intervalMs: 1,
      onProgress: (s) => progress.push(s.state),
    });
    assert.equal(result.ready, true);
    assert.equal(result.state, 'ready');
    assert.deepEqual(progress, ['starting', 'checking', 'checking', 'checking', 'ready']);
  });
});

test('waitForEngine throws ENGINE_NOT_READY on failed/unavailable and rethrows 4xx', async () => {
  await withMockFetch(
    async () => jsonResponse({ ready: false, state: 'failed', message: 'crash' }),
    async () => {
      await assert.rejects(
        waitForEngine({ timeoutMs: 500, intervalMs: 1 }),
        (err) => err.code === 'ENGINE_NOT_READY' && err.engineState === 'failed' && err.message === 'crash',
      );
    },
  );

  await withMockFetch(
    async () => jsonResponse({ detail: 'unauthorized' }, 401),
    async () => {
      await assert.rejects(
        waitForEngine({ timeoutMs: 500, intervalMs: 1 }),
        (err) => err.status === 401,
      );
    },
  );
});

test('waitForEngine returns checking or loading_slow on timeout depending on lastState', async () => {
  await withMockFetch(async () => { throw new TypeError('offline'); }, async () => {
    const res = await waitForEngine({ timeoutMs: 15, intervalMs: 5 });
    assert.equal(res.ready, false);
    assert.equal(res.state, 'checking');
  });

  await withMockFetch(
    async () => jsonResponse({ ready: false, state: 'starting', message: 'still starting' }),
    async () => {
      const res = await waitForEngine({ timeoutMs: 15, intervalMs: 5 });
      assert.equal(res.ready, false);
      assert.equal(res.state, 'loading_slow');
    },
  );
});

test('waitForEngine aborts cleanly while sleeping between polls', async () => {
  const controller = new AbortController();
  await withMockFetch(
    async () => jsonResponse({ ready: false, state: 'starting', message: 'booting' }),
    async () => {
      setTimeout(() => controller.abort(), 10);
      await assert.rejects(
        waitForEngine({ timeoutMs: 5000, intervalMs: 2000, signal: controller.signal }),
        (err) => err.name === 'AbortError',
      );
    },
  );
});

// --- provider_recovery.js ---

test('saveConfirmedProvider returns response on success and rethrows 4xx errors', async () => {
  await withMockFetch(async () => jsonResponse({ provider: { id: 'p1', name: 'OpenAI' } }), async () => {
    const res = await saveConfirmedProvider({ id: 'p1', name: 'OpenAI' });
    assert.equal(res.provider.id, 'p1');
  });

  await withMockFetch(async () => jsonResponse({ detail: 'bad' }, 400), async () => {
    await assert.rejects(
      saveConfirmedProvider({ id: 'p1', name: 'OpenAI' }),
      (err) => err.status === 400,
    );
  });
});

test('saveConfirmedProvider verifies non-secret edits on disconnect, but never confirms when api_key is present', async () => {
  // Non-secret edit confirmed via GET
  await withMockFetch(async (url, init) => {
    if (init?.method === 'POST') throw new TypeError('network lost');
    assert.equal(url, '/api/providers/p1');
    return jsonResponse({ provider: { id: 'p1', name: 'OpenAI', base_url: 'https://api.example.com' } });
  }, async () => {
    const res = await saveConfirmedProvider({ id: 'p1', name: 'OpenAI' });
    assert.equal(res.confirmed_after_disconnect, true);
    assert.equal(res.provider.id, 'p1');
  });

  // With api_key: must not call GET and must throw PROVIDER_UNCONFIRMED
  let getCalled = false;
  await withMockFetch(async (_url, init) => {
    if (init?.method === 'POST') throw new TypeError('network lost');
    getCalled = true;
    return jsonResponse({ provider: { id: 'p1', name: 'OpenAI' } });
  }, async () => {
    await assert.rejects(
      saveConfirmedProvider({ id: 'p1', name: 'OpenAI', api_key: 'sk-secret' }),
      (err) => err.code === 'PROVIDER_UNCONFIRMED',
    );
    assert.equal(getCalled, false);
  });
});

test('activateConfirmedProvider checks active_provider match and falls back to GET on disconnect', async () => {
  // Mismatched active_provider -> PROVIDER_UNCONFIRMED
  await withMockFetch(
    async () => jsonResponse({ active_provider: { id: 'p1', is_active: false } }),
    async () => {
      await assert.rejects(
        activateConfirmedProvider({ id: 'p1', name: 'OpenAI' }),
        (err) => err.code === 'PROVIDER_UNCONFIRMED',
      );
    },
  );

  // Disconnect on POST -> GET confirms is_active: true
  await withMockFetch(async (_url, init) => {
    if (init?.method === 'POST') throw new TypeError('network lost');
    return jsonResponse({ provider: { id: 'p1', name: 'OpenAI', is_active: true } });
  }, async () => {
    const res = await activateConfirmedProvider({ id: 'p1', name: 'OpenAI' });
    assert.equal(res.confirmed_after_disconnect, true);
    assert.equal(res.active_provider.is_active, true);
  });
});
