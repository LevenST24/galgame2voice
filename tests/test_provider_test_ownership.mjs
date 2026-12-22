import assert from 'node:assert/strict';
import test from 'node:test';
import {
  initGlobalSettings, openGlobalSettings, handleProviderTest, handleActivateProvider, saveGlobalConfig,
  loadGlobalConfig, getCurrentActiveProvider, onProviderChange, loadProviders, getActiveProviderCheck,
  noteActiveProviderReplied,
} from '../frontend/src/controllers/global_settings.js';
import { openModal, closeModal } from '../frontend/src/settings_ui.js';

const settle = () => new Promise(resolve => setImmediate(resolve));
const response = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });

function element(tag = 'div', initialValue = '') {
  const classes = new Set(['hidden']);
  const listeners = {};
  let value = initialValue;
  let innerHTML = '';
  const children = [];
  const el = {
    tag, textContent: '', disabled: false, hidden: true, inert: false, type: 'text', children, dataset: {},
    get className() { return [...classes].join(' '); },
    set className(val) { classes.clear(); if (val) val.split(/\s+/).filter(Boolean).forEach(c => classes.add(c)); },
    get innerHTML() { return innerHTML; },
    set innerHTML(val) { innerHTML = String(val); if (val === '') children.length = 0; },
    get value() {
      if (tag !== 'select') return value;
      return children.find(c => c.selected)?.value ?? (children[0]?.value || '');
    },
    set value(v) {
      value = String(v);
      if (tag === 'select') for (const c of children) c.selected = (c.value === String(v));
    },
    classList: {
      add: c => classes.add(c), remove: c => classes.delete(c), contains: c => classes.has(c),
      toggle: (c, force) => (force ?? !classes.has(c)) ? classes.add(c) : classes.delete(c),
    },
    addEventListener: (name, fn) => { (listeners[name] ||= []).push(fn); },
    removeEventListener: (name, fn) => {
      const idx = listeners[name]?.indexOf(fn) ?? -1;
      if (idx >= 0) listeners[name].splice(idx, 1);
    },
    dispatch: (name = 'input') => Promise.all((listeners[name] || []).map(fn => fn({ target: el }))),
    appendChild(child) {
      children.push(child);
      if (tag === 'select' && child.selected) for (const c of children) if (c !== child) c.selected = false;
    },
    querySelector: () => null, querySelectorAll: () => [], focus: () => {}, select: () => {},
  };
  return el;
}

const DOM_SPEC = {
  globalModal: ['div'], gProvider: ['select', 'openai'], gBaseUrl: ['input', 'https://api.openai.com/v1'],
  gChatModel: ['input', 'gpt-4o'], gApiKey: ['input', 'sk-openai-key'], gReasoningEffort: ['select', ''],
  gCustomName: ['input', ''], gProviderTest: ['button'], gProviderActivate: ['button', '保存并启用'],
  gTgSave: ['button', '保存设置'], gProviderTestResult: ['div'], gTestResultTitle: ['div'], gTestResultLatency: ['div'],
  gTestResultBody: ['div'], gProviderActiveBadge: ['div'], gProviderActive: ['div'], gProviderDesc: ['div'],
  gProviderKeyTag: ['div'], gKeyStatusText: ['div'], gApiKeyTip: ['div'], gBtnResetBaseUrl: ['button'],
  gChatModelSelect: ['select'], gAudioRetention: ['input', '30'],
};

function fixture(t, extraCallbacks = {}) {
  const toasts = [];
  const toastRoot = {
    querySelectorAll: () => [],
    appendChild(el) { toasts.push(el.textContent); queueMicrotask(() => clearTimeout(el._timer)); },
  };
  globalThis.document = {
    getElementById: id => (id === 'toastRoot' ? toastRoot : null),
    createElement: tag => Object.assign(element(tag), tag === 'option' ? { selected: false } : {}),
    activeElement: null,
  };
  globalThis.localStorage = { getItem: () => null, setItem: () => {} };
  const dom = Object.fromEntries(Object.entries(DOM_SPEC).map(([id, args]) => [id, element(...args)]));
  initGlobalSettings(dom, { openModal, closeModal, ...extraCallbacks });
  t.after(() => {
    closeModal(dom.globalModal);
    globalThis.document = { getElementById: () => null, createElement: tag => element(tag), activeElement: null };
  });
  return { dom, toasts };
}

