// 设置中心 → 对话模型: choosing a service, its key, saving, and the connection test.
import assert from 'node:assert/strict';
import test from 'node:test';
import * as settings from '../frontend/src/controllers/global_settings.js';
import { flush, offline, OPENAI, refuse, reply, settingsPage } from './helpers/settings_page.mjs';

const SAVE = 'POST /api/providers';
const TEST = 'POST /api/providers/test';
const LIST = 'GET /api/providers';
const READ = 'GET /api/providers/openai';
const ACTIVATE = 'POST /api/providers/openai/activate';
const hidden = el => el.classList.contains('hidden');
const labels = dom => dom.gProvider.children.map(option => option.textContent);
const activeModel = () => settings.getCurrentActiveProvider()?.chat_model;
const choose = (p, id) => p.edit('gProvider', id);
const muteErrors = t => t.mock.method(console, 'error', () => {});

test('the list starts with the service in use and shows only a masked key', async t => {
  const deepseek = { id: 'deepseek', name: 'DeepSeek', api_key: '', api_base_url: 'https://api.deepseek.com' };
  const relay = { id: 'relay', name: '中转', chat_model: 'm' };
  const { dom, ...p } = await settingsPage(t, { providers: [deepseek, OPENAI, relay] });
  assert.equal(labels(dom)[0], 'OpenAI · gpt-test（当前生效）');
  assert.ok(labels(dom).includes('中转 · m'), 'a stored service without a preset stays listed');
  assert.equal(labels(dom).filter(label => label.includes('Ollama')).length, 1);
  assert.ok(labels(dom).findIndex(l => l.includes('Kimi')) < labels(dom).findIndex(l => l.includes('Ollama')));
  assert.equal(dom.gApiKey.value, '');
  assert.match(dom.gApiKey.placeholder, /sk-\*\*\*\*1234/);
  assert.equal(dom.gProviderActiveBadge.textContent, '当前生效');
  assert.equal(dom.gProviderAdvanced.open, false, 'a listed service only needs its key');
  assert.equal(hidden(dom.gBtnClearKey), false);

  await choose(p, 'deepseek');
  assert.equal(dom.gProviderActiveBadge.textContent, '未启用');
  assert.match(dom.gKeyStatusText.textContent, /未配置 API Key/);
  assert.equal(hidden(dom.gBtnClearKey), true);
  const [link] = dom.gApiKeyTip.children;
  assert.equal(link.href, 'https://platform.deepseek.com/api_keys');
  assert.equal(link.rel, 'noopener noreferrer');

  await choose(p, 'gemini');
  assert.equal(dom.gReasoningEffort.value, 'low', 'a new Gemini starts with low effort');
  await choose(p, 'custom');
  assert.equal(dom.gBaseUrl.value, 'http://127.0.0.1:11434/v1');
  assert.equal(dom.gProviderAdvanced.open, true, 'a local service needs its address and model');
  assert.equal(hidden(dom.gCustomNameField), false);
  assert.match(dom.gKeyStatusText.textContent, /免密/);

  await choose(p, 'relay');
  p.type('gApiKey', 'sk-relay');
  await p.click('gProviderActivate');
  assert.equal(p.server.sent(SAVE)[0].name, '中转');

  dom.gBtnToggleKeyVisibility.click();
  assert.deepEqual([dom.gApiKey.type, dom.gBtnToggleKeyText.textContent], ['text', '隐藏']);
  dom.gBtnToggleKeyVisibility.click();
  assert.deepEqual([dom.gApiKey.type, dom.gBtnToggleKeyText.textContent], ['password', '显示']);
});

