// Opening the page: with and without a server, model, voice or token, up to entering a chat from home.
import assert from 'node:assert/strict';
import test from 'node:test';
import { fakeServer, openPage, chat, saved, onServer, settle, gate, json, texts, textOf, MODEL }
  from './helpers/app_page.mjs';
import { handleRestartSovits } from '../frontend/src/controllers/global_settings.js';
import { openSessionSettings } from '../frontend/src/controllers/voice_settings.js';

const TALK = [saved(1, '你好'), saved(2, '你好呀')];
const CAST = [{ id: 7, name: '星野', default_tts_speed: 1.05 }, { id: 8, name: '小夜' }];
const down = () => json({ detail: '服务忙' }, 503);
const isList = (path, { method }) => path === '/api/chat/sessions' && method === 'GET';
const at = (page, selector) => (page.q(selector) ? textOf(page.q(selector)) : null);
const isHome = page => page.app.adv.stage.stage.classList.contains('is-home');

test('a first start waits for the model list, then asks for a model before chat', async t => {
  const replies = [];
  const server = fakeServer({ engine: { state: 'unavailable', base_url: 'http://127.0.0.1:9880' }, route: path => {
    if (path === '/api/providers') return new Promise(resolve => replies.push(resolve));
    return path === '/api/system/sovits-directory' ? json({ valid: true }) : undefined;
  } });
  const page = await openPage(t, { server });
  assert.deepEqual([at(page, '.home-checking'), at(page, '.home-first-title')], ['正在检查设置…', null]);
  replies.shift()(json({ providers: [], presets: [] })); await settle();
  assert.equal(at(page, '.home-first-title'), '配好一个对话模型，就能开始聊天');
  assert.equal(at(page, '.home-continue'), null);
  assert.equal(replies.length, 0);
  const status = await page.app.actions.getStatus();
  assert.equal(status.engine.directory_configured, true);
  server.engine = { state: 'unavailable', base_url: 'http://192.168.1.5:9880' };
  const remote = await page.app.actions.getStatus();
  assert.equal(remote.engine.directory_configured, undefined, 'the local folder says nothing about a remote engine');
});

test('a model list that cannot be read is tried again quietly, then no more', async t => {
  let up = false;
  const server = fakeServer({ route: path => (path === '/api/providers' && !up ? down() : undefined) });
  const page = await openPage(t, { server });
  const reads = () => server.count('GET /api/providers');
  assert.equal(at(page, '.home-pill'), '对话 状态未确认对话');
  const [shown, before] = [page.notices().length, reads()];
  await page.home.refresh(); await settle();
  assert.deepEqual([page.notices().length, reads()], [shown, before + 1]);
  up = true;
  await page.home.refresh(); await settle();
  assert.equal(at(page, '.home-pill'), '对话 已配置对话');
  assert.equal(page.app.adv.stage.stage.querySelector('.adv-qm-status-label').textContent, 'deepseek-chat');
  await page.home.refresh(); await settle();
  assert.equal(reads(), before + 2);
});

test('a fresh browser shows the latest chat of the server instead of its own empty one', async t => {
  const server = fakeServer({ profiles: CAST, sessions: [onServer('a', ['你好', '晚安。'], { voice_profile_id: 7 }),
    onServer('b', ['在吗', '在呀'], { updated_at: '2023-11-14 21:00:00' })] });
  const page = await openPage(t, { server });
  assert.deepEqual([page.state.sessions.map(s => s.id), page.state.activeId], [['a', 'b'], 'a']);
  assert.deepEqual([at(page, '.home-quote'), page.q('.home-meta').children[0].textContent], ['「晚安。」', '星野']);
  assert.equal(server.count('GET /api/providers'), 1);
  page.q('.home-recent').click(); await settle();
  assert.deepEqual([isHome(page), page.state.activeId, at(page, '.home-quote')], [true, 'b', '「在呀」']);
  page.q('.home-continue').click(); await settle();
  assert.deepEqual([isHome(page), texts(page.live().messages)], [false, ['在吗', '在呀']]);
  page.app.returnHome(); await settle();
  assert.equal(isHome(page), true);
});

