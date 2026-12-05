import assert from 'node:assert/strict';
import test from 'node:test';
import { initGlobalSettings, handleProviderTest, handleActivateProvider, saveGlobalConfig, loadGlobalConfig,
  onProviderChange, loadProviders } from '../frontend/src/controllers/global_settings.js';
import { openModal, closeModal } from '../frontend/src/settings_ui.js';

const response = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
const PRIVATE_HINT = '允许连接本机或局域网的模型服务';

function element(tag = 'div', initialValue = '') {
  const classes = new Set(['hidden']), listeners = {}, children = [];
  let _value = initialValue, _innerHTML = '', _textContent = '';
  const el = {
    tag, disabled: false, checked: false, hidden: true, inert: false, type: tag === 'input' ? 'text' : '',
    children, dataset: {}, focusCalls: 0, scrollCalls: 0,
    get textContent() { return _textContent + children.map(c => c.textContent).join(''); },
    set textContent(val) { _textContent = String(val); children.length = 0; },
    get className() { return [...classes].join(' '); },
    set className(val) { classes.clear(); if (val) val.split(/\s+/).filter(Boolean).forEach(c => classes.add(c)); },
    get innerHTML() { return _innerHTML; },
    set innerHTML(val) { _innerHTML = String(val); if (val === '') children.length = 0; },
    get value() {
      if (tag !== 'select') return _value;
      const selected = children.find(c => c.selected);
      return selected ? selected.value : (children[0]?.value || _value);
    },
    set value(v) { _value = String(v); if (tag === 'select') for (const c of children) c.selected = (c.value === String(v)); },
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
    querySelector: () => null, querySelectorAll: () => [],
    focus() { el.focusCalls += 1; if (globalThis.document) globalThis.document.activeElement = el; },
    scrollIntoView() { el.scrollCalls += 1; },
    select: () => {},
  };
  return el;
}

function fixture(t) {
  const toasts = [];
  const toastRoot = {
    querySelectorAll: () => [],
    appendChild(el) { toasts.push(el.textContent); queueMicrotask(() => clearTimeout(el._timer)); },
  };
  globalThis.document = {
    getElementById: id => (id === 'toastRoot' ? toastRoot : null),
    createElement: tag => { const el = element(tag); if (tag === 'option') el.selected = false; return el; },
    activeElement: null, hidden: false,
  };
  globalThis.localStorage = { getItem: () => null, setItem: () => {} };
  const dom = Object.fromEntries(Object.entries({
    globalModal: ['div'], gProvider: ['select', 'openai'], gBaseUrl: ['input', 'https://api.openai.com/v1'],
    gChatModel: ['input', 'gpt-4o'], gApiKey: ['input', ''], gReasoningEffort: ['select', ''], gCustomName: ['input', ''],
    gCustomNameField: ['div'], gAllowPrivateEndpoints: ['input'], gPrivateEndpointsStatus: ['small'],
    gProviderTest: ['button'], gProviderActivate: ['button'], gTgSave: ['button', '保存设置'],
    gProviderTestResult: ['div'], gTestResultTitle: ['div'], gTestResultLatency: ['div'], gTestResultBody: ['div'],
    gProviderActiveBadge: ['div'], gProviderActive: ['div'], gProviderDesc: ['div'], gProviderKeyTag: ['div'],
    gKeyStatusText: ['div'], gApiKeyTip: ['div'], gBtnResetBaseUrl: ['button'], gBtnClearKey: ['button'],
    gChatModelSelect: ['select'], gParamSpeed: ['input', '1'], gAudioRetention: ['input', '30'],
  }).map(([id, args]) => [id, element(...args)]));
  dom.gAllowPrivateEndpoints.type = 'checkbox';
  dom.gProviderActivate.innerHTML = '<span>保存并启用</span>';
  dom.gProviderTest.innerHTML = '<span>测试连通性</span>';
  initGlobalSettings(dom, { openModal, closeModal });
  t.after(() => {
    closeModal(dom.globalModal);
    globalThis.document = { getElementById: () => null, createElement: tag => element(tag), activeElement: null };
  });
  return { dom, toasts };
}

