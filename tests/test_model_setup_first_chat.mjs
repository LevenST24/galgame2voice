import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createShioriChatStarter, BUILTIN_SHIORI_WORK } from '../frontend/src/adv/shiori_chat.js';
import { createTitleScreen } from '../frontend/src/adv/title.js';
import { fakeClock, fakeDocument, microtasks } from './helpers/adv_dom.mjs';
import { providerSettingsForm } from './helpers/js_a_cases.mjs';

const SHIORI = { id: 7, name: '澄川 栞', work: BUILTIN_SHIORI_WORK, isBuiltin: true, textOnly: true };
const PRESETS = [
  { id: 'deepseek', name: 'DeepSeek', requires_api_key: true, default_base_url: 'https://api.deepseek.com', default_chat_model: 'deepseek-flash', preset_models: ['deepseek-flash'] },
  { id: 'custom', name: '自定义', requires_api_key: false, default_base_url: 'http://127.0.0.1:11434/v1', default_chat_model: 'qwen3' },
];

/** A settings form whose service answers the connectivity test with `answer`. */
async function setup(t, answer) {
  let stored = [];
  const tests = [];
  let ready = 0;
  const h = await providerSettingsForm(t, {
    toastRoot: true,
    options: { onModelReady: () => { ready += 1; } },
    fetch: async (url, init = {}) => {
      const reply = (body) => ({ ok: true, status: 200, json: async () => body });
      if (url === '/api/providers/test') { tests.push(JSON.parse(init.body)); return reply(answer); }
      if (init.method === 'POST') {
        stored = [{ ...JSON.parse(init.body), api_key: 'sk-****1234' }];
        return reply({ status: 'success', provider: stored[0] });
      }
      return reply({ providers: stored, presets: PRESETS });
    },
    fields: { gProvider: 'select', gBaseUrl: 'input', gChatModel: 'input', gChatModelSelect: 'select', gReasoningEffort: 'input',
      gProviderDesc: 'div', gApiKey: 'input', gProviderTest: 'button', gProviderActivate: 'button', gProviderTestResult: 'div',
      gTestResultTitle: 'div', gTestResultLatency: 'div', gTestResultBody: 'div', gProviderAdvanced: 'details' },
  });
  await h.controller.loadProviders();
  h.dom.gProvider.value = 'deepseek';
  h.controller.onProviderChange();
  h.dom.gApiKey.value = 'sk-real-key';
  return { ...h, tests, ready: () => ready };
}

test('a listed service folds everything but its key; a custom endpoint shows the address and model', async (t) => {
  const { dom, controller } = await setup(t, {});
  assert.equal(Boolean(dom.gProviderAdvanced.open), false);
  dom.gProvider.value = '__custom__';
  controller.onProviderChange();
  assert.equal(dom.gProviderAdvanced.open, true);
});

test('saving tests the stored settings and reports a working model', async (t) => {
  const h = await setup(t, { success: true, latency_ms: 12, models: ['deepseek-flash'] });
  assert.equal(await h.controller.handleActivateProvider(), true);
  assert.equal(h.tests.length, 1);
  assert.equal(h.tests[0].api_key, undefined, 'the saved key is tested, not a copy of the field');
  assert.equal(h.controller.getActiveProviderCheck(), 'ok');
  assert.equal(h.ready(), 1);
});

test('saving a wrong key says so at once and does not go on', async (t) => {
  const h = await setup(t, { success: false, status_code: 401, diagnostic_code: 'AUTH_FAILED', error_title: '密钥无效', diagnostic: '请重新复制密钥。' });
  assert.equal(await h.controller.handleActivateProvider(), true, 'the settings are saved');
  assert.equal(h.dom.gTestResultTitle.textContent, '密钥无效');
  assert.equal(h.controller.getActiveProviderCheck(), 'failed');
  assert.equal(h.ready(), 0);
  assert.equal(Boolean(h.dom.gProviderAdvanced.open), false, 'the key field is already in view');
});

test('a service without a model list still counts as connected after saving', async (t) => {
  const h = await setup(t, { success: true, latency_ms: 12, models: [] });
  await h.controller.handleActivateProvider();
  assert.equal(h.controller.getActiveProviderCheck(), null, 'chatting must not be blocked as a failed connection');
  assert.equal(h.ready(), 1);
});

test('a model name missing from the list opens the folded fields without blocking the chat', async (t) => {
  const h = await setup(t, { success: true, latency_ms: 12, models: ['other'] });
  await h.controller.handleActivateProvider();
  assert.equal(h.dom.gProviderAdvanced.open, true);
  assert.equal(h.controller.getActiveProviderCheck(), null);
  assert.equal(h.ready(), 0);
});

function starter() {
  const log = [];
  const model = { state: 'error' };
  const chat = createShioriChatStarter({
    getModelStatus: () => model, haveProvidersLoaded: () => true, getVoiceProfiles: () => [SHIORI],
    startNew: (selection) => { log.push(['start', selection.voiceProfileId]); return { id: 's1' }; },
    openModelSettings: () => log.push(['settings']), closeSettings: () => log.push(['close']), showToast: () => {},
  });
  return { chat, log, model };
}

test('the chat asked for before the model was set up opens once the model works', async () => {
  const { chat, log, model } = starter();
  await chat({ onEnterChat: () => log.push(['enter']) });
  model.state = 'ok';
  await chat.resume();
  assert.deepEqual(log, [['settings'], ['close'], ['enter'], ['start', 7]]);
  assert.equal(await chat.resume(), null, 'a later save in settings opens nothing');
});

test('leaving settings drops the waiting chat', async () => {
  const { chat, log, model } = starter();
  await chat();
  chat.cancel();
  model.state = 'ok';
  await chat.resume();
  assert.deepEqual(log, [['settings']]);
});

for (const [name, characters, expected] of [
  ['with only the built-in character, 「开始聊天」 opens a chat with her', [SHIORI], 1],
  ['with an installed character, 「开始聊天」 enters the current chat', [SHIORI, { id: 9, name: '角色甲' }], 0],
]) {
  test(name, async (t) => {
    const doc = fakeDocument();
    globalThis.document = doc;
    const overlay = doc.body.appendChild(doc.createElement('div'));
    const calls = [];
    const screen = createTitleScreen(overlay, {
      documentObj: doc, clock: fakeClock(),
      actions: {
        listSessions: () => [{ id: 's1', title: '新对话', settings: { voiceProfileId: null }, updatedAt: Date.now() }],
        getActiveId: () => 's1', listCharacters: () => characters,
        getStatus: async () => ({ modelLoaded: true, hasModel: true, model: { state: 'ok', label: 'DeepSeek' },
          engine: { state: 'unavailable', message: '' } }),
        chatWithShiori: (opts) => calls.push(opts), loadSession: () => {}, continueLatest: () => {},
      },
    });
    t.after(() => { screen.destroy(); delete globalThis.document; });
    screen.open();
    await microtasks();
    const start = overlay.querySelector('.home-continue');
    assert.ok(start, 'the model is ready, so the chat can start');
    start.click();
    assert.equal(calls.length, expected);
  });
}
