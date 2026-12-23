// The settings window as a whole: its pages, drafts that would be lost, and the new-version notice.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import { createUpdateManagerController } from '../frontend/src/controllers/update_manager.js';
import * as settings from '../frontend/src/controllers/global_settings.js';
import { initVoiceSettings, openSessionSettings } from '../frontend/src/controllers/voice_settings.js';
import { initApp } from '../frontend/src/main.js';
import { BUILTIN_PRESETS } from '../frontend/src/settings.js';
import { fakeBrowser, fakeServer, flush, offline, settingsPage } from './helpers/settings_page.mjs';

const PROFILES = 'GET /api/voice/profiles';
const PROMPT = 'PUT /api/characters/1/system-prompt';
const DAY = '2026-11-22T00:00:00Z';
const row = (id, title, voiceProfileId) => ({ id, title, voice_profile_id: voiceProfileId, settings: {},
  created_at: DAY, updated_at: DAY, message_count: 0, last_message: '' });

/** The whole app on the real page, with two chats: one with 角色A, one without a character. */
async function startApp(t) {
  const server = fakeServer();
  const profiles = [1, 2, 3].map(id => ({ id, name: `角色${'ABC'[id - 1]}`, system_prompt: `人设${id}` }));
  Object.assign(server.on, {
    [PROFILES]: () => ({ profiles, active_profile_id: 1 }),
    'POST /api/voice/switch': body => ({ profile_id: body.profile_id, profile: '角色A' }),
    'GET /api/chat/sessions': () => ({ sessions: [row('bound', '绑定会话', 1), row('free', '空会话', null)] }),
    [PROMPT]: () => ({ status: 'ok' }),
  });
  const browser = fakeBrowser(t, server);
  const { doc, dom } = browser;
  const footer = dom.gTgSave.parentNode;
  const plainQuery = dom.globalModal.querySelector.bind(dom.globalModal);
  dom.globalModal.querySelector = selector => (selector.includes('> .modal-foot') ? footer : plainQuery(selector));
  doc.querySelectorAll = selector => doc.body.querySelectorAll(selector);
  globalThis.location = { origin: 'http://127.0.0.1:8080', hostname: '127.0.0.1', search: '', hash: '' };
  globalThis.window = { innerWidth: 1280, location: globalThis.location, fetch: server.fetch,
    sessionStorage: globalThis.localStorage, addEventListener() {}, removeEventListener() {} };
  const app = initApp({ renderSessionList: () => {}, showTitle: () => {} });
  t.after(() => { app.conversation.stop(); app.adv?.unmount(); initVoiceSettings({}); });
  await app.ready;
  await flush();
  const open = async name => { settings.openGlobalSettings(name); await flush(); };
  const close = async () => { dom.globalModal.querySelector('[data-close]').click(); await flush(); };
  return { ...browser, server, app, footer, open, close };
}
const answerToast = async (p, text) => {
  const toast = p.shown.findLast(el => el.dataset.msg === text);
  assert.ok(toast, `${text} is missing from ${p.toasts().join(' | ')}`);
  toast.querySelector('button').click();
  await flush();
};

test('every page shows only its own buttons', async t => {
  const { dom, ...p } = await startApp(t);
  const buttons = () => ['sReset', 'sSave', 'gResetBtn', 'gTgSave'].filter(id => !dom[id].hidden);
  await p.open('dashboard');
  assert.deepEqual([dom.globalModal.hidden, p.footer.hidden, buttons()], [false, true, []]);
  for (const [name, expected] of [['session', ['sReset', 'sSave']], ['experience', []],
    ['inference', ['gResetBtn', 'gTgSave']], ['models', []], ['memory', []], ['update', []]]) {
    await p.goTo(name);
    assert.deepEqual(buttons(), expected, name);
    assert.equal(p.footer.hidden, !['session', 'experience', 'inference'].includes(name), name);
    assert.equal(dom.sessionModal.hidden, name !== 'session', name);
  }
  for (const [button, name] of [['gDiagModelChip', 'models'], ['gDiagVoiceChip', 'session'],
    ['gBtnGoPrecision', 'inference'], ['gBtnGoSovitsSetup', 'inference'], ['gOpenSessionSettings', 'session']]) {
    await p.goTo('dashboard');
    dom[button].click();
    assert.equal(p.tab(), name, button);
  }
  await p.close();
  assert.equal(dom.globalModal.hidden, true);
  await openSessionSettings();
  assert.deepEqual([dom.globalModal.hidden, buttons()], [false, ['sReset', 'sSave']], 'opened from the stage');
});