test('a service in use without a usable key is marked, and an unreadable key explains why', async t => {
  const { dom, server, ...p } = await settingsPage(t, { providers: [{ ...OPENAI, api_key: '' }] });
  assert.equal(dom.gProviderActiveBadge.textContent, '未填密钥');
  assert.match(labels(dom)[0], /未填密钥/);
  assert.match(dom.gDiagModel.textContent, /未填写 API Key/);
  for (const id of ['openai', 'custom']) {
    server.providers = [{ ...OPENAI, id, api_key: '', api_key_unreadable: true }];
    await p.open();
    assert.match(dom.gApiKeyTip.textContent, /按 Windows 账户加密保存/);
    assert.equal(dom.gApiKeyTip.textContent.includes('可点「清除」'), id === 'custom', 'a local service needs none');
    assert.match(dom.gKeyStatusText.textContent, /无法读取/);
    assert.match(dom.gDiagModel.textContent, /需重填 API Key/);
    assert.equal(dom.gDiagModelDot.classList.contains('ok'), false);
    assert.equal(hidden(dom.gBtnClearKey), false);
  }
});

test('a first start has no service yet; choosing one and typing a key is enough', async t => {
  const { dom, server, ...p } = await settingsPage(t, { providers: [] });
  assert.equal(dom.gDiagModel.textContent, '未配置');
  assert.equal(settings.getCurrentActiveProvider(), null);
  await choose(p, 'deepseek');
  p.type('gApiKey', 'sk-first');
  await p.click('gProviderActivate');
  assert.deepEqual(server.sent(SAVE), [{ id: 'deepseek', name: 'DeepSeek', api_base_url: 'https://api.deepseek.com',
    chat_model: 'deepseek-flash', reasoning_effort: 'none', is_active: true, api_key: 'sk-first' }]);
  assert.equal(labels(dom)[0], 'DeepSeek · deepseek-flash（当前生效）');
});

test('saving sends the edited fields once, never the masked key, and tests what was saved', async t => {
  let ready = 0;
  let badge = 0;
  const callbacks = { onModelReady: () => { ready += 1; }, updateBadge: () => { badge += 1; } };
  const { dom, server, ...p } = await settingsPage(t, { callbacks });
  p.type('gApiKey', 'sk-****1234');
  p.type('gBaseUrl', '\u200bhttps://relay.test/v1\ufeff ');
  await p.edit('gChatModelSelect', 'gpt-6-luna');
  assert.equal(dom.gChatModel.value, 'gpt-6-luna', 'the suggestion fills the model name');
  await p.edit('gReasoningEffort', 'high');
  server.test.models = ['gpt-6-luna'];
  badge = 0;
  await p.click('gProviderActivate');
  assert.deepEqual(server.sent(SAVE), [{ id: 'openai', name: 'OpenAI', api_base_url: 'https://relay.test/v1',
    chat_model: 'gpt-6-luna', reasoning_effort: 'high', is_active: true }]);
  assert.equal(server.sent(TEST).length, 1);
  assert.equal(server.calls.some(call => call.key === ACTIVATE), false, 'the save already activated it');
  assert.ok(p.toasts()[0].startsWith('info: 已保存 OpenAI · gpt-6-luna'), p.toasts().join());
  assert.equal(ready, 1);
  assert.ok(badge > 0);
  assert.equal(settings.getActiveProviderCheck(), 'ok');

  p.type('gApiKey', 'sk-new-key');
  await p.click('gProviderActivate');
  assert.equal(server.sent(SAVE)[1].api_key, 'sk-new-key');
  assert.equal(server.sent(TEST)[1].api_key, undefined, 'the stored key is tested, not a copy of the field');
  assert.equal(dom.gApiKey.value, '');

  dom.gBtnResetBaseUrl.click();
  await p.edit('gReasoningEffort', '');
  await p.click('gProviderActivate');
  assert.equal(server.sent(SAVE)[2].api_base_url, 'https://api.openai.com/v1');
  assert.equal(server.sent(SAVE)[2].reasoning_effort, null);

  await choose(p, 'custom');
  p.type('gBaseUrl', 'https://models.test/v1');
  p.type('gCustomName', '我的服务');
  await p.click('gProviderActivate');
  assert.equal(server.sent(SAVE)[3].name, '我的服务');
  assert.equal(settings.getCurrentActiveProvider().id, 'custom');
});

