import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { fakeDocument, fakeClock, Element, microtasks } from './helpers/adv_dom.mjs';
import {
  BUILTIN_SHIORI_BACKGROUND,
  BUILTIN_SHIORI_PACKAGE_ID,
  BUILTIN_SHIORI_WORK,
  buildDemoEndActions,
  createShioriChatStarter,
  formatCharacterOptionLabel,
  syncVoiceModeButton,
} from '../frontend/src/adv/shiori_chat.js';
import { startOfflineDemo } from '../frontend/src/adv/demo_runner.js';
import { createTitleScreen } from '../frontend/src/adv/title.js';
import { createBackgroundController } from '../frontend/src/adv/bg_controller.js';
import { createBacklog } from '../frontend/src/adv/backlog.js';
import { createBehaviorSettings } from '../frontend/src/controllers/behavior_settings.js';
import { initApp } from '../frontend/src/main.js';
import { state, getActive } from '../frontend/src/store.js';

const DEMO_SCRIPT = JSON.parse(
  readFileSync(new URL('../frontend/public/demo/script.json', import.meta.url), 'utf8'),
);

const SHIORI_PROFILE = {
  id: 7,
  name: '澄川 栞',
  work: BUILTIN_SHIORI_WORK,
  package_id: BUILTIN_SHIORI_PACKAGE_ID,
  is_builtin: true,
  text_only: true,
  is_default: false,
  system_prompt: '你是澄川 栞。',
};

function textTree(node) {
  if (!node) return '';
  return node.textContent + node.children.map(textTree).join('');
}

test('buildDemoEndActions exposes all four demo-end actions and delegates onChatWithShiori', () => {
  const calls = [];
  const actions = buildDemoEndActions({
    onChatWithShiori: () => calls.push('chat_shiori'),
    onReplay: () => calls.push('replay'),
    onImportCharacter: () => calls.push('import'),
    onExit: () => calls.push('home'),
  });
  assert.deepEqual(
    actions.map((a) => [a.id, a.label]),
    [
      ['chat_shiori', '和栞继续聊天'],
      ['replay', '再看一遍'],
      ['import', '导入我的角色'],
      ['home', '返回首页'],
    ],
  );
  actions.forEach((a) => a.run());
  assert.deepEqual(calls, ['chat_shiori', 'replay', 'import', 'home']);
});

test('startOfflineDemo renders four ending buttons and triggers onChatWithShiori cleanly', async (t) => {
  const doc = fakeDocument();
  globalThis.document = doc;
  const clock = fakeClock();
  const root = doc.body.appendChild(doc.createElement('div'));
  root.id = 'demoRoot';
  root.hidden = true;
  class FakeImage extends Element {
    constructor() { super('img', doc); }
    decode() { return Promise.resolve(); }
  }
  const events = [];
  const handle = startOfflineDemo({
    root,
    audio: {
      supportsStartNotification: false,
      ensureContext: () => ({ state: 'running' }),
      playLine: async () => 'ended',
      stopLine: () => {},
    },
    documentObj: doc,
    script: structuredClone(DEMO_SCRIPT),
    clock,
    raf: () => 1,
    cancelRaf: () => {},
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    ImageClass: FakeImage,
    auto: true,
    onChatWithShiori: () => events.push('chat_shiori'),
    onImportCharacter: () => events.push('import'),
    onExit: () => events.push('exit'),
  });
  t.after(() => {
    handle.stop();
    delete globalThis.document;
  });
  await handle.ready;
  await microtasks();
  for (let i = 0; i < DEMO_SCRIPT.lines.length; i += 1) {
    clock.tick(5000);
    await microtasks();
  }
  const buttons = root.querySelector('.adv-demo-end').querySelectorAll('button');
  assert.deepEqual(
    buttons.map((b) => b.textContent),
    ['和栞继续聊天', '再看一遍', '导入我的角色', '返回首页'],
  );
  buttons[0].click();
  assert.deepEqual(events, ['chat_shiori']);
  assert.equal(root.hidden, true);
});

