import assert from 'node:assert/strict';
import test from 'node:test';
import { providerSettingsForm } from './helpers/js_a_cases.mjs';

async function shown(t, model, models) {
  const { dom } = await providerSettingsForm(t, {
    fetch: async (url) => ({ ok: true, status: 200, json: async () => (url === '/api/providers/test'
      ? { success: true, latency_ms: 52, models } : { providers: [], presets: [] }) }),
    fields: { gProvider: 'select', gBaseUrl: 'input', gChatModel: 'input', gApiKey: 'input', gProviderTest: 'button',
      gProviderTestResult: 'div', gTestResultTitle: 'div', gTestResultLatency: 'div', gTestResultBody: 'div' },
    before: (dom) => {
      dom.gProvider.value = 'openai';
      dom.gBaseUrl.value = 'https://api.example.test/v1';
      dom.gChatModel.value = model;
    },
  });
  dom.gProviderTest.click();
  await new Promise((resolve) => setImmediate(resolve));
  return { title: dom.gTestResultTitle.textContent, body: dom.gTestResultBody.textContent };
}

const listedAs = name => [`模型名称应写成「${name}」`,
  `地址和密钥可用，但列表里的写法是「${name}」（大小写和前缀都要一致），请照这个写法修改后再保存。`];

// Each case: test name, typed model, listed models, then the expected result title and body.
const expectView = cases => {
  for (const [name, model, models, title, body] of cases) {
    test(name, async (t) => assert.deepEqual(await shown(t, model, models), { title, body }));
  }
};

expectView([
  ['model missing from a non-empty list is not reported ready', 'no-such-model', ['standin', 'alpha', 'beta', 'gamma'],
    '模型列表里没有「no-such-model」', '地址和密钥可用，但对方返回的模型列表里没有这个名字，聊天时可能失败。列表里有：standin、alpha、beta…'],
  ['typed name with an empty model list is not called ready', 'no-such-model', [],
    '地址和密钥可用', '对方没有返回模型列表，还不能确认「no-such-model」这个名字。'],
]);

test('listed or blank model name stays successful without an unchecked ready claim', async (t) => {
  assert.deepEqual(await shown(t, 'standin', ['models/standin']),
    { title: '连通性测试通过', body: '已成功连接至目标端点，模型 standin 就绪。 (发现 1 个可用模型)' });
  assert.deepEqual(await shown(t, '', ['standin']), { title: '连通性测试通过', body: '已成功连接至目标端点。 (发现 1 个可用模型)' });
});

expectView([
  ['exact model name match is reported ready', 'deepseek-ai/DeepSeek-V3', ['deepseek-ai/DeepSeek-V3'],
    '连通性测试通过', '已成功连接至目标端点，模型 deepseek-ai/DeepSeek-V3 就绪。 (发现 1 个可用模型)'],
  ['case-mismatched model name suggests exact listed casing instead of ready', 'DEEPSEEK-FLASH', ['deepseek-flash'],
    ...listedAs('deepseek-flash')],
  ['model name missing vendor prefix suggests full prefixed name instead of ready', 'DeepSeek-V3', ['deepseek-ai/DeepSeek-V3'],
    ...listedAs('deepseek-ai/DeepSeek-V3')],
]);

test('a bare Ollama name passes when the list has its :latest tag', async (t) => {
  const view = await shown(t, 'qwen3', ['llama3.2:latest', 'qwen3:latest']);
  assert.equal(view.title, '连通性测试通过');
  assert.match(view.body, /模型 qwen3 就绪/);
});

test('a name in the wrong case is shown the spelling that passes', async (t) => {
  assert.equal((await shown(t, 'Qwen3', ['qwen3:latest'])).title, '模型名称应写成「qwen3:latest」');
  assert.equal((await shown(t, 'Gemini-3.8-Flash', ['models/gemini-3.8-flash'])).title, '模型名称应写成「gemini-3.8-flash」');
});

test('a model name pasted with a zero-width space is checked without it', async (t) => {
  const view = await shown(t, 'deepseek-flash\u200b', ['deepseek-flash']);
  assert.equal(view.title, '连通性测试通过');
  assert.match(view.body, /模型 deepseek-flash 就绪/);
});