for (const [name, answer, expected, toast] of [
  ['a wrong key is reported at once', { success: false, status_code: 401, error_title: '密钥无效', diagnostic: '请重填' },
    ['failed', 0, false, '密钥无效'], /error: 设置已保存，但还不能聊天/],
  ['a wrong address opens the folded fields', { success: false, status_code: 404, error_title: '地址不对' },
    ['failed', 0, true, '地址不对'], /error: 设置已保存，但还不能聊天/],
  ['a service without a model list still counts as connected', { success: true, models: [] },
    [null, 1, true, '地址和密钥可用'], /info: 已连上模型服务，但它没有提供模型列表/],
  ['a model name missing from the list does not block the chat', { success: true, models: ['other'] },
    [null, 0, true, '模型列表里没有「gpt-test」'], /error: 设置已保存，但还不能聊天/],
]) {
  test(`after saving, ${name}`, async t => {
    let ready = 0;
    const callbacks = { onModelReady: () => { ready += 1; } };
    const { dom, server, ...p } = await settingsPage(t, { test: answer, callbacks });
    await p.click('gProviderActivate');
    assert.equal(server.sent(SAVE).length, 1);
    const title = dom.gTestResultTitle.textContent;
    assert.deepEqual([settings.getActiveProviderCheck(), ready, dom.gProviderAdvanced.open, title], expected);
    assert.match(p.toasts().at(-1), toast);
  });
}

test('a save that cannot work is stopped before it is sent', async t => {
  muteErrors(t);
  const { dom, ...p } = await settingsPage(t);
  for (const [field, value, message] of [['gBaseUrl', ' ', /请填写接口地址/], ['gChatModel', '', /请填写或选择模型名称/]]) {
    await choose(p, 'openai');
    p.type(field, value);
    dom.gProviderAdvanced.open = false;
    p.forget();
    await p.click('gProviderActivate');
    assert.match(p.toasts()[0], message);
    assert.equal(dom.gProviderAdvanced.open, true);
  }
  await choose(p, 'deepseek');
  await p.click('gProviderActivate');
  assert.match(p.toasts().at(-1), /请先输入 DeepSeek 的 API Key/);
  assert.equal(p.doc.activeElement, dom.gApiKey);
  assert.equal(p.server.sent(SAVE).length, 0);
  assert.deepEqual(p.disabled('gProviderActivate', 'gTgSave'), [false, false]);
});

test('a refused save keeps the typed key so it can be sent again', async t => {
  muteErrors(t);
  const { dom, server, ...p } = await settingsPage(t);
  dom.gProviderActivate.innerHTML = '保存并启用';
  p.type('gApiKey', 'sk-retry');
  const answer = server.hold(SAVE);
  await p.click('gProviderActivate');
  assert.match(dom.gProviderActivate.innerHTML, /保存并启用中/);
  assert.deepEqual(p.disabled('gProviderActivate', 'gTgSave'), [true, true]);
  assert.equal(await settings.handleActivateProvider(), false, 'one save at a time');
  await answer(refuse('服务拒绝保存，请检查配置'));
  assert.match(p.toasts()[0], /error: 模型设置未保存或启用失败：服务拒绝保存/);
  assert.deepEqual([dom.gProviderActivate.innerHTML, dom.gApiKey.value], ['保存并启用', 'sk-retry']);
  await p.click('gProviderActivate');
  assert.deepEqual(server.sent(SAVE).map(body => body.api_key), ['sk-retry', 'sk-retry']);
});

