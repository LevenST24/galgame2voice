import assert from 'node:assert/strict';
import test from 'node:test';

import { initEngineDirectory } from '../frontend/src/controllers/engine_directory.js';
import {
  createEngineSettingsController,
  UNCONFIRMED_RESTART_MESSAGE,
} from '../frontend/src/controllers/engine_settings.js';

function makeElement(initial = {}) {
  const listeners = new Map();
  return {
    value: '',
    textContent: '',
    innerHTML: '',
    disabled: false,
    focused: false,
    ...initial,
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    dispatch(type, event = {}) {
      for (const fn of [...(listeners.get(type) || [])]) {
        fn(event);
      }
    },
    focus() {
      this.focused = true;
    },
    listenerCount(type) {
      return listeners.get(type)?.size || 0;
    },
  };
}

function makeJsonResponse(body, { ok = true, status = 200 } = {}) {
  return {
    ok,
    status,
    headers: { get: () => 'application/json' },
    async json() {
      return body;
    },
    async text() {
      return JSON.stringify(body);
    },
  };
}

function withMockedGlobals(stubs, fn) {
  const originals = new Map();
  for (const [key, val] of Object.entries(stubs)) {
    originals.set(key, key in globalThis ? globalThis[key] : undefined);
    globalThis[key] = val;
  }
  return Promise.resolve()
    .then(fn)
    .finally(() => {
      for (const [key, orig] of originals.entries()) {
        if (orig === undefined) delete globalThis[key];
        else globalThis[key] = orig;
      }
    });
}

// ============================================================================
// engine_directory.js tests
// ============================================================================

test('initEngineDirectory: load populates input/status, ignores stale load, preserves edits', async () => {
  const input = makeElement();
  const status = makeElement();
  const notifications = [];
  let resolveFirst;
  let callCount = 0;

  await withMockedGlobals(
    {
      fetch: async () => {
        callCount += 1;
        if (callCount === 1) {
          return new Promise((resolve) => {
            resolveFirst = () => resolve(makeJsonResponse({ directory: 'C:\\old', message: 'old' }));
          });
        }
        return makeJsonResponse({ directory: 'C:\\new', message: 'ready' });
      },
    },
    async () => {
      const dir = initEngineDirectory(
        { gSovitsDirectory: input, gSovitsDirectoryStatus: status },
        (msg, type) => notifications.push({ msg, type }),
      );

      const p1 = dir.load();
      const p2 = dir.load();
      await p2;
      assert.equal(input.value, 'C:\\new');
      assert.equal(status.textContent, 'ready');

      resolveFirst();
      await p1;
      // Stale first response must not overwrite newer second response.
      assert.equal(input.value, 'C:\\new');
      assert.equal(status.textContent, 'ready');

      // User edits input: dirty becomes true, reverting to savedDirectory clears dirty.
      input.value = 'C:\\edited';
      input.dispatch('input');
      assert.equal(dir.isDirty(), true);
      assert.match(status.textContent, /自动保存/);

      input.value = ' C:\\new ';
      input.dispatch('input');
      assert.equal(dir.isDirty(), false);
      assert.equal(status.textContent, 'ready');

      dir.dispose();
      assert.equal(input.listenerCount('input'), 0);
      assert.equal(input.listenerCount('change'), 0);
    },
  );
});