const activeOpenaiProviders = () => ({
  providers: [{ id: 'openai', name: 'OpenAI', is_active: true, chat_model: 'gpt-4o', api_base_url: 'https://api.openai.com/v1' }],
  presets: [],
});

function installPrivateFetch({ onTest, onPost, configSettings }) {
  globalThis.fetch = async (url, options = {}) => {
    if (onTest && url.includes('/api/providers/test')) return onTest(url, options);
    if (onPost && options.method === 'POST') return onPost(url, options);
    if (url === '/api/providers') return response(activeOpenaiProviders());
    if (url === '/api/config') return response({ status: 'ok', settings: configSettings });
    return response({});
  };
}

// Serves the given provider list and an empty config.
function serveProviders(providers) {
  globalThis.fetch = async url => response(url === '/api/providers'
    ? { providers, presets: [], builtin_presets: [] } : { status: 'ok', settings: {} });
}

async function openLoadedSettings(t, { loadConfig = false } = {}) {
  const loaded = fixture(t);
  openModal(loaded.dom.globalModal);
  await loadProviders();
  if (loadConfig) await loadGlobalConfig();
  return loaded;
}

const DEEPSEEK = { id: 'deepseek', name: 'DeepSeek', is_active: true, chat_model: 'deepseek-chat', api_key: '' };
const keyLinks = dom => dom.gApiKeyTip.children.filter(c => c.tag === 'a');
const recorder = list => (url, options) => { list.push({ url, body: JSON.parse(options.body) }); };

async function editCustomDraft(dom, provider, fields) {
  dom.gProvider.value = provider;
  onProviderChange();
  for (const [id, value] of fields) { dom[id].value = value; await dom[id].dispatch('input'); }
}

test('active cloud provider without a key is marked unusable', async t => {
  serveProviders([DEEPSEEK]);
  const { dom } = await openLoadedSettings(t);
  const selected = dom.gProvider.children.find(opt => opt.value === 'deepseek');
  assert.equal(dom.gProviderActiveBadge.textContent, '未填密钥');
  assert.match(selected.textContent, /未填密钥/);
  assert.doesNotMatch(selected.textContent, /当前生效/);
});

test('missing key tip links to provider API key page and clears on configured or custom provider', async t => {
  serveProviders([DEEPSEEK, { id: 'openai', name: 'OpenAI', is_active: false, chat_model: 'gpt-4o', api_key: 'sk-***1234' }]);
  const { dom } = await openLoadedSettings(t);
  assert.match(dom.gApiKeyTip.textContent, /^还没有填写密钥。/);
  const links = keyLinks(dom);
  assert.equal(links.length, 1);
  assert.equal(links[0].href, 'https://platform.deepseek.com/api_keys');
  assert.equal(links[0].target, '_blank');
  assert.match(links[0].rel, /\bnoopener\b/);
  assert.equal(links[0].textContent, '去 DeepSeek 官网申请 API 密钥');
  for (const provider of ['openai', '__custom__']) {
    dom.gProvider.value = provider;
    onProviderChange();
    assert.equal(keyLinks(dom).length, 0);
  }
});

test('unreadable saved API key explains Windows account encryption instead of saying never filled', async t => {
  serveProviders([{ ...DEEPSEEK, api_key_unreadable: true }]);
  const { dom } = await openLoadedSettings(t);
  assert.match(dom.gApiKeyTip.textContent, /^之前保存的 API 密钥在这台电脑上读不出来：密钥按 Windows 账户加密保存，换电脑、重装系统或换账户后需要重新填写。请重新填写并保存。/);
  assert.doesNotMatch(dom.gKeyStatusText.textContent, /未配置 API Key/);
});