test('changing pages keeps the character draft and fills the list that was still loading', async t => {
  const { dom, server, ...p } = await startApp(t);
  const voices = () => dom.sVoice.options.map(option => String(option.value));
  const answer = server.hold(PROFILES);
  await p.open('session');
  assert.deepEqual(voices(), ['1']);
  dom.sSystem.value = '改过的人设';
  dom.sTitle.value = '新标题';
  await p.goTo('models');
  answer();
  await p.goTo('session');
  assert.deepEqual(voices(), ['1', '2', '3', '__custom__']);
  assert.deepEqual([dom.sVoice.value, dom.sSystem.value, dom.sTitle.value], ['1', '改过的人设', '新标题']);
  dom.sSave.click();
  await flush();
  assert.deepEqual(server.sent(PROMPT), [{ system_prompt: '改过的人设' }]);
  assert.equal(dom.globalModal.hidden, true);
});

test('closing with an unsaved character text offers to go on editing, but not in another chat', async t => {
  const p = await startApp(t);
  const { dom, app } = p;
  for (const other of [false, true]) {
    await p.open('session');
    dom.sSystem.value = '没有保存的人设';
    p.forget();
    await p.close();
    if (other) await app.switchSession('free');
    await answerToast(p, '刚才改的人设没有保存。');
    assert.equal(dom.globalModal.hidden, other);
    if (other) assert.match(p.toasts().at(-1), /已经换到别的聊天，刚才改的人设没有保存/);
    else assert.equal(dom.sSystem.value, '没有保存的人设');
    await p.close();
  }
});

test('unsaved reading settings are undone on leaving and can still be saved from the notice', async t => {
  const { app, dom, ...p } = await startApp(t);
  const field = () => app.adv.configPanel.element.querySelector('#cfg-advPlayerName');
  const change = async value => {
    await p.open('experience');
    field().value = value;
    field().dispatchEvent({ type: 'input' });
    p.forget();
  };
  for (const other of [true, false]) {
    await change('小路');
    await p.goTo('models');
    if (other) await app.switchSession('free');
    await answerToast(p, '刚才改的「聊天体验」没有保存。');
    assert.match(p.toasts().at(-1), other ? /已经换到别的聊天，刚才的修改没有保存/ : /success: 设置已保存/);
    if (other) await app.switchSession('bound');
    await p.goTo('experience');
    assert.equal(field().value, other ? '我' : '小路');
    await p.close();
  }
  await change('阿路');
  const save = p.footer.children.find(el => el.id === 'gExperienceSave');
  const answer = p.server.hold('POST /api/chat/sessions');
  save.click();
  assert.deepEqual([save.disabled, save.textContent], [true, '正在保存…']);
  await answer();
  assert.deepEqual([save.disabled, save.textContent, dom.globalModal.hidden], [false, '保存聊天体验', true]);
});

test('the services offered without a server answer are the ones the server knows', () => {
  const file = new URL('./contracts/provider_presets_v1.json', import.meta.url);
  const { presets } = JSON.parse(fs.readFileSync(file, 'utf8'));
  const byId = list => [...list].sort((a, b) => a.id.localeCompare(b.id));
  assert.deepEqual(byId(BUILTIN_PRESETS), byId(presets));
});

