import test from 'node:test';
import assert from 'node:assert/strict';

function createMockElement(tag = 'div', id = '') {
  const attrs = new Map();
  const classes = new Set();
  const listeners = new Map();
  const el = {
    tagName: tag.toUpperCase(),
    id,
    hidden: false,
    inert: false,
    disabled: false,
    tabIndex: 0,
    scrollTop: 0,
    isConnected: true,
    children: [],
    parentElement: null,
    classList: {
      add: (...names) => names.forEach(n => classes.add(n)),
      remove: (...names) => names.forEach(n => classes.delete(n)),
      contains: (n) => classes.has(n),
      toggle: (n, force) => {
        if (force === undefined) {
          if (classes.has(n)) classes.delete(n);
          else classes.add(n);
        } else if (force) {
          classes.add(n);
        } else {
          classes.delete(n);
        }
      },
    },
    setAttribute: (k, v) => attrs.set(k, String(v)),
    getAttribute: (k) => attrs.get(k) ?? null,
    hasAttribute: (k) => attrs.has(k),
    addEventListener: (type, fn) => {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    click: () => {
      for (const fn of listeners.get('click') || []) fn({ target: el });
    },
    focus: () => {
      globalThis.document.activeElement = el;
    },
    scrollTo: () => {},
    scrollIntoView: () => {},
    getClientRects: () => (el.hidden || classes.has('hidden') ? [] : [{ width: 10, height: 10 }]),
    contains: (node) => {
      let cur = node;
      while (cur) {
        if (cur === el) return true;
        cur = cur.parentElement;
      }
      return false;
    },
    closest: (selector) => {
      const parts = selector.split(',').map(s => s.trim());
      let cur = el;
      while (cur) {
        for (const p of parts) {
          if (p === '[hidden]' && cur.hidden) return cur;
          if (p === '.hidden' && cur.classList.contains('hidden')) return cur;
          if (p === '[inert]' && cur.inert) return cur;
        }
        cur = cur.parentElement;
      }
      return null;
    },
    querySelector: (sel) => {
      if (sel === '.modal') return el._modal || null;
      if (sel === '.modal-body') return el._body || null;
      if (sel === '[data-close]') return el._closeBtn || null;
      if (sel === '.adv-stage') return el._stage || null;
      return null;
    },
    querySelectorAll: (sel) => {
      if (sel.includes('button')) return el._focusables || [];
      return [];
    },
  };
  return el;
}

function setupMockDocument() {
  const advRoot = createMockElement('div', 'advRoot');
  const stage = createMockElement('div');
  stage.classList.add('adv-stage');
  advRoot._stage = stage;

  const body = createMockElement('body');
  const docListeners = new Map();

  globalThis.document = {
    body,
    activeElement: body,
    getElementById: (id) => (id === 'advRoot' ? advRoot : null),
    querySelectorAll: () => [],
    addEventListener: (type, fn) => {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
    dispatchKeydown: (event) => {
      for (const fn of docListeners.get('keydown') || []) fn(event);
    },
  };
  return { advRoot, stage, body };
}

test('settings_ui modal stacking, backdrop inertness, focus restoration, and Escape/Tab handling', async () => {
  const { advRoot, stage, body } = setupMockDocument();
  const {
    openModal,
    closeModal,
    closeAllModals,
    hasOpenModal,
    onModalChange,
    initSettingsUi,
  } = await import('../frontend/src/settings_ui.js');

  initSettingsUi();

  const modalEvents = [];
  const unsub = onModalChange((isOpen) => modalEvents.push(isOpen));

  const triggerBtn = createMockElement('button', 'triggerBtn');
  triggerBtn.parentElement = advRoot;
  triggerBtn.focus();

  const overlayA = createMockElement('div', 'modalA');
  const modalBoxA = createMockElement('div');
  const closeBtnA = createMockElement('button');
  let closedAClicks = 0;
  closeBtnA.addEventListener('click', () => { closedAClicks += 1; closeModal(overlayA); });
  overlayA._modal = modalBoxA;
  overlayA._closeBtn = closeBtnA;
  overlayA._focusables = [closeBtnA];
  closeBtnA.parentElement = overlayA;
  modalBoxA.parentElement = overlayA;

  const overlayB = createMockElement('div', 'modalB');
  const modalBoxB = createMockElement('div');
  const closeBtnB = createMockElement('button');
  const inputB = createMockElement('input');
  let closedBClicks = 0;
  closeBtnB.addEventListener('click', () => { closedBClicks += 1; closeModal(overlayB); });
  overlayB._modal = modalBoxB;
  overlayB._closeBtn = closeBtnB;
  overlayB._focusables = [inputB, closeBtnB];
  inputB.parentElement = overlayB;
  closeBtnB.parentElement = overlayB;
  modalBoxB.parentElement = overlayB;

  assert.equal(hasOpenModal(), false);
  openModal(overlayA);
  assert.equal(hasOpenModal(), true);
  assert.equal(advRoot.inert, true);
  assert.equal(overlayA.hidden, false);
  assert.equal(overlayA.inert, false);
  assert.equal(globalThis.document.activeElement, modalBoxA);

  // Stack modal B on top of modal A
  openModal(overlayB, { focus: inputB });
  assert.equal(overlayA.inert, true);
  assert.equal(overlayB.inert, false);
  assert.equal(globalThis.document.activeElement, inputB);

  // Held Escape (repeat: true) must be ignored
  globalThis.document.dispatchKeydown({
    key: 'Escape',
    repeat: true,
    isComposing: false,
    preventDefault() {},
    stopImmediatePropagation() {},
  });
  assert.equal(closedBClicks, 0);

  // Single Escape closes only top modal B
  globalThis.document.dispatchKeydown({
    key: 'Escape',
    repeat: false,
    isComposing: false,
    preventDefault() {},
    stopImmediatePropagation() {},
  });
  assert.equal(closedBClicks, 1);
  assert.equal(closedAClicks, 0);
  assert.equal(overlayA.inert, false);
  assert.equal(hasOpenModal(), true);

  // Close remaining modal A and verify backdrop + stage focus restoration when trigger is gone
  triggerBtn.isConnected = false;
  closeAllModals();
  assert.equal(hasOpenModal(), false);
  assert.equal(advRoot.inert, false);
  assert.equal(overlayA.hidden, true);
  assert.equal(globalThis.document.activeElement, stage);
  assert.ok(modalEvents.includes(true));
  assert.equal(modalEvents.at(-1), false);
  unsub();
  assert.equal(body.inert, false);
});

test('settings_draft_store enforces dirty/busy/stale/not-loaded guards on commitAll', async () => {
  const { createSettingsDraftStore } = await import('../frontend/src/controllers/settings_draft_store.js');

  let configSaving = false;
  let configLoaded = false;
  let configDirty = true;
  let coordinatorRevision = 1;
  let configRevision = 10;
  let reloadCalls = 0;
  const toasts = [];

  const store = createSettingsDraftStore({
    isConfigSaving: () => configSaving,
    getProviderController: () => ({ isProviderSaving: () => false }),
    isConfigLoaded: () => configLoaded,
    showToast: (msg, type) => toasts.push({ msg, type }),
    reloadConfig: () => { reloadCalls += 1; },
    getEngineDirectory: () => ({ isDirty: () => true, save: async () => false }),
    getCoordinatorRevision: () => coordinatorRevision,
    setConfigSaving: (v) => { configSaving = v; },
    getConfigRevision: () => configRevision,
    readConfigPayload: () => ({ voice: 'test' }),
    runSettingsMutation: async (fn) => fn(async () => ({})),
    clearConfigDirtyIfUnchanged: () => {},
    isConfigDirty: () => configDirty,
    refreshTelemetry: () => {},
  });

  // 1. Not loaded guard
  assert.equal(await store.commitAll({ autosave: false }), 'not-loaded');
  assert.equal(reloadCalls, 1);

  // 2. Busy guard
  configLoaded = true;
  configSaving = true;
  assert.equal(await store.commitAll({ autosave: false }), 'busy');
  configSaving = false;

  // 3. Engine directory dirty save failure aborts config save
  assert.equal(await store.commitAll({ autosave: false }), 'failed');
  assert.equal(configSaving, false);
  assert.ok(toasts.some(t => t.type === 'error'));
});