test('without a server the stored chats open; the list is read once the server is back', async t => {
  let up = false;
  const history = gate();
  const server = fakeServer({ sessions: [onServer('a', ['你好', '你好呀']), onServer('s', ['睡了吗', '晚安。'])],
    route: async (path, request) => {
      if (isList(path, request) && !up) return down();
      if (path === '/api/chat/history') await history.promise;
      return undefined;
    } });
  const page = await openPage(t, { server, chats: [chat('a', TALK.slice(0, 1))] });
  assert.equal(page.home?.isOpen, undefined);
  assert.deepEqual(texts(page.live().messages), ['你好']);
  up = true;
  page.app.returnHome(); await settle();
  await page.home.refresh();
  assert.equal(server.count('GET /api/chat/sessions'), 2, 'a read already under way is not repeated');
  page.q('.home-continue').click();
  page.type('刚写的草稿');
  history.open(); await settle();
  assert.deepEqual(page.state.sessions.map(s => s.id).sort(), ['a', 's']);
  assert.equal(page.app.adv.textbox.draft, '刚写的草稿');
  page.app.returnHome(); await settle();
  assert.equal(server.count('GET /api/chat/sessions'), 2);
});

for (const [name, act, check, opens] of [
  ['types', page => page.type('半句话'), page => assert.equal(page.app.adv.textbox.draft, '半句话')],
  ['types on a fresh browser', page => page.type('半句话'), page => assert.equal(page.app.adv.textbox.draft, '半句话'), 'a'],
  ['sends a message', page => page.type('先聊起来', { type: 'keydown', key: 'Enter' }),
    page => assert.deepEqual(texts(page.live().messages).slice(-1), ['先聊起来'])],
  ['starts a new chat', page => page.dom.newChatBtn.click(), page => assert.equal(page.live().title, '新对话')],
  ['opens another chat', page => page.dom.sessionList.children[1].click(),
    page => assert.equal(page.state.activeId, 'b')],
]) {
  test(`home does not cover a player who ${name} before the chats arrive, and lists them later`, async t => {
    const list = gate();
    const server = fakeServer({ sessions: ['a', 'b', 'new'].map(id => onServer(id, ['你好', '你好呀'])),
      route: async (path, request) => { if (isList(path, request)) await list.promise; } });
    const chats = opens ? undefined : [chat('a', TALK, { updatedAt: 2e12 }), chat('b', TALK)];
    const page = await openPage(t, { server, wait: false, chats });
    await settle();
    act(page); await settle();
    const active = opens || page.state.activeId;
    list.open(); await page.app.ready;
    await settle();
    assert.deepEqual([page.home?.isOpen, isHome(page), page.state.activeId], [undefined, false, active]);
    check(page);
    page.app.conversation.stop();
    page.app.returnHome(); await settle(20);
    assert.ok(page.live('new'), 'the chat list is applied after all');
    assert.deepEqual([page.state.activeId, server.count('GET /api/providers')], [active, 1]);
    assert.doesNotMatch(textOf(page.home.element), /正在检查/);
  });
}

test('a cancelled token prompt can be reopened from its notice, and then everything loads', async t => {
  const server = fakeServer({ backgrounds: [{ key: 'sea', name: '海边', variants: {} }],
    sessions: [onServer('a', ['你好', '你好呀'])] });
  server.route = (_path, { init }) => (new Headers(init.headers).get('Authorization') === 'Bearer ok-1' ? undefined
    : json({ detail: 'unauthorized' }, 401));
  const page = await openPage(t, { server });
  assert.equal(page.home?.isOpen, undefined);
  const notice = page.toasts.children.find(toast => /需要输入访问令牌/.test(toast.dataset.msg));
  const button = notice.querySelector('.toast-action-btn');
  assert.equal(button.textContent, '输入访问令牌');
  globalThis.window.prompt = () => 'ok-1';
  button.click(); await settle(20);
  assert.deepEqual([page.home.isOpen, page.state.activeId], [true, 'a']);
  assert.deepEqual(page.app.actions.getBackgrounds().map(b => b.key), ['sea']);
  assert.equal(server.count('GET /api/config'), 2, 'the privacy setting is read again as well');
});

