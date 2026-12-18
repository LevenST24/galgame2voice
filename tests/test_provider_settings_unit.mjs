import test from 'node:test';
import assert from 'node:assert/strict';

function createElement(initial = {}) {
  const listeners = new Map();
  return {
    value: '',
    checked: false,
    disabled: false,
    className: '',
    textContent: '',
    innerHTML: '',
    style: {},
    focused: false,
    scrolled: false,
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const list = listeners.get(type);
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx >= 0) list.splice(idx, 1);
    },
    dispatchEvent(evt) {
      for (const fn of listeners.get(evt.type) || []) fn(evt);
    },
    focus() {
      this.focused = true;
    },
    scrollIntoView() {
      this.scrolled = true;
    },
    ...initial,
  };
}

function createProviderDom() {
  return {
    gProvider: createElement({ value: 'openai' }),
    gBaseUrl: createElement({ value: 'https://api.openai.com/v1' }),
    gChatModel: createElement({ value: 'gpt-4o-mini' }),
    gChatModelSelect: createElement({ value: 'gpt-4o-mini' }),
    gApiKey: createElement({ value: 'sk-test-1234' }),
    gReasoningEffort: createElement({ value: '' }),
    gCustomName: createElement({ value: '' }),
    gAllowPrivateEndpoints: createElement({ checked: false }),
    gProviderTest: createElement({ innerHTML: '<span>测试连通性</span>' }),
    gProviderTestResult: createElement(),
    gTestResultTitle: createElement(),
    gTestResultLatency: createElement(),
    gTestResultBody: createElement(),
    gPrivateEndpointsStatus: createElement(),
    gProviderActivate: createElement({ innerHTML: '<span>保存并启用</span>' }),
  };
}

const {
  ProviderSettingsController,
  createProviderSettingsController,
} = await import('../frontend/src/controllers/provider_settings.js');

test('ProviderSettingsController tracks activeCheck, noteActiveProviderReplied, and invalidateActiveProviderTest', () => {
  const dom = createProviderDom();
  let badgeUpdates = 0;
  const ctrl = new ProviderSettingsController(dom, { updateBadge: () => { badgeUpdates += 1; } });

  ctrl.currentActiveProvider = { id: 'openai', api_base_url: 'https://api.openai.com/v1', chat_model: 'gpt-4o-mini' };
  assert.equal(ctrl.getActiveProviderCheck(), null);

  ctrl._setActiveCheck({
    key: 'openai\nhttps://api.openai.com/v1\ngpt-4o-mini',
    state: 'failed',
    revision: 1,
  });
  assert.equal(ctrl.getActiveProviderCheck(), 'failed');

  ctrl.noteActiveProviderReplied();
  assert.equal(ctrl.getActiveProviderCheck(), 'ok');
  assert.equal(badgeUpdates, 2);

  // Key mismatch returns null
  ctrl.currentActiveProvider = { id: 'openai', api_base_url: 'https://api.openai.com/v1', chat_model: 'gpt-4o' };
  assert.equal(ctrl.getActiveProviderCheck(), null);

  // invalidateActiveProviderTest clears checking state and aborts controller
  const ac = new AbortController();
  ctrl.providerTestController = ac;
  ctrl._setActiveCheck({ key: 'k', state: 'checking', revision: 2 });
  ctrl.invalidateActiveProviderTest();
  assert.equal(ac.signal.aborted, true);
  assert.equal(ctrl.providerTestController, null);
  assert.equal(ctrl.activeCheck, null);
});