test('initEngineDirectory: save validates empty input, deduplicates in-flight, and handles errors', async () => {
  const input = makeElement({ value: '   ' });
  const status = makeElement();
  const btnSave = makeElement();
  const notifications = [];
  let putCalls = 0;
  let resolvePut;

  await withMockedGlobals(
    {
      fetch: async (_url, opts = {}) => {
        if (opts.method === 'PUT') {
          putCalls += 1;
          return new Promise((resolve) => {
            resolvePut = () => resolve(makeJsonResponse({ directory: 'D:\\Sovits', message: '已保存' }));
          });
        }
        return makeJsonResponse({});
      },
    },
    async () => {
      let savedCount = 0;
      const dir = initEngineDirectory(
        { gSovitsDirectory: input, gSovitsDirectoryStatus: status, gSaveSovitsDirectory: btnSave },
        (msg, type, opts) => notifications.push({ msg, type, opts }),
        () => { savedCount += 1; },
        () => {},
      );

      // Empty directory is rejected.
      assert.equal(await dir.save(), false);
      assert.equal(notifications.at(-1)?.type, 'error');

      // Concurrent saves for same directory share one PUT request.
      input.value = 'D:\\Sovits';
      const s1 = dir.save();
      const s2 = dir.save();
      assert.equal(btnSave.disabled, true);
      resolvePut();
      const [r1, r2] = await Promise.all([s1, s2]);
      assert.equal(r1, true);
      assert.equal(r2, true);
      assert.equal(putCalls, 1);
      assert.equal(savedCount, 1);
      assert.equal(btnSave.disabled, false);
      assert.equal(notifications.at(-1)?.type, 'success');
      assert.equal(notifications.at(-1)?.opts?.actionLabel, '前往运行状态');

      dir.dispose();
    },
  );
});

test('initEngineDirectory: browse handles picker_unavailable and selected_path', async () => {
  const input = makeElement({ value: 'D:\\Sovits' });
  const status = makeElement();
  const btnBrowse = makeElement();
  const notifications = [];
  let mode = 'unavailable';

  await withMockedGlobals(
    {
      fetch: async (url, opts = {}) => {
        if (url.includes('browse-file')) {
          if (mode === 'unavailable') {
            return makeJsonResponse({ picker_unavailable: true });
          }
          return makeJsonResponse({ selected_path: 'E:\\NewSovits' });
        }
        if (opts.method === 'PUT') {
          return makeJsonResponse({ directory: 'E:\\NewSovits', message: 'OK' });
        }
        return makeJsonResponse({});
      },
    },
    async () => {
      const dir = initEngineDirectory(
        { gSovitsDirectory: input, gSovitsDirectoryStatus: status, gBrowseSovitsDirectory: btnBrowse },
        (msg, type) => notifications.push({ msg, type }),
      );

      await dir.browse();
      assert.equal(btnBrowse.disabled, false);
      assert.equal(notifications.at(-1)?.type, 'error');
      assert.match(notifications.at(-1)?.msg, /文件夹选择窗口/);

      mode = 'picked';
      await dir.browse();
      assert.equal(input.value, 'E:\\NewSovits');
      assert.equal(notifications.at(-1)?.type, 'success');

      dir.dispose();
    },
  );
});

// ============================================================================
// engine_settings.js tests
// ============================================================================

test('EngineSettingsController: onPrecisionChange warns when GPU unavailable for fp16/fp32', async () => {
  const gPrecision = makeElement({ value: 'fp16' });
  const toasts = [];
  const saved = [];
  let telemetryCalls = 0;

  await withMockedGlobals(
    {
      fetch: async (url, opts = {}) => {
        if (url === '/api/config' && opts.method === 'PUT') {
          return makeJsonResponse({ ok: true, settings: { inference_precision: 'fp16' } });
        }
        return makeJsonResponse({ settings: { inference_precision: 'fp16' } });
      },
    },
    async () => {
      const ctrl = createEngineSettingsController(
        { gPrecision },
        {
          isGpuAvailable: () => false,
          onPrecisionSaved: (v) => saved.push(v),
          showToast: (msg, type) => toasts.push({ msg, type }),
          fetchSystemTelemetry: () => { telemetryCalls += 1; },
        },
      );

      await ctrl.onPrecisionChange();
      assert.deepEqual(saved, ['fp16']);
      assert.equal(toasts.at(-1)?.type, 'warning');
      assert.match(toasts.at(-1)?.msg, /NVIDIA/);
      assert.equal(telemetryCalls, 1);

      ctrl.dispose();
    },
  );
});