test('the update page shows the version, a new release and why a check failed', async t => {
  t.mock.method(console, 'error', () => {});
  t.mock.method(console, 'warn', () => {});
  const { dom, server, ...p } = await settingsPage(t, { tab: 'update' });
  const RELEASES = 'https://github.com/LevenST24/galgame2voice/releases';
  const VERSION = 'GET /api/system/version';
  const local = { current_version: '3.1.2', current_branch: 'source', release_url: RELEASES, latest_version: null };
  let remote = { ...local, latest_version: '9.9.0', has_update: true, release_url: `${RELEASES}/tag/v9.9.0` };
  server.on[VERSION] = (_body, _next, url) => (url.endsWith('check_remote=true') ? remote : local);
  assert.equal(dom.gReleaseDownloadLink.getAttribute('rel'), 'noopener noreferrer');
  const manager = createUpdateManagerController(dom);
  const reading = manager.loadSystemVersionInfo(false);
  assert.equal(dom.gCurrentCommit.textContent, '读取中...');
  await reading;
  assert.deepEqual(p.text('gCurrentCommit', 'gCurrentBranch', 'gRemoteStatusTag'), ['v3.1.2', '源码运行', '本地版本']);

  const answer = server.hold(VERSION);
  await p.click('gBtnCheckUpdate');
  assert.equal(dom.gBtnCheckUpdate.disabled, true);
  await answer();
  const found = () => [...p.text('gRemoteStatusTag', 'gDashVersionBadge'), dom.gReleaseDownloadLink.href];
  const newer = ['发现新版本 v9.9.0', '发现新版本 v9.9.0', `${RELEASES}/tag/v9.9.0`];
  assert.deepEqual(found(), newer);
  assert.match(dom.gUpdateNoticeDesc.textContent, /当前版本为 v3\.1\.2.*前往下载页/);
  assert.deepEqual([dom.gBtnCheckUpdate.disabled, dom.gBtnCheckUpdateText.textContent], [false, '检查新版本']);
  assert.match(p.toasts().at(-1), /发现新版本 v9\.9\.0/);
  await manager.loadSystemVersionInfo(false);
  assert.deepEqual(found(), newer, 'opening the settings again does not forget it');

  remote = { ...local, current_branch: 'portable', latest_version: '3.1.2' };
  await p.open('dashboard');
  await p.click('gBtnGoUpdateTab');
  assert.equal(p.tab(), 'update');
  assert.deepEqual(p.text('gUpdateNoticeTitle', 'gCurrentBranch'), ['当前已是最新版本', '便携版']);

  remote = { ...local, release_url: 'https://untrusted.example/x', error: 'fatal: unable to access github.com' };
  await p.click('gBtnCheckUpdate');
  assert.equal(dom.gRemoteStatusTag.textContent, '检查受阻');
  assert.equal(dom.gReleaseDownloadLink.href, RELEASES, 'only links to this project are followed');
  assert.equal(p.toasts().at(-1), 'error: 检查更新失败：暂时无法获取最新版本信息，请检查网络连接后重试');
  server.on[VERSION] = offline;
  await p.click('gBtnCheckUpdate');
  assert.deepEqual([dom.gUpdateNoticeBox.classList.contains('hidden'), dom.gBtnCheckUpdate.disabled], [true, false]);
  assert.match(p.toasts().at(-1), /error: 检查更新失败：暂时无法连接服务/);
});

for (const late of [undefined, offline()]) {
  test(`setting the page up again ends what it waited for (${late ? 'lost' : 'answered'} later)`, async t => {
    const { dom, server, ...p } = await settingsPage(t);
    const answers = ['POST /api/providers/test', 'POST /api/system/restart_sovits', 'POST /api/providers',
      'POST /api/cache/clear', 'PUT /api/system/sovits-directory'].map(key => server.hold(key));
    p.type('gChatModel', 'old-draft');
    for (const id of ['gProviderTest', 'gProviderActivate', 'gBtnRestartSovits', 'gBtnClearCache']) await p.click(id);
    await p.edit('gSovitsDirectory', 'D:/old-page');
    settings.initGlobalSettings(dom);
    assert.deepEqual(Object.keys(dom).filter(id => dom[id].disabled), []);
    await settings.loadProviders();
    p.type('gChatModel', 'new-draft');
    p.forget();
    for (const answer of answers) await answer(late);
    await p.tick(3000);
    const writes = () => server.calls.filter(call => call.body).length;
    assert.deepEqual([p.toasts(), writes(), dom.gChatModel.value], [[], 0, 'new-draft']);
    for (const id of ['gProviderTest', 'gBtnRestartSovits']) await p.click(id);
    assert.equal(writes(), 2, 'one click is one request');
  });
}