test('a lost save answer is checked by reading, never by saving again', async t => {
  muteErrors(t);
  const { server, ...p } = await settingsPage(t);
  server.on[SAVE] = (_body, next) => { next(); return offline(); };
  server.on[READ] = () => ({ provider: server.providers.at(-1) });
  p.type('gChatModel', 'saved-before-disconnect');
  await p.click('gProviderActivate');
  assert.equal(activeModel(), 'saved-before-disconnect');
  assert.match(p.toasts()[0], /已保存/);
  assert.deepEqual([server.sent(SAVE).length, server.sent(ACTIVATE).length], [1, 0]);

  for (const [name, row, key] of [
    ['another model is stored', { chat_model: 'older' }, ''], ['another address is stored', { api_base_url: 'x' }, ''],
    ['it is not the one in use', { is_active: false }, ''], ['a masked key cannot prove the new key', {}, 'sk-unknown'],
  ]) {
    server.on[READ] = () => ({ provider: { ...server.providers.at(-1), ...row } });
    p.forget();
    p.type('gApiKey', key);
    await p.click('gProviderActivate');
    assert.match(p.toasts()[0], /保存结果尚未确认.*输入已保留/, name);
    assert.equal(p.dom.gApiKey.value, key, name);
    assert.equal(server.sent(SAVE).length, 1, name);
    assert.equal(server.sent(READ).length, key ? 0 : 1, name);
  }
});

for (const key of [SAVE, ACTIVATE, LIST]) {
  test(`edits made while waiting for ${key} stay as an unsaved draft`, async t => {
    const { dom, server, ...p } = await settingsPage(t);
    if (key === ACTIVATE) {
      server.on[SAVE] = (_body, next) => ({ provider: { ...next().provider, is_active: false } });
      server.on[ACTIVATE] = offline;
      server.on[READ] = () => ({ provider: server.providers.at(-1) });
    }
    p.type('gChatModel', 'submitted');
    const answer = server.hold(key);
    await p.click('gProviderActivate');
    dom.gApiKey.type = 'text';
    const draft = { gChatModel: 'newer', gApiKey: 'sk-new', gBaseUrl: 'https://new.test/v1', gReasoningEffort: 'high' };
    for (const [id, value] of Object.entries(draft)) p.type(id, value);
    await answer();
    for (const [id, value] of Object.entries(draft)) assert.equal(dom[id].value, value, id);
    assert.equal(dom.gApiKey.type, 'text');
    assert.match(p.toasts().at(-1), /success: 已成功保存并启用：OpenAI · submitted；当前修改尚未保存/);
    assert.equal(server.sent(TEST).length, 0, 'the draft is not tested as if it were saved');
    delete server.on[SAVE];
    await p.click('gProviderActivate');
    assert.equal(server.sent(SAVE).at(-1).chat_model, 'newer');
  });
}

test('refreshing keeps a draft; switching the service or closing the settings drops it', async t => {
  const { dom, server, ...p } = await settingsPage(t);
  const fields = () => [dom.gProvider.value, dom.gChatModel.value, dom.gApiKey.value];
  p.type('gApiKey', 'sk-draft');
  await settings.loadProviders();
  assert.equal(dom.gApiKey.value, 'sk-draft');
  await choose(p, 'gemini');
  await settings.loadProviders();
  assert.deepEqual(fields(), ['gemini', 'gemini-3.8-flash', '']);
  await choose(p, 'openai');
  p.type('gChatModel', 'draft-model');
  await choose(p, 'deepseek');
  dom.globalModal.querySelector('[data-close]').click();
  await p.open();
  assert.deepEqual(fields(), ['openai', 'gpt-test', '']);

  // Typing while the list is still loading counts as a draft as well.
  const list = server.hold(LIST);
  const loading = settings.loadProviders();
  p.type('gChatModel', 'typed-during-refresh');
  list();
  await loading;
  assert.equal(dom.gChatModel.value, 'typed-during-refresh');

  // A list read before a save must not undo that save when it arrives late.
  const old = server.hold(LIST, { stale: true });
  const late = settings.loadProviders();
  await p.click('gProviderActivate');
  old();
  await late;
  assert.deepEqual([activeModel(), dom.gChatModel.value], ['typed-during-refresh', 'typed-during-refresh']);
});

