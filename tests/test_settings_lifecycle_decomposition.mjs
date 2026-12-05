import assert from 'node:assert/strict';
import test from 'node:test';
import { initGlobalSettings, loadGlobalConfig } from '../frontend/src/controllers/global_settings.js';
import { waitForEngine } from '../frontend/src/controllers/engine_recovery.js';
import { createEngineSettingsController } from '../frontend/src/controllers/engine_settings.js';
import { initEngineDirectory } from '../frontend/src/controllers/engine_directory.js';

const settle = () => new Promise(resolve => setImmediate(resolve));
const response = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });

function element(tag = 'div', initialValue = '') {
  const classes = new Set(['hidden']);
  const listeners = {};
  let _value = initialValue;
  let _innerHTML = '';
  const children = [];
  const el = {
    tag, textContent: '', disabled: false, hidden: true, inert: false, type: 'text', children, dataset: {}, style: {},
    get className() { return [...classes].join(' '); },
    set className(val) {
      classes.clear();
      if (val) val.split(/\s+/).filter(Boolean).forEach(c => classes.add(c));
    },
    get innerHTML() { return _innerHTML; },
    set innerHTML(val) { _innerHTML = String(val); if (val === '') children.length = 0; },
    get value() {
      if (tag === 'select' && children.length > 0) {
        const selected = children.find(c => c.selected);
        return selected ? selected.value : (children[0]?.value || '');
      }
      return _value;
    },
    set value(v) {
      _value = String(v);
      if (tag === 'select') for (const c of children) c.selected = (c.value === String(v));
    },
    classList: {
      add: c => classes.add(c),
      remove: c => classes.delete(c),
      toggle: (c, force) => (force ?? !classes.has(c)) ? classes.add(c) : classes.delete(c),
      contains: c => classes.has(c),
    },
    addEventListener: (name, fn) => { (listeners[name] ||= []).push(fn); },
    removeEventListener: (name, fn) => {
      const idx = listeners[name]?.indexOf(fn) ?? -1;
      if (idx >= 0) listeners[name].splice(idx, 1);
    },
    dispatch: (name = 'input', extra = {}) => Promise.all((listeners[name] || []).map(fn => fn({ target: el, ...extra }))),
    click: () => el.dispatch('click'),
    appendChild(child) {
      children.push(child);
      if (tag === 'select' && child.selected) for (const c of children) if (c !== child) c.selected = false;
    },
    querySelector: () => null, querySelectorAll: () => [], focus: () => {}, select: () => {},
    setAttribute: () => {}, getAttribute: () => null, scrollIntoView: () => {}, closest: () => null,
  };
  return el;
}

function createDom() {
  const tabs = element('div');
  const inferenceTab = element('button'); inferenceTab.dataset.gtab = 'inference';
  const modelsTab = element('button'); modelsTab.dataset.gtab = 'models';
  tabs.querySelectorAll = () => [inferenceTab, modelsTab];
  tabs.querySelector = sel => (sel.includes('inference') ? inferenceTab : sel.includes('models') ? modelsTab : null);
  const dom = {
    globalModal: element('div'),
    gTabs: tabs,
    gParamSovitsUrl: element('input', 'http://127.0.0.1:9880'),
    gPrecision: element('select', 'fp16'),
    gSovitsDirectory: element('input', ''),
  };
  for (const id of ['gBtnRefreshStatus', 'gBtnRestartSovits', 'gBtnTogglePrecision', 'gBtnClearCache',
    'gBtnGoPrecision', 'gBtnGoSovitsSetup', 'gBrowseSovitsDirectory', 'gSaveSovitsDirectory', 'gTgSave']) dom[id] = element('button');
  for (const id of ['gBtnTogglePrecisionText', 'gDashPrecisionBadge', 'gDashPrecisionVal', 'gDashDeviceVal',
    'gDashHardwareVal', 'gDashUptimeVal', 'gDashCacheVal', 'gDashSovitsBadge', 'gDashSovitsStatus',
    'gDashSovitsUrl', 'gSovitsDirectoryStatus']) dom[id] = element('span');
  return dom;
}