const VOICES = [['a', 7], ['b', 8]];
const voiceChats = () => VOICES.map(([id, voiceProfileId]) => chat(id, TALK, { settings: { voiceProfileId } }));
const voiceServer = extra => fakeServer({ profiles: CAST,
  sessions: VOICES.map(([id, voice]) => onServer(id, ['你好', '你好呀'], { voice_profile_id: voice })), ...extra });

test('each chat brings its own voice: on start, on preview and on entering, even with playback off', async t => {
  const server = voiceServer(), page = await openPage(t, { server, chats: voiceChats() });
  assert.deepEqual([...new Set(server.switches)], [7]);
  page.app.actions.setVoiceEnabled(false);
  page.q('.home-recent').click(); await settle();
  assert.equal(server.activeProfile, 8);
  server.activeProfile = null;
  page.q('.home-continue').click(); await settle();
  assert.equal(server.activeProfile, 8, 'entering loads it again in case the engine was restarted');
  assert.deepEqual(page.notices(), []);
  await page.app.switchSession('a');
  await settle();
  assert.equal(server.activeProfile, 7);
});

test('the last chosen chat wins when voices load slowly', async t => {
  const server = voiceServer(), slow = gate(), page = await openPage(t, { server, chats: voiceChats() });
  server.switches.length = 0;
  server.route = async (_path, { body }) => {
    if (body?.profile_id === 8) await slow.promise;
  };
  page.app.actions.previewSession('b'); await settle();
  page.app.actions.loadSession('a'); await settle();
  slow.open(); await settle();
  assert.deepEqual([server.switches, server.activeProfile], [[8, 7], 7]);
});

test('a stopped engine is quiet on home, reported once in chat, and gets the voice once it is started', async t => {
  let up = false;
  const server = voiceServer({ engine: { state: 'unavailable', ready: false }, route: path => {
    if (path === '/api/system/restart_sovits') {
      up = true;
      server.engine = { state: 'ready', ready: true };
    }
    return path === '/api/voice/switch' && !up ? json({ detail: '语音模型尚未加载' }, 502) : undefined;
  } });
  const page = await openPage(t, { server, chats: voiceChats() });
  t.mock.method(console, 'error', () => {});
  assert.deepEqual(page.notices(), []);
  page.q('.home-continue').click(); await settle();
  assert.equal(page.notices().length, 1);
  assert.match(page.notices()[0], /没有声音/);
  assert.equal(textOf(page.toasts.querySelector('.toast-action-btn')), '检查运行状态');
  assert.deepEqual(server.switches, []);
  await handleRestartSovits(); await settle();
  assert.deepEqual(server.switches, [7]);
});