const OPENAI = { id: 'openai', name: 'OpenAI', is_active: true, chat_model: 'gpt-4o', api_base_url: 'https://api.openai.com/v1' };
const CUSTOM_MODEL_PROVIDERS = [OPENAI,
  { id: 'custom', name: '自定义模型', is_active: false, chat_model: 'old-draft', api_base_url: 'https://synthetic.invalid/v1' }];

function deferred(t, onCleanup = resolve => resolve(response({}))) {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  t.after(() => onCleanup(resolve, reject));
  return { promise, resolve, reject };
}

function installFetch({ providers = [{ id: 'openai', name: 'OpenAI', is_active: true, chat_model: 'gpt-4o' }], onTest, onProviderPost, onRequest }) {
  globalThis.fetch = async (url, options = {}) => {
    if (onTest && url.includes('/api/providers/test')) return onTest(url, options);
    if (onProviderPost && url === '/api/providers' && options.method === 'POST') return onProviderPost(url, options);
    const res = await onRequest?.(url, options);
    if (res !== undefined) return res;
    return url === '/api/providers' ? response({ providers, presets: [] }) : response({});
  };
}

async function openFixture(t, extraCallbacks = {}) {
  const res = fixture(t, extraCallbacks);
  openModal(res.dom.globalModal);
  await loadProviders();
  return res;
}

async function setupPendingTest(t, options = {}) {
  const { promise, resolve: resolveTest } = deferred(t);
  installFetch({ ...options, onTest: () => promise });
  return { ...(await openFixture(t)), resolveTest };
}

const resultHidden = (dom) => dom.gProviderTestResult.classList.contains('hidden');

test('cross-provider switch invalidates in-flight test and prevents result/toast/button pollution', async t => {
  const { dom, toasts, resolveTest } = await setupPendingTest(t, { providers: [
    { id: 'openai', name: 'OpenAI', is_active: true, chat_model: 'gpt-4o' },
    { id: 'deepseek', name: 'DeepSeek', is_active: false, chat_model: 'deepseek-chat' },
  ] });
  dom.gProvider.value = 'openai';
  const testing = handleProviderTest();
  assert.equal(dom.gProviderTest.disabled, true);
  dom.gProvider.value = 'deepseek';
  onProviderChange();
  assert.equal(dom.gProviderTest.disabled, false, 'switching provider restores the test button');
  assert.equal(resultHidden(dom), true);

  resolveTest(response({ success: false, error: 'Incorrect API key provided' }));
  await testing;
  assert.equal(resultHidden(dom), true);
  assert.equal(dom.gTestResultBody.textContent, '');
  assert.equal(toasts.length, 0);
});

// Editing the draft the in-flight test was for frees the button at once, and the late answer is dropped.
for (const [name, field, before, after, late] of [
  ['editing model draft while test is in flight invalidates old test and enables immediate new test',
    'gChatModel', 'gpt-4o', 'gpt-4o-mini-edited', { success: true, latency_ms: 80, models: ['gpt-4o'] }],
  ['editing api_key draft while test is in flight invalidates old test',
    'gApiKey', 'sk-old-wrong-key', 'sk-new-valid-key', { success: false, error: '401 Unauthorized: Invalid key' }],
]) {
  test(name, async t => {
    const { dom, toasts, resolveTest } = await setupPendingTest(t);
    dom[field].value = before;
    const testing = handleProviderTest();
    dom[field].value = after;
    await dom[field].dispatch('input');
    assert.equal(dom.gProviderTest.disabled, false, 'editing the draft allows an immediate new test');
    resolveTest(response(late));
    await testing;
    assert.equal(resultHidden(dom), true);
    assert.equal(toasts.length, 0);
  });
}

test('closing modal while test is in flight invalidates test and prevents toast outside modal', async t => {
  const { dom, toasts, resolveTest } = await setupPendingTest(t);
  const testing = handleProviderTest();
  closeModal(dom.globalModal);
  resolveTest(response({ success: true, latency_ms: 100 }));
  await testing;
  assert.equal(toasts.length, 0);
  openGlobalSettings();
  await settle();
  assert.equal(resultHidden(dom), true, 'reopening starts with a clean result box');
});