function fixture(t) {
  const toasts = [];
  const toastRoot = {
    querySelectorAll: () => [],
    appendChild(el) { toasts.push(el.textContent); queueMicrotask(() => clearTimeout(el._timer)); },
  };
  globalThis.document = {
    getElementById: id => (id === 'toastRoot' ? toastRoot : null),
    createElement: tag => element(tag),
    activeElement: null,
  };
  globalThis.localStorage = { getItem: () => null, setItem: () => {} };
  t.after(() => {
    delete globalThis.document;
    delete globalThis.localStorage;
    delete globalThis.fetch;
    delete globalThis.confirm;
  });
  return { toasts };
}

// Stubs fetch so `matchUrl` + `method` hangs until hold.release() is called.
function hangOn(matchUrl, method, fallback = {}) {
  const hold = {};
  globalThis.fetch = async (url, options = {}) => (url === matchUrl && options.method === method
    ? new Promise(resolve => { hold.release = resolve; })
    : response(fallback));
  return hold;
}

test('Candidate 3: reinit same controls does not stack coordinator or controller listeners', async t => {
  fixture(t);
  const dom = createDom();
  let configReads = 0;
  let tabSelectCount = 0;
  globalThis.fetch = async url => {
    if (url === '/api/config') { configReads++; return response({ status: 'ok', settings: {} }); }
    if (url === '/api/providers') return response({ providers: [], presets: [] });
    return response({});
  };
  initGlobalSettings(dom, { onSettingsTabChange: () => { tabSelectCount++; } });
  initGlobalSettings(dom, { onSettingsTabChange: () => { tabSelectCount++; } });

  configReads = 0;
  await dom.gBtnRefreshStatus.click();
  await settle();
  assert.equal(configReads, 1, 'loadGlobalConfig triggered exactly once per click');

  tabSelectCount = 0;
  await dom.gTabs.querySelectorAll()[0].click();
  await settle();
  assert.equal(tabSelectCount, 1, 'Tab change callback triggered exactly once per click');
});

test('Engine: precision change auto-saves with revision guard', async t => {
  const { toasts } = fixture(t);
  const dom = createDom();
  const savedPrecision = [];
  globalThis.fetch = async (url, options = {}) => {
    if (url === '/api/config' && options.method === 'POST') {
      savedPrecision.push(JSON.parse(options.body).inference_precision);
      return response({});
    }
    if (url === '/api/config') return response({ status: 'ok', settings: {} });
    if (url === '/api/providers') return response({ providers: [], presets: [] });
    return response({});
  };
  initGlobalSettings(dom);
  dom.gPrecision.value = 'cpu';
  await dom.gPrecision.dispatch('change');
  await settle();
  assert.deepEqual(savedPrecision, ['cpu']);
  assert.ok(toasts.some(msg => msg.includes('CPU 稳定模式')), 'Auto-save toast displayed');
});

test('Engine: clear cache confirms, clears local caches, and calls server endpoint', async t => {
  const { toasts } = fixture(t);
  const dom = createDom();
  let clearEndpointCalled = false;
  let confirmAsked = false;
  globalThis.confirm = () => { confirmAsked = true; return true; };
  globalThis.fetch = async (url, options = {}) => {
    if (url === '/api/cache/clear' && options.method === 'POST') {
      clearEndpointCalled = true;
      return response({ deleted_files: 42, freed_mb: 128.5 });
    }
    if (url.endsWith('/engine-status')) return response({ state: 'ready', ready: true });
    return response({});
  };
  initGlobalSettings(dom);
  await dom.gBtnClearCache.click();
  await settle();
  assert.equal(confirmAsked, true, 'Confirmation dialog prompted');
  assert.equal(clearEndpointCalled, true, 'Clear endpoint POST issued');
  assert.ok(toasts.some(msg => msg.includes('删除 42 个文件')), 'Success toast reported freed space');
});