test('a list that cannot be read keeps the last one, or offers the built-in services', async t => {
  muteErrors(t);
  const { dom, server, ...p } = await settingsPage(t, { before: server => { server.on[LIST] = offline; } });
  assert.equal(p.toasts()[0], 'error: 模型服务列表加载失败：请检查网络后重试。');
  assert.equal(dom.gProvider.value, 'gemini');
  assert.deepEqual([settings.haveProvidersLoaded(), settings.hasProviderReadError()], [true, true]);
  delete server.on[LIST];
  await settings.ensureProvidersLoaded();
  assert.deepEqual([activeModel(), settings.hasProviderReadError()], ['gpt-test', false]);
  await settings.ensureProvidersLoaded();
  assert.equal(server.sent(LIST).length, 1, 'a list already read is not read again');
  server.on[LIST] = offline;
  await settings.loadProviders();
  assert.equal(activeModel(), 'gpt-test');
  assert.match(p.toasts().at(-1), /列表暂时无法刷新，当前输入已保留/);
});

test('the result box tells what the connection test found', async t => {
  const { dom, server, ...p } = await settingsPage(t);
  const box = () => p.text('gTestResultTitle', 'gTestResultLatency', 'gTestResultBody');
  p.type('gApiKey', 'sk-typed');
  const answer = server.hold(TEST);
  await p.click('gProviderTest');
  assert.equal(dom.gProviderTest.disabled, true);
  assert.match(dom.gProviderTest.innerHTML, /测试中/);
  await answer({ success: true, latency_ms: 44.6, models: ['gpt-test', 'b'] });
  assert.deepEqual(server.calls.map(call => [call.key, call.body.api_key]), [[TEST, 'sk-typed']], 'nothing is saved');
  assert.equal(dom.gProviderTestResult.className, 'test-result-box test-result-success');
  assert.deepEqual(box(), ['连通性测试通过', '耗时 45ms', '已成功连接至目标端点，模型 gpt-test 就绪。 (发现 2 个可用模型)']);
  assert.deepEqual(p.toasts(), ['success: 连通性测试成功（耗时 45 ms）']);
  assert.equal(dom.gProviderTest.disabled, false);

  for (const [reaction, title, body, toast] of [
    [() => ({ success: false, status_code: 401, error_title: '密钥无效（401）', diagnostic: '请前往控制台检查' }),
      '密钥无效（401）', /请前往控制台检查/, /连通性测试未通过: 密钥无效/],
    [() => reply({ error_title: '不能访问该地址', diagnostic: '请改用公网地址' }, 400),
      '不能访问该地址', /请改用公网地址/, /不能访问该地址/],
    [offline, '网络请求异常', /请求发送失败/, /测试请求异常/],
  ]) {
    server.on[TEST] = reaction;
    await p.click('gProviderTest');
    assert.match(dom.gProviderTestResult.className, /test-result-error/);
    assert.equal(box()[0], title);
    assert.match(box()[2], body);
    assert.match(p.toasts().at(-1), toast);
    assert.equal(dom.gProviderTest.disabled, false);
  }
});

for (const [name, act] of [
  ['another service is picked', p => choose(p, 'deepseek')],
  ['the model name is edited', p => p.type('gChatModel', 'other')],
  ['the key is edited', p => p.type('gApiKey', 'sk-other')],
  ['the settings are closed', p => p.close()],
]) {
  test(`a test result is dropped when ${name} before it arrives`, async t => {
    const { dom, server, ...p } = await settingsPage(t);
    const answer = server.hold(TEST);
    await p.click('gProviderTest');
    await act(p);
    assert.equal(dom.gProviderTest.disabled, false, 'a new test can start at once');
    await answer({ success: false, error: 'Incorrect API key' });
    assert.deepEqual([hidden(dom.gProviderTestResult), dom.gTestResultBody.textContent, p.toasts()], [true, '', []]);
  });
}