test('older test finally cannot clear busy state of a newer test', async t => {
  const first = deferred(t);
  const second = deferred(t);
  let callCount = 0;
  installFetch({ onTest: () => (++callCount === 1 ? first.promise : second.promise) });
  const { dom, toasts } = await openFixture(t);

  dom.gChatModel.value = 'model-1';
  const test1 = handleProviderTest();
  dom.gChatModel.value = 'model-2';
  await dom.gChatModel.dispatch('input');
  const test2 = handleProviderTest();
  const assertBusy = () => {
    assert.equal(dom.gProviderTest.disabled, true);
    assert.match(dom.gProviderTest.innerHTML, /测试中/);
  };
  assertBusy();
  first.resolve(response({ success: false, error: 'model-1 failed' }));
  await test1;
  assertBusy();

  second.resolve(response({ success: true, latency_ms: 50, models: ['model-2'] }));
  await test2;
  assert.equal(dom.gProviderTest.disabled, false);
  assert.equal(resultHidden(dom), false);
  assert.match(dom.gTestResultBody.textContent, /model-2/);
  assert.equal(toasts.length, 1, 'only Test 2 emitted a toast');
});

test('normal current test success renders result box, latency, and success toast', async t => {
  installFetch({ onTest: () => response({ success: true, latency_ms: 45, models: ['gpt-4o', 'gpt-4o-mini'] }) });
  const { dom, toasts } = await openFixture(t);
  await handleProviderTest();
  assert.equal(resultHidden(dom), false);
  assert.match(dom.gProviderTestResult.className, /test-result-success/);
  assert.equal(dom.gTestResultTitle.textContent, '连通性测试通过');
  assert.equal(dom.gTestResultLatency.textContent, '耗时 45ms');
  assert.match(dom.gTestResultBody.textContent, /2 个可用模型/);
  assert.ok(toasts.some(msg => /连通性测试成功.*45 ms/.test(msg)));
});

test('normal current test failure renders error title, guidance, and error toast', async t => {
  installFetch({ onTest: () => response({
    success: false, error_code: 'OPENAI_AUTH_FAILED', error_title: 'OpenAI API Key 身份验证失败（401）',
    error: 'OpenAI API Key 身份验证失败 (401 Unauthorized)', diagnostic: '请前往控制台检查', status_code: 401,
  }) });
  const { dom, toasts } = await openFixture(t);
  await handleProviderTest();
  assert.equal(resultHidden(dom), false);
  assert.match(dom.gProviderTestResult.className, /test-result-error/);
  assert.match(dom.gTestResultTitle.textContent, /API Key/);
  assert.match(dom.gTestResultBody.textContent, /请前往控制台检查/);
  assert.ok(toasts.some(msg => /连通性测试未通过/.test(msg)));
});

test('a test of the saved model with its stored key decides whether home may call the model available', async t => {
  let answer = response({ success: false, error_title: '连接被拒绝', error: 'Connection refused' });
  let release = null;
  let updates = 0;
  installFetch({ providers: [OPENAI], onTest: () => (release ? new Promise(r => { release = r; }).then(() => answer) : answer) });
  const { dom } = await openFixture(t, { updateBadge: () => { updates++; } });
  dom.gApiKey.value = '';
  assert.equal(getActiveProviderCheck(), null, 'an untested model has no connection result');
  await handleProviderTest();
  assert.equal(getActiveProviderCheck(), 'failed');
  assert.ok(updates > 0, 'home and the stage badge are told about the result');

  answer = response({ success: true, latency_ms: 30, models: ['gpt-4o'] });
  release = true;
  const testing = handleProviderTest();
  await settle();
  assert.equal(getActiveProviderCheck(), 'checking');
  release(); await testing;
  assert.equal(getActiveProviderCheck(), 'ok');

  // A key typed into the form is not the saved one, so its result says nothing about the saved model.
  answer = response({ success: false, error: '401' });
  dom.gApiKey.value = 'sk-draft-key';
  await dom.gApiKey.dispatch('input');
  await handleProviderTest();
  assert.equal(getActiveProviderCheck(), 'ok');
});