test('a new chat keeps the reading settings and, for the same character, its outfit and speed', async t => {
  const look = { advPlayerName: '旅人', advPrimaryLanguage: 'ja', advSubtitleLanguage: 'zh', advWindowOpacity: 65 };
  const page = await openPage(t, { server: voiceServer(), chats: [chat('a', TALK,
    { settings: { ...look, voiceProfileId: 7, advOutfit: 'summer', ttsSpeed: 1.3 } })] });
  const pick = (created, keys = Object.keys(look)) => Object.fromEntries(keys.map(key => [key, created.settings[key]]));
  const { startNew, startNewWith } = page.app.actions;
  const extras = ['voiceProfileId', 'advOutfit', 'ttsSpeed', 'advBackground'];
  const same = startNew();
  assert.deepEqual(pick(same), look);
  assert.deepEqual(Object.values(pick(same, extras)).slice(0, 3), [7, 'summer', 1.3]);
  const other = startNewWith({ voiceProfileId: 8, advBackground: 'w/sea', advBgTime: 'day' });
  assert.deepEqual([pick(other), ...Object.values(pick(other, extras))], [look, 8, '', 1, 'w/sea']);
  const start = id => startNewWith({ voiceProfileId: id, advBackground: '', advBgTime: 'auto' }).settings;
  assert.equal(start(7).ttsSpeed, 1.05);
  assert.equal(start(99).voiceProfileId, null, 'a character deleted meanwhile is not bound');
  await settle();
  const { voiceProfileId } = startNew().settings;
  assert.equal(voiceProfileId, page.server.activeProfile, 'without a character it takes the loaded voice');
  await settle();
  assert.equal(page.server.posts.length, 5);
  assert.ok(page.state.sessions.every(s => !s.unconfirmedSettingsVersion));
});

for (const [event, notice, button, opened] of [
  [{ error: 'API Key 无效', errorCode: 'API_KEY_INVALID' }, /API Key 无效/, '配置对话模型', 'models'],
  [{ error: '上下文太长', errorCode: 'CONTEXT_LENGTH_EXCEEDED' }, /上下文太长/, '去调整参数', 'session'],
  [{ error: '网络连接失败', errorCode: 'CONNECTION_RESET' }, /网络连接失败/, null],
  [{ error: '这轮对话已清空', errorCode: 'TURN_UNAVAILABLE' }, /已清空/, null],
  [{ audio: '请在「语音服务」改选引擎目录，或在「角色与会话」切换音色。' }, /语音服务/, '去语音服务', 'inference'],
  [{ audio: '请在「角色与会话」导入角色包。' }, /导入角色包/, '去选择角色', 'session'],
  [{ audio: '显存不足，请在「运行状态」查看，或在「角色与会话」换角色。' }, /显存不足/, '检查运行状态', 'dashboard'],
  [{ audio: '显存不足', muted: true }, null, null],
]) {
  test(`a failed turn leads to the fix: ${event.error || event.audio}${event.muted ? ' (voice off)' : ''}`, async t => {
    const pages = [];
    const page = await openPage(t, { home: false, chats: [chat('a')], openGlobalSettings: name => pages.push(name),
      openSessionSettings: () => pages.push('session') });
    page.app.actions.setVoiceEnabled(!event.muted);
    page.app.sendMessage('你好'); await settle(2);
    const [reply] = page.server.stream.requests;
    await reply.event('line', { index: 0, zh: '你好呀。', ja: 'やあ。' });
    if (event.audio) await reply.event('audio_chunk_error', { error: event.audio });
    await reply.onEnd(event.audio ? '你好呀。' : '', event); await settle();
    if (!notice) { assert.deepEqual(page.notices(), []); return; }
    assert.match(page.notices()[0], notice);
    const action = page.toasts.querySelector('.toast-action-btn');
    assert.equal(action && textOf(action), button);
    action?.click();
    assert.deepEqual(pages, opened ? [opened] : []);
  });
}

test('a message over 4000 characters is not sent and stays in the input box', async t => {
  const page = await openPage(t, { home: false, chats: [chat('a')] }), long = '长'.repeat(4001);
  page.type(long, { type: 'keydown', key: 'Enter' }); await settle(2);
  assert.deepEqual(page.notices(), ['单次发送内容不能超过 4000 字，请删减后再发送。']);
  assert.deepEqual([page.server.stream.requests.length, page.app.adv.textbox.draft], [0, long]);
});

const portrait = (name, outfits) => ({ enabled: true, default_costume: outfits[0],
  costumes: outfits.map(id => ({ id, name: id })),
  sprites: Object.fromEntries(outfits.map(id => [id, { gentle: { file: `/${name}/${id}.png` } }])),
  faces: { gentle: { label: '微笑', parts: [] } }, expression_sets: { gentle: [{ id: 'gentle', strength: 1 }] } });