test('createShioriChatStarter guides to model settings when unconfigured and starts isolated Shiori chat when ready', async () => {
  const openedModels = [];
  const toasts = [];
  const started = [];
  const entered = [];

  // Branch 1: model not configured
  const starterNoModel = createShioriChatStarter({
    getModelStatus: () => ({ state: 'error', label: '未配置对话模型' }),
    haveProvidersLoaded: () => true,
    getVoiceProfiles: () => [SHIORI_PROFILE],
    startNew: (sel) => { started.push(sel); return { id: 's_new' }; },
    openModelSettings: () => openedModels.push('models'),
    showToast: (msg, kind) => toasts.push([msg, kind]),
  });
  const res1 = await starterNoModel({ onEnterChat: () => entered.push('closed') });
  assert.equal(res1.outcome, 'needs_model');
  assert.deepEqual(openedModels, ['models']);
  assert.equal(started.length, 0);
  assert.equal(entered.length, 0);
  assert.match(toasts[0][0], /对话模型/);

  // Branch 2: model configured, fetches Shiori if not loaded yet, then starts new session
  let loadedProfiles = [];
  let fetched = 0;
  const starterReady = createShioriChatStarter({
    getModelStatus: () => ({ state: 'ok', label: 'DeepSeek' }),
    haveProvidersLoaded: () => true,
    getVoiceProfiles: () => loadedProfiles,
    fetchVoiceProfiles: async () => { fetched += 1; loadedProfiles = [SHIORI_PROFILE]; },
    startNew: (sel) => { started.push(sel); return { id: 's_shiori_1', messages: [], settings: sel }; },
    openModelSettings: () => openedModels.push('models'),
    showToast: (msg, kind) => toasts.push([msg, kind]),
  });
  const res2 = await starterReady({ onEnterChat: () => entered.push('closed') });
  assert.equal(res2.outcome, 'started');
  assert.equal(fetched, 1);
  assert.deepEqual(entered, ['closed']);
  assert.deepEqual(started, [{ voiceProfileId: SHIORI_PROFILE.id, advBackground: '', advBgTime: 'auto' }]);
  assert.equal(res2.session.messages.length, 0);
});

test('home showcase card shows built-in text character copy, 「和栞聊天」 button, and keeps step 3 「去导入」 when only built-in Shiori exists', async (t) => {
  const doc = fakeDocument();
  globalThis.document = doc;
  const stage = doc.body.appendChild(doc.createElement('div'));
  stage.className = 'adv-stage';
  const overlay = stage.appendChild(doc.createElement('div'));
  overlay.className = 'adv-layer-overlay';
  const chatCalls = [];
  const screen = createTitleScreen(overlay, {
    documentObj: doc,
    clock: fakeClock(),
    actions: {
      listSessions: () => [{ id: 's1', title: '新对话', settings: { voiceProfileId: null }, updatedAt: Date.now() }],
      getActiveId: () => 's1',
      listCharacters: () => [{ id: 7, name: '澄川 栞', work: BUILTIN_SHIORI_WORK, isBuiltin: true, textOnly: true }],
      getStatus: async () => ({
        modelLoaded: true,
        hasModel: false,
        model: { state: 'error', label: '未配置对话模型' },
        engine: { state: 'unavailable', message: '语音引擎未连接' },
      }),
      chatWithShiori: (opts) => chatCalls.push(opts),
    },
  });
  t.after(() => {
    screen.destroy();
    delete globalThis.document;
  });
  screen.open();
  await microtasks();

  const showcase = overlay.querySelector('.home-demo-showcase');
  assert.equal(showcase.hidden, false);
  assert.match(textTree(showcase), /澄川 栞 · 内置文字角色/);
  const chatBtn = overlay.querySelector('.home-demo-chat');
  assert.ok(chatBtn, 'showcase card must include 「和栞聊天」 button');
  assert.equal(textTree(chatBtn), '和栞聊天');

  // Step 3 button remains 「去导入」 when only built-in Shiori is present
  const stepButtons = overlay.querySelectorAll('.home-step-button').map((b) => textTree(b));
  assert.equal(stepButtons[2], '去导入');

  chatBtn.click();
  assert.equal(chatCalls.length, 1);
  assert.equal(typeof chatCalls[0].onEnterChat, 'function');
});