test('blocks handleProviderTest locally for custom provider with loopback or private URLs when gAllowPrivateEndpoints is unchecked', async t => {
  const testRequests = [];
  installPrivateFetch({
    onTest: (url, options) => {
      recorder(testRequests)(url, options);
      return response({ success: false, error: 'HTTP 400 private endpoint forbidden' }, 400);
    },
    configSettings: { allow_private_llm_endpoints: false },
  });
  const { dom, toasts } = await openLoadedSettings(t, { loadConfig: true });
  const allow = dom.gAllowPrivateEndpoints;
  assert.equal(allow.checked, false);

  // Selecting '__custom__' prefills http://127.0.0.1:11434/v1
  dom.gProvider.value = '__custom__';
  onProviderChange();
  assert.equal(dom.gBaseUrl.value, 'http://127.0.0.1:11434/v1');
  await handleProviderTest();
  assert.equal(testRequests.length, 0);
  assert.equal(allow.checked, false);
  assert.equal(allow.focusCalls, 1);
  assert.equal(globalThis.document.activeElement, allow);
  assert.equal(allow.scrollCalls, 1);
  assert.equal(dom.gProviderTest.disabled, false);
  assert.equal(dom.gProviderTestResult.classList.contains('hidden'), false);
  assert.match(dom.gProviderTestResult.className, /test-result-error/);
  assert.equal(dom.gTestResultTitle.textContent, '尚未开启本机 / 局域网连接权限');
  assert.equal(dom.gTestResultLatency.textContent, '未发送');
  assert.match(dom.gTestResultBody.textContent, /允许连接本机或局域网的模型服务/);
  assert.match(dom.gPrivateEndpointsStatus.textContent, /请先勾选「允许连接本机或局域网的模型服务」/);
  assert.ok(toasts.some(msg => msg.includes(PRIVATE_HINT)));

  dom.gProvider.value = 'custom';
  onProviderChange();
  for (const url of ['http://localhost:8000/v1', 'http://ollama.localhost:8000/v1', 'http://ollama.local:11434/v1',
    'http://0.0.0.0:11434/v1', 'http://192.168.1.20:8000/v1', 'http://10.0.0.8:8000/v1', 'http://169.254.10.20:8000/v1',
    'http://172.16.5.4:8000/v1', 'http://100.64.1.2:8000/v1', 'http://[::1]:11434/v1', 'http://[::]:11434/v1',
    'http://[fe80::1]:8000/v1', 'http://[fd00::1]:8000/v1', 'http://[::ffff:127.0.0.1]:8000/v1']) {
    allow.focusCalls = 0;
    dom.gProviderTestResult.className = 'test-result-box hidden';
    dom.gBaseUrl.value = url;
    await handleProviderTest();
    assert.equal(testRequests.length, 0, url);
    assert.equal(allow.checked, false, url);
    assert.equal(allow.focusCalls, 1, url);
    assert.equal(dom.gProviderTestResult.classList.contains('hidden'), false, url);
  }
});

test('blocks handleActivateProvider locally when gAllowPrivateEndpoints is unchecked', async t => {
  const writeRequests = [];
  installPrivateFetch({
    onPost: (url, options) => {
      recorder(writeRequests)(url, options);
      return response({
        provider: { id: 'custom', name: '自定义模型', api_base_url: 'http://127.0.0.1:11434/v1', chat_model: 'qwen3:latest', is_active: true },
      });
    },
    configSettings: { allow_private_llm_endpoints: false, speed_factor: 1 },
  });
  const { dom, toasts } = await openLoadedSettings(t, { loadConfig: true });
  await editCustomDraft(dom, '__custom__', [['gChatModel', 'qwen3:latest']]);
  assert.equal(await handleActivateProvider(), false);
  assert.equal(writeRequests.length, 0);
  assert.equal(dom.gAllowPrivateEndpoints.checked, false);
  assert.equal(dom.gAllowPrivateEndpoints.focusCalls, 1);
  assert.equal(dom.gProviderActivate.disabled, false);
  assert.match(dom.gProviderActivate.innerHTML, /保存并启用/);
  assert.equal(dom.gProviderTestResult.classList.contains('hidden'), false);
  assert.ok(toasts.some(msg => msg.includes('请先勾选「允许连接本机或局域网的模型服务」后再保存启用')));
});