test('a reply from the saved model clears an earlier failed connectivity test', async t => {
  installFetch({ providers: [OPENAI], onTest: () => response({ success: false, error: 'Connection refused' }) });
  let updates = 0;
  const { dom } = await openFixture(t, { updateBadge: () => { updates++; } });
  dom.gApiKey.value = '';
  await handleProviderTest();
  assert.equal(getActiveProviderCheck(), 'failed');
  const before = updates;
  noteActiveProviderReplied();
  assert.equal(getActiveProviderCheck(), 'ok', 'the stage and home no longer say 连接失败');
  assert.ok(updates > before, 'the badge is redrawn');
});

function countTests() {
  const calls = [];
  installFetch({ onTest: (url, options) => { calls.push({ url, options }); return response({ success: true, latency_ms: 40 }); } });
  return calls;
}

test('calling initGlobalSettings twice with same controls does not issue duplicate test requests on single click', async t => {
  const calls = countTests();
  const { dom } = await openFixture(t);
  initGlobalSettings(dom, { openModal, closeModal });
  await dom.gProviderTest.dispatch('click');
  assert.equal(calls.length, 1, 'one click issues exactly one test request');
});

test('reinit disposes previous controller: events on old DOM cannot mutate new controls or issue tests', async t => {
  const calls = countTests();
  const fixture1 = await openFixture(t);
  const fixture2 = await openFixture(t);
  await fixture1.dom.gProviderTest.dispatch('click');
  assert.equal(calls.length, 0);
  assert.equal(fixture2.dom.gProviderTest.disabled, false);
});

test('reinit disposes previous controller: old in-flight test resolving after reinit cannot mutate new DOM or toasts', async t => {
  const { promise, resolve } = deferred(t);
  installFetch({ onTest: () => promise });
  const fixture1 = await openFixture(t);
  const pending1 = handleProviderTest();
  assert.equal(fixture1.dom.gProviderTest.disabled, true);
  const fixture2 = await openFixture(t);
  resolve(response({ success: true, latency_ms: 35, models: ['gpt-4o'] }));
  await pending1;
  assert.equal(resultHidden(fixture2.dom), true);
  assert.equal(fixture2.dom.gTestResultBody.textContent, '');
  assert.equal(fixture2.toasts.length, 0);
});

// Starts a custom-model save on a first coordinator, then replaces it with a second one before the answer.
async function saveThenReinit(t, model, second = {}) {
  const fixture1 = await openFixture(t);
  fixture1.dom.gProvider.value = 'custom';
  fixture1.dom.gChatModel.value = model;
  fixture1.dom.gBaseUrl.value = 'https://synthetic.invalid/v1';
  const pendingSave1 = handleActivateProvider();
  await settle();
  return { fixture1, pendingSave1, fixture2: await openFixture(t, second) };
}
const customProvider = (chat_model, is_active) => ({ provider: { id: 'custom', name: '自定义模型', api_base_url: 'https://synthetic.invalid/v1', chat_model, is_active } });
const assertUsable = (dom) => {
  assert.equal(dom.gProviderActivate.disabled, false);
  assert.equal(dom.gTgSave.disabled, false);
};

test('reinit disposes previous controller: in-flight save resolving with acknowledged success cannot mutate new coordinator', async t => {
  const { promise, resolve } = deferred(t);
  installFetch({ providers: CUSTOM_MODEL_PROVIDERS, onProviderPost: () => promise });
  let badgeUpdates2 = 0;
  const { fixture1, pendingSave1, fixture2 } = await saveThenReinit(t, 'old-draft-1', { updateBadge: () => { badgeUpdates2++; } });
  assert.equal(fixture1.dom.gProviderActivate.disabled, true);
  fixture2.dom.gProvider.value = 'openai';
  fixture2.dom.gChatModel.value = 'new-active-draft-2';
  const badgeUpdatesBeforeRelease = badgeUpdates2;
  resolve(response(customProvider('old-draft-1', true)));
  assert.equal(await pendingSave1, true, 'the acknowledged server write still reports success');
  await settle();
  assert.equal(badgeUpdates2, badgeUpdatesBeforeRelease);
  assert.deepEqual(fixture2.toasts, []);
  assert.equal(fixture2.dom.gChatModel.value, 'new-active-draft-2');
  assertUsable(fixture2.dom);
  assert.notEqual(getCurrentActiveProvider()?.chat_model, 'old-draft-1');
});