test('EngineSettingsController: handleRestartSovits handles 409 refused and unconfirmed 5xx recovery', async () => {
  const gBtnRestartSovits = makeElement();
  const gBtnTogglePrecision = makeElement();
  const gPrecision = makeElement({ value: 'fp16' });
  const statuses = [];
  const toasts = [];
  let scenario = '409';

  await withMockedGlobals(
    {
      fetch: async (url, opts = {}) => {
        if (url === '/api/system/restart_sovits' && opts.method === 'POST') {
          if (scenario === '409') {
            return makeJsonResponse({ detail: '已有重启任务在运行' }, { ok: false, status: 409 });
          }
          return makeJsonResponse({ detail: '网关超时' }, { ok: false, status: 504 });
        }
        if (url.includes('status')) {
          return makeJsonResponse({ state: 'ready', ready: true, message: '引擎已就绪' });
        }
        if (url === '/api/config') {
          return makeJsonResponse({ settings: { inference_precision: 'fp16' } });
        }
        return makeJsonResponse({});
      },
    },
    async () => {
      const ctrl = createEngineSettingsController(
        { gBtnRestartSovits, gBtnTogglePrecision, gPrecision },
        {
          isConfigLoaded: () => true,
          renderEngineStatus: (s) => statuses.push(s),
          showToast: (msg, type, opts) => toasts.push({ msg, type, opts }),
        },
      );

      await ctrl.handleRestartSovits('fp16');
      assert.equal(ctrl.isRestarting(), false);
      assert.equal(gBtnRestartSovits.disabled, false);
      assert.equal(statuses.at(-1)?.state, 'checking');
      assert.equal(toasts.at(-1)?.type, 'info');

      scenario = '504';
      await ctrl.handleRestartSovits('fp16');
      assert.equal(ctrl.isEngineRestartUnconfirmed(), true);
      assert.equal(statuses.at(-1)?.ready, true);
      assert.equal(statuses.at(-1)?.message, UNCONFIRMED_RESTART_MESSAGE);

      ctrl.dispose();
    },
  );
});

test('EngineSettingsController: handleTogglePrecision cycles CPU/FP16/FP32 and respects GPU availability', async () => {
  const badge = makeElement({ textContent: 'CPU' });
  const calls = [];
  const ctrl = createEngineSettingsController({ gDashPrecisionBadge: badge }, { isGpuAvailable: () => false });
  ctrl.handleRestartSovits = async (p) => { calls.push(p ?? 'default'); };

  // CPU + no GPU -> no-op
  await ctrl.handleTogglePrecision();
  assert.deepEqual(calls, []);

  // FP16 + no GPU -> cpu
  badge.textContent = 'FP16';
  await ctrl.handleTogglePrecision();
  assert.deepEqual(calls, ['cpu']);

  // Unknown badge -> default restart
  badge.textContent = 'UNKNOWN';
  await ctrl.handleTogglePrecision();
  assert.deepEqual(calls, ['cpu', 'default']);

  ctrl.dispose();
});

test('EngineSettingsController: handleClearCache respects confirm() and clears cache on accept', async () => {
  const gBtnClearCache = makeElement();
  const toasts = [];
  let revoked = 0;
  let confirmResult = false;

  await withMockedGlobals(
    {
      confirm: () => confirmResult,
      fetch: async (url, opts = {}) => {
        if (url === '/api/cache/clear' && opts.method === 'POST') {
          return makeJsonResponse({ deleted_files: 3, freed_mb: 1.5 });
        }
        return makeJsonResponse({});
      },
    },
    async () => {
      const ctrl = createEngineSettingsController(
        { gBtnClearCache },
        {
          revokeAllCachedAudioUrls: () => { revoked += 1; },
          showToast: (msg, type) => toasts.push({ msg, type }),
        },
      );

      await ctrl.handleClearCache();
      assert.equal(revoked, 0);
      assert.equal(toasts.length, 0);

      confirmResult = true;
      await ctrl.handleClearCache();
      assert.equal(revoked, 1);
      assert.equal(toasts.at(-1)?.type, 'success');
      assert.match(toasts.at(-1)?.msg, /3 个文件/);

      ctrl.dispose();
    },
  );
});