test('footer saveGlobalConfig saves global config without saving private custom draft or prompting private endpoint toggle', async t => {
  const writeRequests = [];
  installPrivateFetch({
    onPost: (url, options) => {
      recorder(writeRequests)(url, options);
      return response({ status: 'ok', settings: { allow_private_llm_endpoints: false, audio_retention_minutes: 60 } });
    },
    configSettings: { allow_private_llm_endpoints: false, audio_retention_minutes: 30 },
  });
  const { dom, toasts } = await openLoadedSettings(t, { loadConfig: true });
  await editCustomDraft(dom, '__custom__', [['gChatModel', 'qwen3:latest'], ['gAudioRetention', '60']]);
  await saveGlobalConfig();
  assert.equal(writeRequests.length, 1);
  assert.equal(writeRequests[0].url, '/api/config');
  assert.equal(writeRequests[0].body.audio_retention_minutes, 60);
  assert.equal(dom.gAllowPrivateEndpoints.checked, false);
  assert.equal(dom.gAllowPrivateEndpoints.focusCalls, 0);
  assert.equal(dom.gProviderTestResult.classList.contains('hidden'), true);
  assert.equal(dom.gTgSave.disabled, false);
  assert.equal(dom.gProviderActivate.disabled, false);
  assert.equal(dom.gProvider.value, '__custom__');
  assert.equal(dom.gChatModel.value, 'qwen3:latest');
  assert.ok(toasts.includes('全局配置已保存'), JSON.stringify(toasts));
  assert.equal(toasts.some(msg => msg.includes(PRIVATE_HINT)), false, JSON.stringify(toasts));
});

test('checking gAllowPrivateEndpoints dismisses interception box and allows requests, while public custom URLs are never blocked', async t => {
  const requests = [];
  let allowPrivateSaved = false;
  let storedProviders = activeOpenaiProviders().providers;
  const count = kind => requests.filter(r => r.kind === kind).length;
  globalThis.fetch = async (url, options = {}) => {
    const method = options.method || 'GET';
    const body = options.body && JSON.parse(options.body);
    if (url.includes('/api/providers/test') && method === 'POST') {
      requests.push({ kind: 'test', body });
      return response({ success: true, latency_ms: 12, models: [body.chat_model] });
    }
    if (url === '/api/providers' && method === 'POST') {
      requests.push({ kind: 'save_provider', body });
      const saved = { id: body.id, name: body.name, api_base_url: body.api_base_url, chat_model: body.chat_model, is_active: true };
      storedProviders = [...storedProviders.filter(p => p.id !== saved.id).map(p => ({ ...p, is_active: false })), saved];
      return response({ provider: saved });
    }
    if (url === '/api/config' && method === 'POST') {
      requests.push({ kind: 'save_config', body });
      if (typeof body.allow_private_llm_endpoints === 'boolean') allowPrivateSaved = body.allow_private_llm_endpoints;
    }
    if (url === '/api/providers') return response({ providers: storedProviders, presets: [] });
    if (url === '/api/config') return response({ status: 'ok', settings: { allow_private_llm_endpoints: allowPrivateSaved } });
    return response({});
  };
  const { dom } = await openLoadedSettings(t, { loadConfig: true });

  // Public custom endpoint works even when gAllowPrivateEndpoints is unchecked
  await editCustomDraft(dom, 'custom', [['gBaseUrl', 'https://openrouter.ai/api/v1'], ['gChatModel', 'deepseek/deepseek-chat']]);
  assert.equal(dom.gAllowPrivateEndpoints.checked, false);
  await handleProviderTest();
  assert.equal(count('test'), 1);
  assert.equal(await handleActivateProvider(), true);
  assert.equal(count('save_provider'), 1);

  // A local URL is intercepted until the user checks gAllowPrivateEndpoints
  requests.length = 0;
  for (const [id, value] of [['gBaseUrl', 'http://127.0.0.1:11434/v1'], ['gChatModel', 'qwen3:latest']]) {
    dom[id].value = value; await dom[id].dispatch('input');
  }
  await handleProviderTest();
  assert.equal(requests.length, 0);
  assert.equal(dom.gProviderTestResult.classList.contains('hidden'), false);
  dom.gAllowPrivateEndpoints.checked = true;
  await dom.gAllowPrivateEndpoints.dispatch('change');
  assert.equal(dom.gProviderTestResult.classList.contains('hidden'), true);
  assert.equal(count('save_config'), 1);
  assert.match(dom.gPrivateEndpointsStatus.textContent, /已保存/);
  await handleProviderTest();
  assert.equal(count('test'), 1);
  assert.equal(dom.gTestResultTitle.textContent, '连通性测试通过');
  assert.equal(await handleActivateProvider(), true);
  assert.equal(count('save_provider'), 1);
});