test('text-only Shiori UI helpers: stage pill, dropdown label, hidden LOG regenerate button, hidden behavior pack export, and default seaside background', async (t) => {
  const doc = fakeDocument();
  globalThis.document = doc;
  t.after(() => { delete globalThis.document; });

  // 1. Dropdown option label
  assert.equal(formatCharacterOptionLabel(SHIORI_PROFILE, null), '澄川 栞（内置 · 文字角色）');
  assert.equal(formatCharacterOptionLabel({ id: 1, name: '爱丽丝' }, 1), '爱丽丝（语音已加载）');

  // 2. Stage top-left pill shows 「内置 · 文字角色」 and restores toggle for voiced characters
  const pill = doc.createElement('button');
  syncVoiceModeButton(pill, { voiceOn: true, textOnly: true });
  assert.equal(pill.textContent, '内置 · 文字角色');
  assert.equal(pill.disabled, true);
  syncVoiceModeButton(pill, { voiceOn: true, textOnly: false });
  assert.equal(pill.textContent, '语音：开');
  assert.equal(pill.disabled, false);

  // 3. LOG hides regenerate-line button for text-only character even when global voice is on
  const logOverlayHost = doc.body.appendChild(doc.createElement('div'));
  const backlog = createBacklog(logOverlayHost, {
    getSession: () => ({
      id: 's_shiori',
      messages: [
        {
          id: 'm1',
          role: 'assistant',
          content: '你好呀',
          lines: [{ index: 0, zh: '你好呀', ja: 'こんにちは', emotion: 'gentle', act: {}, audio: { status: 'skipped', chunks: [] } }],
        },
      ],
    }),
    getCharacter: () => ({ id: 7, name: '澄川 栞', textOnly: true, isBuiltin: true }),
    voiceEnabled: () => true,
    regenerateLineAudio: async () => ({}),
    getRecoveryVoice: () => null,
    onClose: () => {},
  });
  await microtasks();
  const regenBtns = logOverlayHost.querySelectorAll('.adv-log-regenerate-btn');
  assert.ok(regenBtns.length > 0 && regenBtns.every((b) => b.hidden), 'regenerate button must stay hidden for text-only Shiori');
  backlog.destroy();

  // 4. Behavior settings hides 「导出角色包」 for built-in character
  const detailsEl = doc.createElement('details');
  detailsEl.open = true;
  const bodyEl = doc.createElement('div');
  const beh = createBehaviorSettings({
    detailsEl,
    bodyEl,
    getCharacterId: () => 7,
    requestJson: async () => ({
      character_id: 7,
      character_name: '澄川 栞',
      is_builtin: true,
      source: 'default',
      has_pack_folder: false,
      writable: false,
      config: { version: 1, speaking_style: '', positive_keywords: [], negative_keywords: [], easter_eggs: [], story_events: [], milestones: [], relationship_stages: [] },
    }),
  });
  await beh.load();
  const exportPackBtn = bodyEl.querySelector('[data-behavior-action="export-pack"]');
  assert.ok(exportPackBtn && exportPackBtn.hidden === true && exportPackBtn.disabled === true);
  beh.dispose();

  // 5. Background controller resolves Shiori's default background to /static/demo/bg.webp without polluting listBackgrounds
  const layer = doc.createElement('div');
  const bgOverlay = doc.createElement('div');
  class FakeImage extends Element {
    constructor() { super('img', doc); }
    decode() { return Promise.resolve(); }
  }
  const bgCtrl = createBackgroundController({
    layer,
    overlay: bgOverlay,
    doc,
    ImageClass: FakeImage,
    getSettings: () => ({ advBackground: '', advBgTime: 'auto' }),
    getCharacter: () => ({ id: 7, name: '澄川 栞', work: BUILTIN_SHIORI_WORK }),
    fetchBackgrounds: async () => ({ works: [], backgrounds: [] }),
  });
  await bgCtrl.loadBackgrounds();
  assert.deepEqual(bgCtrl.listBackgrounds(), []);
  assert.equal(bgCtrl.backgroundUrl('', 'evening', BUILTIN_SHIORI_WORK), BUILTIN_SHIORI_BACKGROUND.variants.evening);
  bgCtrl.dispose();
});

test('with no artwork installed, any character stands in front of the bundled background', async () => {
  const doc = fakeDocument();
  class FakeImage extends Element {
    constructor() { super('img', doc); }
    decode() { return Promise.resolve(); }
  }
  const bundled = BUILTIN_SHIORI_BACKGROUND.variants.evening;
  const open = async (fetchBackgrounds, advBackground = '') => {
    const controller = createBackgroundController({
      layer: doc.createElement('div'),
      overlay: doc.createElement('div'),
      doc,
      ImageClass: FakeImage,
      getSettings: () => ({ advBackground, advBgTime: 'auto' }),
      getCharacter: () => ({ id: 9, name: '小夜', work: 'mine' }),
      fetchBackgrounds,
    });
    await controller.loadBackgrounds();
    return controller;
  };
  const none = await open(async () => ({ works: [], backgrounds: [] }));
  assert.equal(none.backgroundUrl('', 'auto', 'mine'), bundled);
  assert.equal(none.backgroundUrl('', 'auto', null), bundled, 'also for a character with no work');
  assert.equal(none.backgroundUrl('none', 'auto', 'mine'), '', 'the plain sky stays a choice');
  none.dispose();

  const unread = await open(async () => { throw new Error('offline'); });
  assert.equal(unread.backgroundUrl('', 'auto', 'mine'), '', 'not while the list could not be read');
  unread.dispose();

  const artwork = async () => ({
    works: [{ id: 'other', name: '别的作品' }],
    backgrounds: [{ key: 'other/park', work: 'other', id: 'park', name: '公园', variants: { day: '/park.png' } }],
  });
  const own = await open(artwork);
  assert.equal(own.backgroundUrl('', 'auto', 'mine'), '', 'the player has artwork of their own');
  own.dispose();
  const kept = await open(artwork, BUILTIN_SHIORI_BACKGROUND.key);
  assert.equal(kept.backgroundUrl(BUILTIN_SHIORI_BACKGROUND.key, 'auto', 'mine'), bundled, 'a chosen one is kept');
  kept.dispose();
});