test('reinit disposes previous controller: in-flight save rejecting or unconfirmed cannot leak error toast or disable new controls', async t => {
  const { promise, reject } = deferred(t, (_resolve, rejectLater) => rejectLater(new Error('cleanup')));
  installFetch({ providers: CUSTOM_MODEL_PROVIDERS, onProviderPost: () => promise });
  const { pendingSave1, fixture2 } = await saveThenReinit(t, 'failing-draft', { updateBadge: () => {} });
  fixture2.dom.gChatModel.value = 'stable-model';
  reject(Object.assign(new Error('网络连接中断，无法确认写入结果'), { code: 'PROVIDER_UNCONFIRMED' }));
  assert.equal(await pendingSave1, false);
  await settle();
  assert.deepEqual(fixture2.toasts, []);
  assertUsable(fixture2.dom);
  assert.equal(fixture2.dom.gChatModel.value, 'stable-model');
});

test('reinit disposes previous controller: in-flight footer save cannot leak success toast or clear new busy state', async t => {
  const oldConfig = deferred(t);
  const newConfig = deferred(t);
  let providerPosts = 0;
  let configPosts = 0;
  installFetch({
    providers: [OPENAI, { id: 'custom', name: '自定义模型', is_active: false, chat_model: 'custom-model', api_base_url: 'https://custom.api/v1' }],
    onProviderPost: (_url, options) => { providerPosts++; return response({ provider: { ...JSON.parse(options.body), is_active: true } }); },
    onRequest: (url, options) => {
      if (url === '/api/config' && options.method === 'POST') return ++configPosts === 1 ? oldConfig.promise : newConfig.promise;
      if (url === '/api/config') return response({ status: 'ok', settings: { audio_retention_minutes: 30 } });
    },
  });
  const assertBusy = (dom, busy) => {
    assert.equal(dom.gTgSave.disabled, busy);
    assert.equal(dom.gProviderActivate.disabled, busy);
  };

  const fixture1 = await openFixture(t);
  await loadGlobalConfig();
  fixture1.dom.gAudioRetention.value = '45';
  await fixture1.dom.gAudioRetention.dispatch('input');
  const pendingOldFooterSave = saveGlobalConfig();
  await settle();
  assert.equal(configPosts, 1);
  assertBusy(fixture1.dom, true);

  let badgeUpdates2 = 0;
  const fixture2 = await openFixture(t, { updateBadge: () => { badgeUpdates2++; } });
  await loadGlobalConfig();
  fixture2.dom.gProvider.value = 'custom';
  fixture2.dom.gChatModel.value = 'new-unsaved-model';
  await fixture2.dom.gChatModel.dispatch('input');
  fixture2.dom.gAudioRetention.value = '90';
  await fixture2.dom.gAudioRetention.dispatch('input');
  const pendingNewFooterSave = saveGlobalConfig();
  await settle();
  assert.equal(configPosts, 1, 'the second save waits behind the first in the mutation queue');
  assertBusy(fixture2.dom, true);

  oldConfig.resolve(response({ status: 'ok', settings: { audio_retention_minutes: 45 } }));
  await pendingOldFooterSave;
  await settle();
  assert.equal(configPosts, 2);
  assertBusy(fixture2.dom, true);
  assert.equal(fixture2.dom.gAudioRetention.value, '90');
  assert.equal(fixture2.dom.gChatModel.value, 'new-unsaved-model');
  assert.deepEqual(fixture2.toasts, []);
  assert.equal(badgeUpdates2, 1);

  newConfig.resolve(response({ status: 'ok', settings: { audio_retention_minutes: 90 } }));
  await pendingNewFooterSave;
  await settle();
  assert.equal(providerPosts, 0, 'footer save never posts provider updates');
  assertBusy(fixture2.dom, false);
  assert.ok(fixture2.toasts.includes('全局配置已保存'));
  assert.equal(getCurrentActiveProvider()?.id, 'openai');
});