test('blocks handleProviderTest locally when gBaseUrl is empty instead of sending blank URL to backend', async t => {
  const testRequests = [];
  installPrivateFetch({
    onTest: (url, options) => { recorder(testRequests)(url, options); return response({ success: true, latency_ms: 12 }); },
    configSettings: { allow_private_llm_endpoints: false },
  });
  const { dom, toasts } = await openLoadedSettings(t, { loadConfig: true });

  // Built-in provider with cleared base URL must prompt instead of silently testing default URL
  dom.gBaseUrl.value = '   ';
  await handleProviderTest();
  assert.equal(testRequests.length, 0);
  assert.equal(dom.gBaseUrl.focusCalls, 1);
  assert.equal(dom.gTestResultTitle.textContent, '请先填写接口地址');
  assert.equal(dom.gTestResultLatency.textContent, '未发送');
  assert.match(dom.gTestResultBody.textContent, /重置为默认/);
  assert.ok(toasts.some(msg => msg.includes('重置为默认')));

  // Custom provider with cleared base URL must prompt for base URL, not private-endpoint toggle
  dom.gProvider.value = '__custom__';
  onProviderChange();
  dom.gBaseUrl.value = '';
  dom.gBaseUrl.focusCalls = 0;
  await handleProviderTest();
  assert.equal(testRequests.length, 0);
  assert.equal(dom.gBaseUrl.focusCalls, 1);
  assert.equal(dom.gTestResultTitle.textContent, '请先填写接口地址');
  assert.doesNotMatch(dom.gTestResultBody.textContent, /重置为默认/);
});

test('unreadable custom API key exposes clear button and aligns diagnostics status', async t => {
  let unreadable = true;
  const deletes = [];
  const makeProvider = () => ({
    id: 'custom', name: '自定义', is_active: true, chat_model: 'qwen3:latest',
    api_base_url: 'http://127.0.0.1:11434/v1', api_key: '', api_key_unreadable: unreadable,
  });
  globalThis.fetch = async (url, options = {}) => {
    if (url === '/api/providers/custom/api_key' && options.method === 'DELETE') {
      deletes.push(url);
      unreadable = false;
      return response({ status: 'success', provider: makeProvider() });
    }
    if (url === '/api/providers') return response({ providers: [makeProvider()], presets: [], builtin_presets: [] });
    return response({ status: 'ok', active_provider: makeProvider(), settings: {} });
  };
  const { dom } = await openLoadedSettings(t);
  const diagModel = element('span'), diagModelDot = element('span');
  const origGet = globalThis.document.getElementById;
  globalThis.document.getElementById = id => id === 'gDiagModel' ? diagModel : id === 'gDiagModelDot' ? diagModelDot : origGet(id);

  assert.equal(dom.gBtnClearKey.classList.contains('hidden'), false);
  assert.match(dom.gApiKeyTip.textContent, /清除/);
  await loadGlobalConfig();
  assert.match(diagModel.textContent, /需重填 API Key/);
  assert.equal(diagModelDot.classList.contains('ok'), false);
  await dom.gBtnClearKey.dispatch('click');
  assert.deepEqual(deletes, ['/api/providers/custom/api_key']);
  assert.equal(dom.gBtnClearKey.classList.contains('hidden'), true);
  await loadGlobalConfig();
  assert.equal(diagModelDot.classList.contains('ok'), true);
});