test('initEngineDirectory: dispose cleans up input and button listeners', async () => {
  const dom = {
    gSovitsDirectory: element('input', ''),
    gSovitsDirectoryStatus: element('span'),
    gBrowseSovitsDirectory: element('button'),
    gSaveSovitsDirectory: element('button'),
  };
  let notifications = 0;
  const controller = initEngineDirectory(dom, () => { notifications++; });
  dom.gSovitsDirectory.value = '   ';
  await dom.gSaveSovitsDirectory.click();
  assert.equal(notifications, 1, 'Empty directory notified before dispose');
  controller.dispose();
  notifications = 0;
  await dom.gSaveSovitsDirectory.click();
  assert.equal(notifications, 0, 'No notification after dispose');
});

test('Config load scope: retired config GET does not overwrite newer coordinator view', async t => {
  fixture(t);
  const replies = [];
  globalThis.fetch = async url => (url === '/api/config' ? new Promise(resolve => replies.push(resolve)) : response({}));
  const oldDom = createDom();
  initGlobalSettings(oldDom);
  const first = loadGlobalConfig();
  await settle();
  const newDom = createDom();
  initGlobalSettings(newDom);
  const second = loadGlobalConfig();
  await settle();
  assert.equal(replies.length, 2, 'Both config GETs started');

  replies[1](response({ settings: { gpt_sovits_url: 'http://new.synthetic.invalid' } }));
  await second;
  await settle();
  replies[0](response({ settings: { gpt_sovits_url: 'http://old.synthetic.invalid' } }));
  await first;
  await settle();
  assert.equal(newDom.gParamSovitsUrl.value, 'http://new.synthetic.invalid', 'Retired GET must not overwrite current coordinator view');
});

test('Engine abort handling: aborting during progress cancels readiness wait immediately with AbortError', async () => {
  globalThis.fetch = async () => response({ state: 'ready', ready: true, message: 'synthetic' });
  const controller = new AbortController();
  await assert.rejects(
    waitForEngine({ signal: controller.signal, onProgress: () => controller.abort() }),
    { name: 'AbortError' },
    'Aborting in progress must reject with AbortError rather than resolving ready',
  );
  const abortedController = new AbortController();
  abortedController.abort();
  await assert.rejects(waitForEngine({ signal: abortedController.signal }), { name: 'AbortError' }, 'Pre-aborted signal rejects immediately');
});