test('reinit disposes previous controller: in-flight save lacking active confirmation does not issue fallback activation after disposal', async t => {
  const { promise, resolve } = deferred(t);
  let activationCalls = 0;
  installFetch({
    providers: CUSTOM_MODEL_PROVIDERS,
    onProviderPost: () => promise,
    onRequest: url => {
      if (url.includes('/activate')) { activationCalls++; return response({ active_provider: { id: 'custom', name: '自定义模型' } }); }
    },
  });
  const { pendingSave1, fixture2 } = await saveThenReinit(t, 'fallback-draft');
  resolve(response(customProvider('fallback-draft', false)));
  await pendingSave1;
  await settle();
  assert.equal(activationCalls, 0, 'a disposed controller must not activate as a fallback');
  assert.deepEqual(fixture2.toasts, []);
});

test('switching provider in dropdown activates via handleActivateProvider without editing inputs while footer save ignores it', async t => {
  const providerPosts = [];
  let currentProviders = [
    { ...OPENAI, api_key: 'sk-****openai' },
    { id: 'deepseek', name: 'DeepSeek', is_active: false, chat_model: 'deepseek-chat', api_base_url: 'https://api.deepseek.com/v1', api_key: 'sk-****1234' },
  ];
  globalThis.fetch = async (url, options = {}) => {
    if (url === '/api/providers' && options.method === 'POST') {
      const payload = JSON.parse(options.body);
      providerPosts.push(payload);
      const known = currentProviders.some(p => p.id === payload.id);
      currentProviders = currentProviders.map(p => (p.id === payload.id ? { ...p, ...payload, is_active: true } : { ...p, is_active: false }));
      if (!known) currentProviders.push({ ...payload, is_active: true });
      return response({ provider: { ...payload, is_active: true } });
    }
    if (url === '/api/config') return response({ status: 'ok', settings: options.method === 'POST' ? {} : { audio_retention_minutes: 30 } });
    if (url === '/api/providers') {
      return response({ providers: currentProviders, presets: [
        { id: 'openai', name: 'OpenAI', default_chat_model: 'gpt-4o', default_base_url: 'https://api.openai.com/v1' },
        { id: 'deepseek', name: 'DeepSeek', default_chat_model: 'deepseek-chat', default_base_url: 'https://api.deepseek.com/v1' },
        { id: 'custom', name: '自定义', default_chat_model: 'gemma3:latest', default_base_url: 'http://127.0.0.1:11434/v1' },
      ] });
    }
    return response({});
  };
  const { dom, toasts } = fixture(t);
  openModal(dom.globalModal);
  await loadGlobalConfig();
  await loadProviders();
  assert.equal(getCurrentActiveProvider()?.id, 'openai');
  assert.equal(dom.gProvider.value, 'openai');

  dom.gProvider.value = 'deepseek';
  await dom.gProvider.dispatch('change');
  await saveGlobalConfig();
  await settle();
  assert.equal(providerPosts.length, 0, 'footer save must not post provider save');
  assert.equal(getCurrentActiveProvider()?.id, 'openai');
  assert.ok(toasts.includes('全局配置已保存'));

  // 「保存并启用此模型」 activates the picked provider without any other edit, also the keyless custom one.
  for (const [choice, id] of [[null, 'deepseek'], ['custom', 'custom']]) {
    providerPosts.length = 0;
    toasts.length = 0;
    if (choice) {
      dom.gProvider.value = choice;
      await dom.gProvider.dispatch('change');
    }
    await handleActivateProvider();
    await settle();
    assert.equal(providerPosts.length, 1);
    assert.equal(providerPosts[0].id, id);
    assert.equal(providerPosts[0].is_active, true);
    assert.equal(getCurrentActiveProvider()?.id, id);
    // The test that follows fails here: nothing may claim success first, and the failure says the settings were kept.
    assert.ok(toasts.some(msg => /^已保存 .+，正在测试能不能连上…$/.test(msg)));
    assert.ok(!toasts.some(msg => msg.includes('成功')), toasts.join(' | '));
    assert.ok(toasts.some(msg => msg.startsWith('设置已保存，但还不能聊天: ')), toasts.join(' | '));
  }
});