test('ProviderSettingsController.isProviderTestCurrent detects disposed, revision, visibility, and field drift', () => {
  const dom = createProviderDom();
  let visible = true;
  const ctrl = createProviderSettingsController(dom, { settingsVisible: () => visible });

  const snapshot = {
    rawPid: 'openai',
    baseUrl: 'https://api.openai.com/v1',
    chatModel: 'gpt-4o-mini',
    apiKey: 'sk-test-1234',
    reasoningEffort: '',
  };
  const rev = ctrl.providerTestRevision;
  assert.equal(ctrl.isProviderTestCurrent(rev, snapshot), true);

  // Zero-width characters in pasted baseUrl are stripped before comparison
  dom.gBaseUrl.value = 'https://api.openai.com/v1\u200B';
  assert.equal(ctrl.isProviderTestCurrent(rev, snapshot), true);

  dom.gChatModel.value = 'gpt-4o';
  assert.equal(ctrl.isProviderTestCurrent(rev, snapshot), false);
  dom.gChatModel.value = 'gpt-4o-mini';

  visible = false;
  assert.equal(ctrl.isProviderTestCurrent(rev, snapshot), false);
  visible = true;

  assert.equal(ctrl.isProviderTestCurrent(rev + 1, snapshot), false);

  ctrl.dispose();
  assert.equal(ctrl.isProviderTestCurrent(rev, snapshot), false);
});

test('ProviderSettingsController.markProviderDirty and discardDraft manage dirty state and cleanups on dispose', () => {
  const dom = createProviderDom();
  const ctrl = createProviderSettingsController(dom, {});

  dom.gChatModelSelect.dispatchEvent({ type: 'change' });
  assert.equal(ctrl.providerDirty, true);
  assert.equal(ctrl.dirtyProviderFields.has('gChatModelSelect'), true);
  assert.equal(ctrl.dirtyProviderFields.has('gChatModel'), true);

  ctrl.discardDraft();
  assert.equal(ctrl.providerDirty, false);
  assert.equal(ctrl.dirtyProviderFields.size, 0);

  ctrl.dispose();
  dom.gBaseUrl.dispatchEvent({ type: 'input' });
  assert.equal(ctrl.providerDirty, false);
});

test('ProviderSettingsController.saveAndActivateProvider enforces guards and private-endpoint check', async () => {
  const prevDoc = globalThis.document;
  globalThis.document = {
    getElementById: () => null,
    createElement: () => createElement(),
  };
  try {
    const dom = createProviderDom();
    const ctrl = createProviderSettingsController(dom, {
      isConfigSaving: () => true,
    });

    // Blocked when config is saving
    assert.equal(await ctrl.saveAndActivateProvider(), false);

    // Blocked when custom provider uses loopback URL without allowPrivateEndpoints
    const ctrl2 = createProviderSettingsController(dom, {});
    dom.gProvider.value = '__custom__';
    dom.gBaseUrl.value = 'http://127.0.0.1:11434/v1';
    dom.gChatModel.value = 'llama3';
    dom.gAllowPrivateEndpoints.checked = false;

    const ok = await ctrl2.saveAndActivateProvider();
    assert.equal(ok, false);
    assert.equal(dom.gProviderTestResult.className, 'test-result-box test-result-error');
    assert.equal(dom.gAllowPrivateEndpoints.focused, true);
    assert.equal(ctrl2.isProviderSaving(), false);
  } finally {
    globalThis.document = prevDoc;
  }
});

test('ProviderSettingsController.saveAndActivateProvider validates required fields and resets saving flag on error', async () => {
  const prevDoc = globalThis.document;
  globalThis.document = {
    getElementById: () => null,
    createElement: () => createElement(),
  };
  try {
    const dom = createProviderDom();
    const ctrl = createProviderSettingsController(dom, {});

    dom.gBaseUrl.value = '   ';
    assert.equal(await ctrl.saveAndActivateProvider(), false);
    assert.equal(ctrl.isProviderSaving(), false);

    dom.gBaseUrl.value = 'https://api.openai.com/v1';
    dom.gChatModel.value = '';
    assert.equal(await ctrl.saveAndActivateProvider(), false);
    assert.equal(ctrl.isProviderSaving(), false);

    dom.gChatModel.value = 'gpt-4o-mini';
    dom.gApiKey.value = '';
    ctrl.cachedProviders = [{ id: 'openai', api_key: '' }];
    assert.equal(await ctrl.saveAndActivateProvider(), false);
    assert.equal(dom.gApiKey.focused, true);
    assert.equal(ctrl.isProviderSaving(), false);
  } finally {
    globalThis.document = prevDoc;
  }
});