test('Same-controls Engine & Directory busy disposal/reinit: synchronous release leaves controls usable; old completion preserves new pending operation busy state', async t => {
  fixture(t);
  const dom = createDom();

  // Engine restart: a late old completion must not unlock the new pending restart.
  {
    const oldHold = hangOn('/api/system/restart_sovits', 'POST', { ready: true, state: 'ready' });
    const oldEngine = createEngineSettingsController(dom);
    const oldRestart = oldEngine.handleRestartSovits('cpu');
    await settle();
    assert.equal(dom.gBtnRestartSovits.disabled, true);
    assert.equal(dom.gBtnTogglePrecision.disabled, true);

    oldEngine.dispose();
    assert.equal(dom.gBtnRestartSovits.disabled, false, 'Disposal releases restart button');
    assert.equal(dom.gBtnTogglePrecision.disabled, false, 'Disposal releases toggle precision button');
    assert.ok(dom.gBtnRestartSovits.innerHTML.includes('重启 SoVITS 引擎'), 'Disposal resets restart button label');

    const newEngine = createEngineSettingsController(dom);
    const newHold = hangOn('/api/system/restart_sovits', 'POST', { ready: true, state: 'ready' });
    const newRestart = newEngine.handleRestartSovits('fp16');
    await settle();
    assert.equal(dom.gBtnRestartSovits.disabled, true);

    oldHold.release(response({ message: 'old restart ack' }));
    await oldRestart;
    await settle();
    assert.equal(dom.gBtnRestartSovits.disabled, true, 'New restart remains busy after old drains');

    newHold.release(response({ message: 'new restart ack' }));
    await newRestart;
    await settle();
    assert.equal(dom.gBtnRestartSovits.disabled, false);
    newEngine.dispose();
  }

  globalThis.confirm = () => true;
  dom.gSovitsDirectory.value = 'D:/GPT-SoVITS';
  const engine = () => createEngineSettingsController(dom);
  const directory = () => initEngineDirectory(dom, () => {});
  for (const { name, url, method, button, make, run, reply } of [
    { name: 'cache clear', url: '/api/cache/clear', method: 'POST', button: 'gBtnClearCache', make: engine, run: c => c.handleClearCache(), reply: { deleted_files: 0, freed_mb: 0 } },
    { name: 'browse', url: '/api/voice/browse-file', method: 'POST', button: 'gBrowseSovitsDirectory', make: directory, run: c => c.browse(), reply: { selected_path: null } },
    { name: 'save', url: '/api/system/sovits-directory', method: 'PUT', button: 'gSaveSovitsDirectory', make: directory, run: c => c.save(), reply: { directory: 'D:/GPT-SoVITS' } },
  ]) {
    const hold = hangOn(url, method);
    const old = make();
    const pending = run(old);
    await settle();
    assert.equal(dom[button].disabled, true, `${name} busy`);
    old.dispose();
    assert.equal(dom[button].disabled, false, `Disposal releases ${name} button`);
    const fresh = make();
    hold.release(response(reply));
    await pending;
    await settle();
    assert.equal(dom[button].disabled, false, `${name} button remains idle after old settles`);
    fresh.dispose();
  }
});

test('Global config header shows missing API key state for unconfigured cloud provider', async t => {
  const prev = { document: globalThis.document, window: globalThis.window, fetch: globalThis.fetch, localStorage: globalThis.localStorage };
  t.after(() => Object.assign(globalThis, prev));
  const ids = Object.fromEntries(['gConfigError', 'gDiagBackend', 'gDiagBackendDot', 'gDiagModel', 'gDiagModelDot',
    'gDiagVoice', 'gDiagVoiceDot'].map(id => [id, element(id === 'gConfigError' ? 'div' : 'span')]));
  globalThis.document = { getElementById: id => ids[id] || null, createElement: tag => element(tag) };
  globalThis.window = { confirm: () => true, addEventListener() {}, removeEventListener() {} };
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
  const dom = {
    gParamSovitsUrl: element('input'),
    gPrecision: element('select'),
    gAudioRetention: element('input'),
    gDashRetentionVal: element('span'),
  };
  initGlobalSettings(dom, { getVoiceProfiles: () => [], getActiveProfileId: () => null });

  // A local custom provider without an API key is still ready.
  for (const [provider, text, ok] of [
    [{ id: 'gemini', name: 'Google Gemini', chat_model: 'gemini-3.8-flash', api_key: '' }, 'Google Gemini · 未填写 API Key', false],
    [{ id: 'custom', name: '本地 Ollama', chat_model: 'qwen2.5', api_key: '' }, '本地 Ollama · qwen2.5', true],
  ]) {
    globalThis.fetch = async url => (String(url).includes('/api/config')
      ? response({
        status: 'ok',
        settings: { gpt_sovits_url: 'http://127.0.0.1:9880', inference_precision: 'auto', audio_retention_minutes: 30 },
        active_provider: provider,
      })
      : response({}));
    await loadGlobalConfig();
    assert.equal(ids.gDiagModel.textContent, text);
    assert.equal(ids.gDiagModelDot.classList.contains('ok'), ok);
  }
});
