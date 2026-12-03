import assert from 'node:assert/strict';
import test from 'node:test';

import { fakeDocument } from './helpers/adv_dom.mjs';

globalThis.document = fakeDocument();
const { BUILTIN_PRESETS } = await import('../frontend/src/settings.js');

test('an address and model name pasted with zero-width characters are sent without them', async t => {
  const { initGlobalSettings, loadProviders, handleActivateProvider, handleProviderTest } =
    await import('../frontend/src/controllers/global_settings.js');
  const d = fakeDocument();
  globalThis.document = d;
  const dom = Object.fromEntries(['gProvider', 'gReasoningEffort', 'gProviderActivate', 'gProviderTest',
    'gProviderTestResult', 'gBaseUrl', 'gChatModel', 'gApiKey']
    .map(key => [key, d.createElement('input')]));
  const previousFetch = globalThis.fetch;
  t.after(() => { globalThis.fetch = previousFetch; });
  let providers = [], saved, tested;
  const response = data => ({ ok: true, status: 200, json: async () => data });
  globalThis.fetch = async (url, options = {}) => {
    if (url === '/api/providers/test') {
      tested = JSON.parse(options.body);
      return response({ success: true, latency_ms: 40, models: ['deepseek-flash'] });
    }
    if (url.endsWith('/activate')) return response({ active_provider: providers[0] });
    if (options.method === 'POST') {
      saved = JSON.parse(options.body); providers = [{ ...saved, api_key: '****' }];
      return response({ provider: saved });
    }
    return response({ providers, presets: BUILTIN_PRESETS });
  };
  initGlobalSettings(dom);
  dom.gProvider.value = 'deepseek';
  await loadProviders();
  dom.gBaseUrl.value = '\u200bhttps://api.deepseek.com/v1\u200b';
  dom.gChatModel.value = 'deepseek-flash\u200b';
  dom.gApiKey.value = 'sk-abcdefghijklmnop';

  await handleProviderTest();
  assert.equal(tested.api_base_url, 'https://api.deepseek.com/v1');
  assert.equal(tested.chat_model, 'deepseek-flash');

  await handleActivateProvider();
  assert.equal(saved.api_base_url, 'https://api.deepseek.com/v1');
  assert.equal(saved.chat_model, 'deepseek-flash');
});
