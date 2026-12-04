import assert from 'node:assert/strict';
import fs from 'node:fs';
import { test } from 'node:test';

import { providerSettingsForm } from './helpers/js_a_cases.mjs';

const contractPath = new URL('./contracts/provider_presets_v1.json', import.meta.url);
const contract = JSON.parse(fs.readFileSync(contractPath, 'utf8'));

const { BUILTIN_PRESETS } = await import('../frontend/src/settings.js');

test('provider_presets_v1 contract schema_version and non-empty preset list', () => {
  assert.equal(contract.schema_version, 'provider_presets_v1');
  assert.ok(Array.isArray(contract.presets) && contract.presets.length > 0);
});

test('BUILTIN_PRESETS matches provider_presets_v1 contract without drift', () => {
  const contractIds = contract.presets.map((p) => p.id);
  const builtinIds = BUILTIN_PRESETS.map((p) => p.id);

  assert.equal(new Set(contractIds).size, contractIds.length, 'contract preset ids must be unique');
  assert.equal(new Set(builtinIds).size, builtinIds.length, 'BUILTIN_PRESETS ids must be unique');
  assert.deepEqual([...builtinIds].sort(), [...contractIds].sort());
  const builtinById = new Map(BUILTIN_PRESETS.map((p) => [p.id, p]));
  for (const expected of contract.presets) {
    assert.deepEqual(builtinById.get(expected.id), expected, `preset "${expected.id}" drifted from backend contract`);
  }
});

test('ProviderSettingsController fallback presets populate identical defaults when /api/providers omits presets', async (t) => {
  const { dom, controller } = await providerSettingsForm(t, {
    toastRoot: true,
    fetch: async () => ({ ok: true, status: 200, json: async () => ({ providers: [], presets: [] }) }),
    fields: { gProvider: 'select', gBaseUrl: 'input', gChatModel: 'input', gChatModelSelect: 'select', gReasoningEffort: 'input',
      gProviderDesc: 'div', gApiKey: 'input', gProviderTest: 'button', gProviderActivate: 'button' },
  });
  await controller.loadProviders();
  for (const expected of contract.presets) {
    dom.gProvider.value = expected.id;
    controller.onProviderChange();
    assert.equal(dom.gBaseUrl.value, expected.default_base_url, expected.id);
    assert.equal(dom.gChatModel.value, expected.default_chat_model, expected.id);
    assert.equal(dom.gProviderDesc.textContent, expected.description, expected.id);
    assert.equal(dom.gReasoningEffort.value, expected.default_reasoning_effort || '', expected.id);
    const modelOptionValues = dom.gChatModelSelect.children.map((opt) => opt.value).filter((v) => v && v !== '__custom_model__');
    assert.deepEqual(modelOptionValues, expected.preset_models, expected.id);
  }
});