test('an older test cannot end or answer for a newer one', async t => {
  const { dom, server, ...p } = await settingsPage(t);
  const first = server.hold(TEST);
  await p.click('gProviderTest');
  p.type('gChatModel', 'model-2');
  const second = server.hold(TEST);
  await p.click('gProviderTest');
  await first({ success: false, error: 'model-1 failed' });
  assert.equal(dom.gProviderTest.disabled, true);
  await second({ success: true, latency_ms: 50, models: ['model-2'] });
  assert.match(dom.gTestResultBody.textContent, /model-2/);
  assert.equal(p.toasts().length, 1);
});

test('only a test of the saved model with its stored key says whether home may call it available', async t => {
  let badge = 0;
  const { server, ...p } = await settingsPage(t, { callbacks: { updateBadge: () => { badge += 1; } } });
  const check = () => settings.getActiveProviderCheck();
  assert.equal(check(), null);
  server.on[TEST] = offline;
  await p.click('gProviderTest');
  assert.equal(check(), 'failed');
  badge = 0;
  settings.noteActiveProviderReplied();
  assert.deepEqual([check(), badge], ['ok', 1], 'a real reply proves the model reachable');
  p.type('gApiKey', 'sk-draft');
  await p.click('gProviderTest');
  assert.equal(check(), 'ok', 'a typed key is not the stored one');
  p.type('gApiKey', '');
  const answer = server.hold(TEST);
  await p.click('gProviderTest');
  assert.equal(check(), 'checking');
  await p.close();
  assert.equal(check(), null);
  answer();
});

test('an own service offers the chat models it really has', async t => {
  const { dom, ...p } = await settingsPage(t);
  await choose(p, 'custom');
  p.type('gBaseUrl', 'https://models.test/v1');
  p.type('gChatModel', 'gemma3:latest');
  p.server.test.models = ['qwen3:latest', 'deepseek-r1:8b', 'nomic-embed-text:latest'];
  await p.click('gProviderTest');
  const offered = () => dom.gChatModelSelect.options.map(option => option.value);
  assert.deepEqual(offered(), ['', 'qwen3:latest', 'deepseek-r1:8b', '__custom_model__']);
  assert.equal(dom.gChatModel.value, 'gemma3:latest', 'the typed name is left for the player to change');
  assert.match(dom.gTestResultBody.textContent, /下拉框里选一个已有的模型/);
  p.type('gChatModel', 'qwen3');
  await p.click('gProviderTest');
  assert.equal(dom.gChatModelSelect.value, 'qwen3:latest');
  assert.equal(dom.gTestResultTitle.textContent, '连通性测试通过');
  await p.edit('gChatModelSelect', '__custom_model__');
  assert.equal(p.doc.activeElement, dom.gChatModel);
  await choose(p, 'openai');
  await p.click('gProviderTest');
  assert.ok(!offered().includes('qwen3:latest'), 'cloud services keep our suggestions');
});