async function dressed(t) {
  const art = { 7: portrait('star', ['uniform', 'summer']), 8: portrait('night', ['miko']) };
  const server = voiceServer({ route: path => {
    if (path === '/api/characters/rescan') {
      art[7] = portrait('new', ['uniform', 'summer', 'yukata']);
      server.backgrounds = [{ key: 'w/shrine', name: '神社', variants: {} }];
      return json({ discovered_count: 1 });
    }
    return /\/portrait$/.test(path) ? json(art[path.split('/')[3]]) : undefined;
  } });
  const chats = [chat('a', TALK, { settings: { voiceProfileId: 7, advOutfit: 'summer' } })];
  const page = await openPage(t, { server, chats });
  return Object.assign(page, { outfits: () => page.app.adv.sprite.getModel().costumes.map(c => c.id) });
}

test('scanning an updated character pack shows its new outfits and places at once', async t => {
  const page = await dressed(t);
  assert.deepEqual([page.outfits(), page.app.actions.getBackgrounds()], [['uniform', 'summer'], []]);
  page.dom.sVoiceRescan.click(); await settle(30);
  assert.deepEqual(page.outfits(), ['uniform', 'summer', 'yukata']);
  assert.deepEqual(page.app.actions.getBackgrounds().map(b => b.name), ['神社']);
});

test('giving the chat another character drops the outfit picked for the old one', async t => {
  const page = await dressed(t);
  for (const [character, outfit, outfits] of [[7, 'summer', ['uniform', 'summer']], [8, '', ['miko']]]) {
    await openSessionSettings(); await settle();
    page.dom.sVoice.value = String(character);
    page.dom.sVoice.dispatchEvent({ type: 'change' });
    page.dom.sSave.click(); await settle(20);
    assert.deepEqual([page.stored().settings.voiceProfileId, page.stored().settings.advOutfit], [character, outfit]);
    assert.equal(page.server.posts.at(-1).settings.advOutfit, outfit);
    assert.deepEqual(page.outfits(), outfits);
  }
});

test('leaving the page mid-reply keeps the question as stopped, not as a lost connection', async t => {
  const page = await openPage(t, { chats: [chat('a')] });
  page.app.sendMessage('问题'); await settle(2);
  page.fire('pagehide');
  await page.server.stream.requests[0].drop();
  assert.deepEqual(page.stored().messages.at(-1).failed, { error: '对话已中断，未收到回复', code: 'cancelled' });
  page.app.returnHome(); await settle();
  page.q('.home-continue').click(); await settle();
  assert.deepEqual(page.stageButtons(), ['重新发送']);
  page.app.adv.stage.stage.querySelector('.adv-error-btn').click(); await settle(2);
  assert.equal(page.server.stream.requests[1].prompt, '问题');
});

test('chatting with the built-in character needs a model and then starts a chat of its own', async t => {
  const shiori = { id: 5, name: '澄川 栞', package_id: 'builtin_shiori', text_only: true };
  for (const providers of [[], [MODEL]]) {
    const pages = [], server = fakeServer({ profiles: [shiori], providers, sessions: [onServer('a', ['你好', '你好呀'])] });
    const page = await openPage(t, { server, openGlobalSettings: name => pages.push(name) });
    page.q('.home-demo-chat').click(); await settle();
    const { activeId } = page.state, { settings, messages } = page.live();
    const [opened, character] = providers.length ? [[], 5] : [['models'], null];
    assert.deepEqual([pages, settings.voiceProfileId, isHome(page), activeId === 'a'],
      [opened, character, !character, !character]);
    if (character) assert.deepEqual(messages, []);
    assert.deepEqual(server.switches, [], 'a text character has no voice to load');
    await page.close();
  }
});
