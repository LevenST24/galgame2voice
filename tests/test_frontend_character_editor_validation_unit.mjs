import assert from 'node:assert/strict';
import test from 'node:test';

import {
  createSettingsDraftStore,
  sovitsUrlOverrideNotice,
} from '../frontend/src/controllers/settings_draft_store.js';

function makeStoreHarness(overrides = {}) {
  const toasts = [];
  const calls = [];
  let configSaving = false;
  let configLoaded = true;
  let configDirty = true;
  let configRevision = 1;
  let coordinatorRevision = 1;
  let dirDirty = false;
  let dirSaveResult = true;

  const store = createSettingsDraftStore({
    isConfigSaving: () => configSaving,
    getProviderController: () => overrides.providerController ?? { isProviderSaving: () => false },
    isConfigLoaded: () => configLoaded,
    showToast: (msg, level) => toasts.push({ msg, level }),
    reloadConfig: () => calls.push('reloadConfig'),
    getEngineDirectory: () => ({
      isDirty: () => dirDirty,
      async save() {
        calls.push('directory.save');
        if (dirSaveResult) dirDirty = false;
        return dirSaveResult;
      },
    }),
    getCoordinatorRevision: () => coordinatorRevision,
    setConfigSaving: (val) => {
      configSaving = val;
      calls.push(`setConfigSaving:${val}`);
    },
    getConfigRevision: () => configRevision,
    readConfigPayload: ({ autosave }) => {
      calls.push(`readConfigPayload:${autosave}`);
      if (overrides.readError) throw overrides.readError;
      return overrides.payload ?? { gpt_sovits_url: 'http://127.0.0.1:9880' };
    },
    runSettingsMutation: async (fn) => {
      calls.push('runSettingsMutation');
      if (overrides.mutationError) throw overrides.mutationError;
      return fn(async (payload) => {
        calls.push(`save:${JSON.stringify(payload)}`);
        return overrides.savedResponse ?? { effective_sovits_url: 'http://127.0.0.1:9880' };
      });
    },
    clearConfigDirtyIfUnchanged: (rev) => {
      calls.push(`clearConfigDirtyIfUnchanged:${rev}`);
      if (rev === configRevision) configDirty = false;
    },
    isConfigDirty: () => configDirty,
    refreshTelemetry: () => calls.push('refreshTelemetry'),
  });

  return {
    store,
    toasts,
    calls,
    state: {
      get configSaving() { return configSaving; },
      set configSaving(v) { configSaving = v; },
      get configLoaded() { return configLoaded; },
      set configLoaded(v) { configLoaded = v; },
      get configDirty() { return configDirty; },
      set configDirty(v) { configDirty = v; },
      get configRevision() { return configRevision; },
      set configRevision(v) { configRevision = v; },
      get coordinatorRevision() { return coordinatorRevision; },
      set coordinatorRevision(v) { coordinatorRevision = v; },
      get dirDirty() { return dirDirty; },
      set dirDirty(v) { dirDirty = v; },
      get dirSaveResult() { return dirSaveResult; },
      set dirSaveResult(v) { dirSaveResult = v; },
    },
  };
}

test('commitAll aborts before saving when readConfigPayload validation throws', async () => {
  const { store, toasts, calls, state } = makeStoreHarness({
    readError: new Error('invalid port'),
  });
  state.dirDirty = true;

  const result = await store.commitAll();
  assert.equal(result, 'failed');
  assert.equal(state.configSaving, false);
  assert.equal(state.configDirty, true);
  assert.deepEqual(calls, ['readConfigPayload:false']);
  assert.equal(toasts.length, 1);
  assert.equal(toasts[0].level, 'error');
  assert.match(toasts[0].msg, /invalid port/);
});

test('commitAll returns busy when config or provider save is already in progress', async () => {
  const h1 = makeStoreHarness();
  h1.state.configSaving = true;
  assert.equal(await h1.store.commitAll(), 'busy');
  assert.deepEqual(h1.calls, []);

  const h2 = makeStoreHarness({
    providerController: { isProviderSaving: () => true },
  });
  assert.equal(await h2.store.commitAll(), 'busy');
  assert.deepEqual(h2.calls, []);
});