test('a local address is not contacted until the player allows it', async t => {
  const { dom, server, ...p } = await settingsPage(t);
  await choose(p, 'custom');
  await p.click('gProviderTest');
  assert.equal(dom.gTestResultTitle.textContent, '尚未开启本机 / 局域网连接权限');
  assert.match(dom.gPrivateEndpointsStatus.textContent, /请先勾选/);
  assert.equal(p.doc.activeElement, dom.gAllowPrivateEndpoints);
  await p.click('gProviderActivate');
  assert.match(p.toasts().at(-1), /再保存启用/);
  for (const host of ['localhost:8000', 'ollama.local', '192.168.1.20', '10.0.0.8', '172.16.5.4', '100.64.1.2',
    '169.254.1.1', '0.0.0.0', '[::1]:11434', '[fe80::1]', '[fd00::1]', '[::ffff:127.0.0.1]']) {
    p.type('gBaseUrl', `http://${host}/v1`);
    await p.click('gProviderTest');
    assert.equal(hidden(dom.gProviderTestResult), false, host);
  }
  assert.equal(server.calls.length, 0);
  for (const host of ['172.32.0.1', '100.128.0.1', '999.1.1.1', '[::ffff:8.8.8.8]', 'models.test']) {
    server.calls.length = 0;
    p.type('gBaseUrl', `http://${host}/v1`);
    await p.click('gProviderTest');
    assert.equal(server.sent(TEST).length, 1, `${host} is public`);
  }
  p.type('gBaseUrl', 'http://127.0.0.1:11434/v1');
  await p.click('gProviderTest');
  dom.gAllowPrivateEndpoints.checked = true;
  await p.edit('gAllowPrivateEndpoints', '');
  assert.equal(hidden(dom.gProviderTestResult), true, 'the hint goes away');
  assert.equal(server.config.allow_private_llm_endpoints, true);
  server.calls.length = 0;
  await p.click('gProviderActivate');
  assert.deepEqual([server.sent(SAVE).length, server.sent(TEST).length], [1, 1]);

  for (const [id, hint] of [['openai', /重置为默认/], ['custom', /请先填写「接口地址」（例如/]]) {
    await choose(p, id);
    p.type('gBaseUrl', '  ');
    server.calls.length = 0;
    await p.click('gProviderTest');
    assert.equal(dom.gTestResultTitle.textContent, '请先填写接口地址');
    assert.match(dom.gTestResultBody.textContent, hint);
    assert.equal(p.doc.activeElement, dom.gBaseUrl);
    assert.equal(server.calls.length, 0);
  }
});

test('a stored key is deleted only after a yes, and the page follows', async t => {
  muteErrors(t);
  const others = ['custom', 'xai'].map(id => ({ ...OPENAI, id, is_active: false }));
  const { dom, server, ...p } = await settingsPage(t, { providers: [OPENAI, ...others] });
  const CLEAR = 'DELETE /api/providers/openai/api_key';
  const asked = [];
  let yes = false;
  globalThis.confirm = text => { asked.push(text); return yes; };
  await p.click('gBtnClearKey');
  assert.equal(server.calls.length, 0);
  assert.match(asked[0], /OpenAI.*当前生效的模型服务，清除后角色将无法回复/);
  yes = true;
  server.on[CLEAR] = () => refuse('数据库忙，请稍后重试', 503);
  await p.click('gBtnClearKey');
  assert.match(p.toasts().at(-1), /error: 密钥没有清除：数据库忙/);
  assert.equal(hidden(dom.gBtnClearKey), false);

  // A running test used the key that is going away.
  const answer = server.hold(TEST);
  await p.click('gProviderTest');
  const cleared = server.hold(CLEAR);
  await p.click('gBtnClearKey');
  assert.deepEqual(p.disabled('gProviderActivate', 'gTgSave', 'gBtnClearKey'), [true, true, true]);
  server.on[LIST] = offline;
  cleared({ status: 'success' });
  await answer({ success: true, models: ['gpt-test'] });
  assert.equal(hidden(dom.gBtnClearKey), true, 'even when the list cannot be read again');
  assert.match(dom.gKeyStatusText.textContent, /未配置/);
  assert.equal(settings.getCurrentActiveProvider().api_key, '');
  assert.equal(hidden(dom.gProviderTestResult), true);
  assert.deepEqual(p.disabled('gProviderActivate', 'gBtnClearKey'), [false, false]);
  yes = false;
  for (const [id, warning] of [['custom', /本地免密服务不受影响/], ['xai', /清除后需要重新填写才能使用它/]]) {
    await choose(p, id);
    await p.click('gBtnClearKey');
    assert.match(asked.at(-1), warning);
  }
});