test('initApp wiring: demo end 「和栞继续聊天」 opens model settings when unconfigured and starts fresh Shiori session when configured', async (t) => {
  const doc = fakeDocument();
  doc.querySelectorAll = (s) => doc.body.querySelectorAll(s);
  const advRoot = doc.body.appendChild(doc.createElement('div'));
  advRoot.id = 'advRoot';
  const demoRoot = doc.body.appendChild(doc.createElement('div'));
  demoRoot.id = 'demoRoot';
  demoRoot.hidden = true;

  const prevDoc = globalThis.document;
  const prevWin = globalThis.window;
  const prevFetch = globalThis.fetch;
  const prevStorage = globalThis.localStorage;
  const prevLocation = globalThis.location;

  let activeProvider = null;
  const openedPages = [];
  const switchedVoices = [];
  const mockFetch = async (url, init = {}) => {
    const u = String(url);
    if (u === '/static/demo/script.json') return Response.json(structuredClone(DEMO_SCRIPT));
    if (u === '/api/voice/switch') {
      switchedVoices.push(init.body);
      return Response.json({ status: 'switched' });
    }
    if (u === '/api/voice/profiles') return Response.json({ profiles: [SHIORI_PROFILE], active_profile_id: null });
    if (u === '/api/chat/sessions' && init.method === 'POST') return Response.json({ session: JSON.parse(init.body) });
    return Response.json({ providers: [], presets: [], profiles: [SHIORI_PROFILE], backgrounds: [], sessions: [] });
  };

  globalThis.document = doc;
  globalThis.location = { origin: 'http://127.0.0.1:18765' };
  globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
  globalThis.window = { innerWidth: 1280, location: { search: '', hash: '' }, sessionStorage: { getItem: () => '', setItem() {} }, fetch: mockFetch };
  globalThis.fetch = mockFetch;

  const app = initApp({
    dom: { advRoot, demoRoot },
    initialize: false,
    fetch: mockFetch,
    haveProvidersLoaded: () => true,
    getCurrentActiveProvider: () => activeProvider,
    getVoiceProfiles: () => [SHIORI_PROFILE],
    openGlobalSettings: (page) => openedPages.push(page),
    streamAudioController: {
      supportsStartNotification: false,
      ensureContext: () => ({ state: 'running' }),
      playLine: async () => 'ended',
      stopLine: () => {},
    },
  });
  t.after(() => {
    app.conversation.stop();
    app.adv?.unmount();
    globalThis.document = prevDoc;
    globalThis.window = prevWin;
    globalThis.fetch = prevFetch;
    globalThis.localStorage = prevStorage;
    globalThis.location = prevLocation;
  });

  // 1) No model -> opens 'models' settings tab
  await app.actions.chatWithShiori({});
  assert.deepEqual(openedPages, ['models']);

  // 2) Model configured -> creates brand-new isolated session bound to Shiori without calling /api/voice/switch
  activeProvider = { id: 'custom', name: 'Standin', chat_model: 'fake', api_key: 'k' };
  const beforeIds = new Set(state.sessions.map((s) => s.id));
  let homeClosed = false;
  await app.actions.chatWithShiori({ onEnterChat: () => { homeClosed = true; } });
  const active = getActive();
  assert.equal(homeClosed, true);
  assert.ok(active && !beforeIds.has(active.id) && active.id !== 'demo_session');
  assert.equal(active.settings.voiceProfileId, SHIORI_PROFILE.id);
  assert.deepEqual(active.messages, []);
  assert.deepEqual(switchedVoices, []);
});
