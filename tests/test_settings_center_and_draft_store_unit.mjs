import assert from 'node:assert/strict';
import test from 'node:test';

import { createSettingsDraftStore, sovitsUrlOverrideNotice } from '../frontend/src/controllers/settings_draft_store.js';

// --- settings_draft_store.js ---

test('sovitsUrlOverrideNotice normalizes default ports/slashes and formats env/dotenv notices', () => {
  assert.equal(sovitsUrlOverrideNotice({}, { effective_sovits_url: 'http://127.0.0.1:9880' }), '');
  assert.equal(
    sovitsUrlOverrideNotice(
      { gpt_sovits_url: 'http://127.0.0.1/' },
      { effective_sovits_url: 'http://127.0.0.1:9880', effective_sovits_source: 'env' },
    ),
    '',
  );
  assert.equal(
    sovitsUrlOverrideNotice(
      { gpt_sovits_url: 'https://voice.example.com' },
      { effective_sovits_url: 'https://voice.example.com:443/', effective_sovits_source: 'dotenv' },
    ),
    '',
  );

  const envMsg = sovitsUrlOverrideNotice(
    { gpt_sovits_url: 'http://127.0.0.1:9881' },
    { effective_sovits_url: 'http://127.0.0.1:9880', effective_sovits_source: 'env' },
  );
  assert.match(envMsg, /系统环境变量/);
  assert.match(envMsg, /9880/);
  assert.match(envMsg, /9881/);

  const dotenvMsg = sovitsUrlOverrideNotice(
    { gpt_sovits_url: 'http://127.0.0.1:9881' },
    { effective_sovits_url: 'http://127.0.0.1:9880', effective_sovits_source: 'dotenv' },
  );
  assert.match(dotenvMsg, /\.env 文件/);
  assert.equal(
    sovitsUrlOverrideNotice(
      { gpt_sovits_url: 'http://127.0.0.1:9881' },
      { effective_sovits_url: 'http://127.0.0.1:9880', effective_sovits_source: 'other' },
    ),
    '',
  );
});

function makeDraftStoreHarness(overrides = {}) {
  const toasts = [];
  const calls = [];
  let configSaving = false;
  let coordinatorRevision = 1;
  let configRevision = 10;
  let configDirty = false;

  const deps = {
    isConfigSaving: () => configSaving,
    getProviderController: () => ({ isProviderSaving: () => false }),
    isConfigLoaded: () => true,
    showToast: (msg, type) => toasts.push({ msg, type }),
    reloadConfig: () => calls.push('reloadConfig'),
    getEngineDirectory: () => ({ isDirty: () => false, save: async () => true }),
    getCoordinatorRevision: () => coordinatorRevision,
    setConfigSaving: (val) => {
      configSaving = val;
      calls.push(['setConfigSaving', val]);
    },
    getConfigRevision: () => configRevision,
    readConfigPayload: () => ({ gpt_sovits_url: 'http://127.0.0.1:9880' }),
    runSettingsMutation: async (fn) => fn(async (payload) => ({ ok: true, payload })),
    clearConfigDirtyIfUnchanged: (rev) => calls.push(['clearDirty', rev]),
    isConfigDirty: () => configDirty,
    refreshTelemetry: () => calls.push('refreshTelemetry'),
    ...overrides,
  };

  return {
    store: createSettingsDraftStore(deps),
    toasts,
    calls,
    setCoordinatorRevision: (r) => { coordinatorRevision = r; },
    setConfigDirty: (d) => { configDirty = d; },
    getConfigSaving: () => configSaving,
  };
}

test('createSettingsDraftStore returns busy, not-loaded, and failed states on pre-flight guards', async () => {
  const busy1 = makeDraftStoreHarness({ isConfigSaving: () => true });
  assert.equal(await busy1.store.commitAll(), 'busy');

  const busy2 = makeDraftStoreHarness({
    getProviderController: () => ({ isProviderSaving: () => true }),
  });
  assert.equal(await busy2.store.commitAll(), 'busy');

  const notLoaded = makeDraftStoreHarness({ isConfigLoaded: () => false });
  assert.equal(await notLoaded.store.commitAll({ autosave: false }), 'not-loaded');
  assert.equal(notLoaded.toasts.length, 1);
  assert.equal(notLoaded.calls.includes('reloadConfig'), true);

  const notLoadedAuto = makeDraftStoreHarness({ isConfigLoaded: () => false });
  assert.equal(await notLoadedAuto.store.commitAll({ autosave: true }), 'not-loaded');
  assert.equal(notLoadedAuto.toasts.length, 0);

  const badPayload = makeDraftStoreHarness({
    readConfigPayload: () => { throw new Error('invalid port'); },
  });
  assert.equal(await badPayload.store.commitAll(), 'failed');
  assert.match(badPayload.toasts[0].msg, /invalid port/);
});

test('createSettingsDraftStore handles engineDirectory failure, stale coordinator revision, and autosave quiet mode', async () => {
  let mutationCalled = false;
  const dirFail = makeDraftStoreHarness({
    getEngineDirectory: () => ({ isDirty: () => true, save: async () => false }),
    runSettingsMutation: async () => { mutationCalled = true; },
  });
  assert.equal(await dirFail.store.commitAll({ autosave: false }), 'failed');
  assert.equal(mutationCalled, false);
  assert.equal(dirFail.getConfigSaving(), false);

  const stale = makeDraftStoreHarness({
    runSettingsMutation: async (fn) => {
      stale.setCoordinatorRevision(2);
      return fn(async () => ({ ok: true }));
    },
  });
  assert.equal(await stale.store.commitAll(), 'stale');
  // Since coordinatorRevision changed, finally must not clear configSaving for the new coordinator
  assert.equal(stale.getConfigSaving(), true);

  const autosaveDirty = makeDraftStoreHarness();
  autosaveDirty.setConfigDirty(true);
  assert.equal(await autosaveDirty.store.commitAll({ autosave: true }), 'saved');
  assert.equal(autosaveDirty.toasts.length, 0);
});

