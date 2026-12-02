import assert from 'node:assert/strict';
import test from 'node:test';
import { fakeDocument } from './helpers/adv_dom.mjs';

const ok = data => ({ ok: true, status: 200, json: async () => data });
const DEEPSEEK = { id: 'deepseek', name: 'DeepSeek', api_base_url: 'https://api.deepseek.com/v1', chat_model: 'deepseek-chat' };

// A provider settings controller on a fresh fake document; restores document, fetch and confirm afterwards.
async function providerForm(t, { fetch, confirm, ids, tags = [], options = {} }) {
  const prev = [globalThis.document, globalThis.fetch, globalThis.confirm];
  const doc = fakeDocument();
  globalThis.document = doc;
  globalThis.confirm = confirm;
  globalThis.fetch = fetch;
  const { createProviderSettingsController } = await import('../frontend/src/controllers/provider_settings.js');
  const dom = Object.fromEntries(ids.map((key, index) => [key, doc.createElement(tags[index] || 'div')]));
  const controller = createProviderSettingsController(dom, options);
  t.after(() => { controller.dispose(); [globalThis.document, globalThis.fetch, globalThis.confirm] = prev; });
  await controller.loadProviders();
  dom.gProvider.value = 'deepseek';
  return { dom, controller };
}

test('a saved API key can be cleared from the provider form', async (t) => {
  let keySaved = true;
  const calls = [], questions = [];
  const { dom, controller } = await providerForm(t, {
    confirm: (text) => { questions.push(text); return true; },
    fetch: async (url, init = {}) => {
      calls.push(`${init.method || 'GET'} ${url}`);
      if (url === '/api/providers/deepseek/api_key' && init.method === 'DELETE') keySaved = false;
      return ok({ providers: [{ ...DEEPSEEK, api_key: keySaved ? 'sk-****3456' : '', is_active: true }], presets: [] });
    },
    ids: ['gProvider', 'gApiKey', 'gKeyStatusText', 'gBtnClearKey'], tags: ['select', 'input', 'span', 'button'],
  });
  controller.renderLoadedProvider(false);
  assert.equal(dom.gBtnClearKey.classList.contains('hidden'), false);
  assert.match(dom.gKeyStatusText.textContent, /已配置密钥/);
  dom.gBtnClearKey.click();
  for (let i = 0; i < 5; i += 1) await new Promise((resolve) => setImmediate(resolve));
  assert.ok(calls.includes('DELETE /api/providers/deepseek/api_key'));
  assert.match(questions[0], /DeepSeek/);
  assert.match(questions[0], /当前生效/);
  assert.equal(dom.gProvider.value, 'deepseek');
  assert.equal(dom.gBtnClearKey.classList.contains('hidden'), true);
  assert.match(dom.gKeyStatusText.textContent, /未配置/);
});

test('nothing is cleared when the question is declined', async (t) => {
  const calls = [];
  const { controller } = await providerForm(t, {
    confirm: () => false,
    fetch: async (url, init = {}) => {
      calls.push(`${init.method || 'GET'} ${url}`);
      return ok({ providers: [{ id: 'deepseek', name: 'DeepSeek', chat_model: 'deepseek-chat', api_key: 'sk-****3456', is_active: false }], presets: [] });
    },
    ids: ['gProvider', 'gBtnClearKey'], tags: ['select', 'button'],
  });
  await controller.clearStoredKey();
  assert.equal(calls.some((c) => c.startsWith('DELETE')), false);
});

test('clearing aborts in-flight test, locks saving, syncs UI if reload fails, and warns for optional custom key', async (t) => {
  let resolveTest, resolveDelete, busyUpdates = 0, configSaving = false, listFails = false;
  const questions = [];
  const { dom, controller } = await providerForm(t, {
    confirm: (text) => (questions.push(text), true),
    fetch: async (url, init = {}) => {
      if (url === '/api/providers/test') return new Promise((r) => { resolveTest = r; });
      if (init.method === 'DELETE') { await new Promise((r) => { resolveDelete = r; }); return ok({ status: 'cleared' }); }
      if (listFails) throw new TypeError('failed to fetch');
      return ok({ providers: [
        { ...DEEPSEEK, api_key: 'sk-****3456', is_active: true },
        { id: 'custom', name: '自定义模型', api_base_url: 'http://127.0.0.1:11434/v1', chat_model: 'llama3', api_key: 'sk-****9999', is_active: false },
      ], presets: [] });
    },
    ids: ['gProvider', 'gApiKey', 'gBaseUrl', 'gChatModel', 'gKeyStatusText', 'gBtnClearKey', 'gProviderTest', 'gProviderTestResult', 'gTestResultTitle'],
    options: { settingsVisible: () => true, isConfigSaving: () => configSaving, updateSaveButtons: () => { busyUpdates += 1; } },
  });
  controller.renderLoadedProvider(false);
  configSaving = true; await controller.clearStoredKey(); assert.equal(questions.length, 0);
  configSaving = false; listFails = true;
  const testRun = controller.handleProviderTest();
  const clearRun = controller.clearStoredKey();
  assert.deepEqual([controller.isProviderSaving(), busyUpdates], [true, 1]);
  resolveDelete(); await clearRun;
  assert.deepEqual([controller.isProviderSaving(), busyUpdates, dom.gBtnClearKey.classList.contains('hidden'), controller.getCurrentActiveProvider().api_key], [false, 2, true, '']);
  assert.match(dom.gKeyStatusText.textContent, /未配置/);
  resolveTest(ok({ success: true, latency_ms: 42, models: ['deepseek-chat'] }));
  await testRun;
  assert.deepEqual([dom.gProviderTestResult.classList.contains('hidden'), dom.gTestResultTitle.textContent], [true, '']);
  dom.gProvider.value = 'custom'; globalThis.confirm = (text) => (questions.push(text), false);
  await controller.clearStoredKey();
  assert.match(questions[1], /免密/); assert.doesNotMatch(questions[1], /无法回复|需要重新填写才能使用/);
});
