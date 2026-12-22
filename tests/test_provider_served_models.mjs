import assert from 'node:assert/strict';
import test from 'node:test';
import { BUILTIN_PRESETS, chatModelsIn } from '../frontend/src/settings.js';
import { providerSettingsForm } from './helpers/js_a_cases.mjs';

async function tested(t, { provider = 'custom', model, models }) {
  const { dom } = await providerSettingsForm(t, {
    fetch: async (url) => ({ ok: true, status: 200, json: async () => (url === '/api/providers/test'
      ? { success: true, latency_ms: 5, models } : { providers: [], presets: [] }) }),
    fields: { gProvider: 'select', gBaseUrl: 'input', gChatModel: 'input', gChatModelSelect: 'select', gApiKey: 'input',
      gProviderTest: 'button', gProviderTestResult: 'div', gTestResultTitle: 'div', gTestResultLatency: 'div', gTestResultBody: 'div' },
    before: (dom) => {
      dom.gProvider.value = provider;
      dom.gBaseUrl.value = 'https://models.example.test/v1';
      dom.gChatModel.value = model;
    },
  });
  dom.gProviderTest.click();
  await new Promise((resolve) => setImmediate(resolve));
  return dom;
}

const offered = (dom) => [...dom.gChatModelSelect.children].map((option) => option.value);

test('a tested local service offers the models it really has', async (t) => {
  const dom = await tested(t, { model: 'gemma3:latest', models: ['deepseek-r1:8b', 'qwen3:8b', 'nomic-embed-text:latest'] });
  assert.deepEqual(offered(dom), ['', 'deepseek-r1:8b', 'qwen3:8b', '__custom_model__']);
  assert.equal(dom.gChatModelSelect.value, '');
  assert.equal(dom.gChatModel.value, 'gemma3:latest', 'the typed name is left for the user to change');
  assert.match(dom.gTestResultBody.textContent, /请在「模型名称」的下拉框里选一个已有的模型，再点「保存并启用此模型」。$/);
  assert.doesNotMatch(dom.gTestResultBody.textContent, /。。/);
});

test('the model in use stays selected in the offered list', async (t) => {
  const dom = await tested(t, { model: 'qwen3', models: ['llama3.1:latest', 'qwen3:latest'] });
  assert.equal(dom.gChatModelSelect.value, 'qwen3:latest');
  assert.equal(dom.gTestResultTitle.textContent, '连通性测试通过');
  assert.doesNotMatch(dom.gTestResultBody.textContent, /下拉框/);
});

test('cloud services and services without a list keep our suggestions', async (t) => {
  const cloud = await tested(t, { provider: 'openai', model: 'x', models: ['a', 'b'] });
  assert.ok(!offered(cloud).includes('a'));
  const silent = await tested(t, { model: 'x', models: [] });
  assert.doesNotMatch(silent.gTestResultBody.textContent, /下拉框/);
});

test('models that cannot chat are left out', () => {
  assert.deepEqual(
    chatModelsIn(['bge-m3:latest', 'BAAI/bge-reranker-v2', 'mxbai-embed-large', 'whisper-1', 'kokoro/tts-1', 'gemma3:4b', ' gemma3:4b ', '', null]),
    ['gemma3:4b'],
  );
  assert.deepEqual(chatModelsIn(undefined), []);
});

test('the suggested local model answers without thinking first', () => {
  const custom = BUILTIN_PRESETS.find((preset) => preset.id === 'custom');
  assert.equal(custom.default_chat_model, 'gemma3:latest');
  assert.equal(custom.preset_models[0], custom.default_chat_model);
});

test('the one custom service is listed once', async (t) => {
  const listWith = async (providers) => {
    const { dom, controller } = await providerSettingsForm(t, {
      fetch: async () => ({ ok: true, status: 200, json: async () => ({ providers, presets: [] }) }),
      fields: { gProvider: 'select', gBaseUrl: 'input', gChatModel: 'input', gApiKey: 'input' },
    });
    await controller.loadProviders();
    return [...dom.gProvider.children].map((option) => option.value).filter((value) => value.includes('custom'));
  };
  assert.deepEqual(await listWith([{ id: 'custom', name: '我的 Ollama', chat_model: 'qwen3:8b', is_active: true }]), ['custom']);
  assert.deepEqual(await listWith([{ id: 'openai', name: 'OpenAI', chat_model: 'x', is_active: true }]), ['custom']);
});