// --- settings_center.js ---

function createFakeElement(tag = 'div', id = '') {
  const classes = new Set();
  const attrs = new Map();
  const listeners = new Map();
  const children = [];
  const el = {
    tagName: tag.toUpperCase(),
    id,
    hidden: false,
    disabled: false,
    textContent: '',
    children,
    classList: {
      add: (...names) => names.forEach((n) => classes.add(n)),
      remove: (...names) => names.forEach((n) => classes.delete(n)),
      toggle: (name, force) => {
        if (force === undefined) {
          if (classes.has(name)) classes.delete(name);
          else classes.add(name);
        } else if (force) classes.add(name);
        else classes.delete(name);
      },
      contains: (name) => classes.has(name),
    },
    setAttribute: (k, v) => attrs.set(k, String(v)),
    removeAttribute: (k) => attrs.delete(k),
    getAttribute: (k) => attrs.get(k) ?? null,
    appendChild: (child) => { children.push(child); return child; },
    append: (...nodes) => children.push(...nodes),
    prepend: (...nodes) => children.unshift(...nodes),
    addEventListener: (type, fn) => {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    click: () => {
      for (const fn of listeners.get('click') || []) fn();
    },
    querySelector: (selector) => el._selectors?.[selector] ?? null,
    _selectors: {},
  };
  return el;
}

test('createSettingsCenter returns null when required DOM elements are missing', async () => {
  const origDoc = globalThis.document;
  globalThis.document = {
    getElementById: () => null,
    createElement: (tag) => createFakeElement(tag),
  };
  try {
    const { createSettingsCenter } = await import('../frontend/src/controllers/settings_center.js');
    assert.equal(createSettingsCenter({ dom: {} }), null);
  } finally {
    globalThis.document = origDoc;
  }
});

test('createSettingsCenter wires pages, session loading, and experienceSave button state', async () => {
  const origDoc = globalThis.document;
  const sessionHost = createFakeElement('div', 'gp-session');
  const footer = createFakeElement('div');
  const globalModal = createFakeElement('div', 'globalModal');
  globalModal._selectors[':scope > .modal > .modal-foot'] = footer;

  const sessionModal = createFakeElement('div', 'sessionModal');
  sessionModal.classList.add('overlay');
  const oldDialog = createFakeElement('div');
  oldDialog.setAttribute('role', 'dialog');
  oldDialog.setAttribute('aria-modal', 'true');
  oldDialog.setAttribute('aria-label', 'session');
  sessionModal._selectors['.modal'] = oldDialog;
  sessionModal._selectors['.modal-head'] = createFakeElement('div');
  sessionModal._selectors['.modal-foot'] = createFakeElement('div');

  const dom = {
    globalModal,
    sessionModal,
    sReset: createFakeElement('button'),
    sSave: createFakeElement('button'),
    gResetBtn: createFakeElement('button'),
    gTgSave: createFakeElement('button'),
  };

  globalThis.document = {
    getElementById: (id) => (id === 'gp-session' ? sessionHost : null),
    createElement: (tag) => createFakeElement(tag),
  };

  try {
    const { createSettingsCenter } = await import('../frontend/src/controllers/settings_center.js');
    const events = [];
    let resolveSave;
    const experience = {
      open: () => events.push('exp:open'),
      close: (opts) => events.push(['exp:close', opts]),
      save: () => new Promise((r) => { resolveSave = r; }),
    };

    const center = createSettingsCenter({
      dom,
      openCenter: (page) => events.push(['openCenter', page]),
      getExperience: () => experience,
      getSession: () => ({ id: 's1' }),
      loadSession: () => events.push('loadSession'),
      cancelSession: () => events.push('cancelSession'),
      ensureSessionVoiceSelect: () => events.push('ensureVoice'),
    });

    assert.ok(center);
    assert.equal(sessionModal.classList.contains('overlay'), false);
    assert.equal(sessionModal.classList.contains('settings-session-editor'), true);
    assert.equal(oldDialog.getAttribute('role'), null);

    center.select('inference');
    assert.equal(dom.gResetBtn.hidden, false);
    assert.equal(dom.gTgSave.hidden, false);

    center.select('experience');
    assert.equal(events.includes('exp:open'), true);

    const expSaveBtn = footer.children.find((c) => c.id === 'gExperienceSave');
    expSaveBtn.click();
    assert.equal(expSaveBtn.disabled, true);
    assert.equal(expSaveBtn.textContent, '正在保存…');
    resolveSave();
    await Promise.resolve();
    assert.equal(expSaveBtn.disabled, false);
    assert.equal(expSaveBtn.textContent, '保存聊天体验');

    center.select('session');
    assert.equal(events.includes('loadSession'), true);

    // Direct open on session when already on session and visible is a no-op
    globalModal.hidden = false;
    center.open(sessionModal);
    assert.equal(events.some((e) => Array.isArray(e) && e[0] === 'openCenter'), false);
  } finally {
    globalThis.document = origDoc;
  }
});