test('commitAll returns not-loaded and reloads config, suppressing toast on autosave', async () => {
  const h1 = makeStoreHarness();
  h1.state.configLoaded = false;
  assert.equal(await h1.store.commitAll({ autosave: false }), 'not-loaded');
  assert.deepEqual(h1.calls, ['reloadConfig']);
  assert.equal(h1.toasts.length, 1);
  assert.equal(h1.toasts[0].level, 'error');

  const h2 = makeStoreHarness();
  h2.state.configLoaded = false;
  assert.equal(await h2.store.commitAll({ autosave: true }), 'not-loaded');
  assert.deepEqual(h2.calls, ['reloadConfig']);
  assert.equal(h2.toasts.length, 0);
});

test('commitAll preserves dirty state and resets saving flag when mutation fails', async () => {
  const { store, toasts, calls, state } = makeStoreHarness({
    mutationError: new Error('network timeout'),
  });

  const result = await store.commitAll({ autosave: false });
  assert.equal(result, 'failed');
  assert.equal(state.configDirty, true);
  assert.equal(state.configSaving, false);
  assert.ok(!calls.some((c) => c.startsWith('clearConfigDirtyIfUnchanged')));
  assert.equal(calls.at(-1), 'setConfigSaving:false');
  assert.equal(toasts.length, 1);
  assert.equal(toasts[0].level, 'error');
  assert.match(toasts[0].msg, /network timeout/);
});

test('commitAll returns stale without clearing dirty state if coordinator revision changes mid-save', async () => {
  const h = makeStoreHarness();
  const origStore = createSettingsDraftStore({
    isConfigSaving: () => h.state.configSaving,
    getProviderController: () => ({ isProviderSaving: () => false }),
    isConfigLoaded: () => true,
    showToast: (msg, level) => h.toasts.push({ msg, level }),
    reloadConfig: () => h.calls.push('reloadConfig'),
    getEngineDirectory: () => ({ isDirty: () => false, async save() { return true; } }),
    getCoordinatorRevision: () => h.state.coordinatorRevision,
    setConfigSaving: (v) => { h.state.configSaving = v; },
    getConfigRevision: () => h.state.configRevision,
    readConfigPayload: () => ({ gpt_sovits_url: 'http://127.0.0.1:9880' }),
    runSettingsMutation: async (fn) => {
      h.state.coordinatorRevision += 1;
      return fn(async () => ({}));
    },
    clearConfigDirtyIfUnchanged: () => h.calls.push('cleared'),
    isConfigDirty: () => h.state.configDirty,
    refreshTelemetry: () => h.calls.push('refreshTelemetry'),
  });

  const result = await origStore.commitAll();
  assert.equal(result, 'stale');
  assert.equal(h.state.configDirty, true);
  assert.ok(!h.calls.includes('cleared'));
});

test('sovitsUrlOverrideNotice detects env/dotenv overrides and ignores equivalent ports', () => {
  assert.equal(
    sovitsUrlOverrideNotice(
      { gpt_sovits_url: 'http://127.0.0.1/' },
      { effective_sovits_url: 'http://127.0.0.1:9880', effective_sovits_source: 'env' },
    ),
    '',
  );

  const envNotice = sovitsUrlOverrideNotice(
    { gpt_sovits_url: 'http://127.0.0.1:9880' },
    { effective_sovits_url: 'http://127.0.0.1:9999', effective_sovits_source: 'env' },
  );
  assert.match(envNotice, /系统环境变量/);

  const dotenvNotice = sovitsUrlOverrideNotice(
    { gpt_sovits_url: 'http://127.0.0.1:9880' },
    { effective_sovits_url: 'http://127.0.0.1:9999', effective_sovits_source: 'dotenv' },
  );
  assert.match(dotenvNotice, /\.env/);
});
