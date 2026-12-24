// The settings window as a whole: its pages, drafts that would be lost, and the new-version notice.
import assert from 'node:assert/strict';
import test from 'node:test';
import { createUpdateManagerController } from '../frontend/src/controllers/update_manager.js';
import * as settings from '../frontend/src/controllers/global_settings.js';
import { createSettingsSearch, rankSettings } from '../frontend/src/controllers/settings_search.js';
import { initVoiceSettings, openSessionSettings } from '../frontend/src/controllers/voice_settings.js';
import { initApp } from '../frontend/src/main.js';
import { fakeBrowser, fakeServer, flush, offline, settingsPage } from './helpers/settings_page.mjs';

const PROFILES = 'GET /api/voice/profiles';
const PROMPT = 'PUT /api/characters/1/system-prompt';
const VERSION = 'GET /api/system/version';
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
    [VERSION]: () => ({ current_version: '3.1.2', current_branch: 'source' }),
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
  return { ...browser, server, app, footer };
}
const answerToast = async (p, text) => {
  const toast = p.shown.findLast(el => el.dataset.msg === text);
  assert.ok(toast, `${text} is missing from ${p.toasts().join(' | ')}`);
  toast.querySelector('button').click();
  await flush();
};

test('every page shows only its own buttons', async t => {
  const { dom, server, ...p } = await startApp(t);
  const buttons = () => ['sReset', 'sSave', 'gResetBtn', 'gTgSave'].filter(id => !dom[id].hidden);
  await p.open('dashboard');
  assert.deepEqual([dom.globalModal.hidden, p.footer.hidden, buttons()], [false, true, []]);
  assert.deepEqual(p.text('gDiagBackend', 'gDiagModel', 'gDiagVoice', 'gDashVersionCommit', 'gDashVersionBranch'),
    ['运行正常', 'OpenAI · gpt-test', '角色A', '版本: v3.1.2', '源码运行']);
  const dots = ['gDiagBackendDot', 'gDiagModelDot', 'gDiagVoiceDot'].map(id => dom[id].className);
  assert.deepEqual(dots, Array(3).fill('diag-dot ok'));
  for (const [name, expected] of [['session', ['sReset', 'sSave']], ['experience', []],
    ['inference', ['gResetBtn', 'gTgSave']], ['models', []], ['memory', []], ['update', []]]) {
    await p.goTo(name);
    assert.deepEqual([buttons(), p.footer.hidden, dom.sessionModal.hidden],
      [expected, !['session', 'experience', 'inference'].includes(name), name !== 'session'], name);
  }
  for (const [button, name] of [['gDiagModelChip', 'models'], ['gDiagVoiceChip', 'session'],
    ['gBtnGoPrecision', 'inference'], ['gOpenSessionSettings', 'session'], ['gBtnGoSovitsSetup', 'inference']]) {
    await p.goTo('dashboard');
    dom[button].click();
    assert.equal(p.tab(), name, button);
  }
  assert.equal(p.doc.activeElement, dom.gSovitsDirectory);
  assert.ok(server.calls.some(call => call.key === 'GET /api/voice/readings'), 'the pronunciations are read');
  await p.close();
  await p.open();
  assert.deepEqual([p.tab(), buttons()], ['inference', ['gResetBtn', 'gTgSave']], 'opens where it was left');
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
  const saved = server.hold(PROMPT);
  dom.sSave.click();
  await p.close();
  await saved();
  assert.deepEqual(server.sent(PROMPT), [{ system_prompt: '改过的人设' }]);
  assert.equal(p.toasts().join().includes('没有保存'), false, 'a save under way is no lost draft');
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

test('the update page shows the version, a new release and why a check failed', async t => {
  const { dom, server, ...p } = await settingsPage(t, { tab: 'update' });
  const RELEASES = 'https://github.com/LevenST24/galgame2voice/releases';
  const local = { current_version: '3.1.2', current_branch: 'source', release_url: RELEASES, latest_version: null };
  let remote = { ...local, latest_version: '9.9.0', has_update: true, release_url: `${RELEASES}/tag/v9.9.0` };
  const manager = createUpdateManagerController(dom);
  const shown = () => p.text('gDashVersionCommit', 'gCurrentCommit', 'gRemoteStatusTag');
  server.on[VERSION] = offline;
  await manager.loadSystemVersionInfo(false);
  assert.deepEqual(shown(), ['版本: 读取中...', '读取中...', '读取受阻']);
  server.on[VERSION] = (_body, _next, url) => (url.endsWith('check_remote=true') ? remote : local);
  await manager.loadSystemVersionInfo(false);
  assert.deepEqual(shown(), ['版本: v3.1.2', 'v3.1.2', '本地版本']);

  const answer = server.hold(VERSION);
  await p.click('gBtnCheckUpdate');
  assert.deepEqual([dom.gBtnCheckUpdate.disabled, ...p.text('gBtnCheckUpdateText', 'gRemoteStatusTag')],
    [true, '正在检查…', '检查中...']);
  await answer();
  const found = () => [...p.text('gRemoteStatusTag', 'gDashVersionBadge', 'gUpdateNoticeTitle'),
    dom.gUpdateNoticeBox.className, dom.gReleaseDownloadLink.href];
  const newer = [...Array(3).fill('发现新版本 v9.9.0'), 'update-notice-box is-update', `${RELEASES}/tag/v9.9.0`];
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
  assert.deepEqual(p.text('gUpdateNoticeTitle', 'gCurrentBranch', 'gRemoteStatusTag'),
    ['当前已是最新版本', '便携版', '已是最新']);
  assert.equal(p.toasts().at(-1), 'success: 当前已是最新版本');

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

test('a setting is found by its name, an everyday word or its explanation, in that order', () => {
  const entry = (name, more = '') => ({ name, more });
  const entries = [entry('推进时打断语音', '停止旁白'), entry('旁白'), entry('台词文字大小'), entry('旁白字体'), entry('温度')];
  const found = query => rankSettings(query, entries).map(({ name }) => name);
  assert.deepEqual([found('旁白'), found('字号'), found(' 旁白  停止 '), found('没有'), found(' ')],
    [['旁白', '旁白字体', '推进时打断语音'], ['台词文字大小'], ['推进时打断语音'], [], []]);
});

test('choosing a found setting opens its page and its folded part, and hidden settings are not offered', async t => {
  const { doc } = await startApp(t);
  const root = doc.body.appendChild(doc.createElement('div')), opened = [];
  const add = (parent, tag, props = {}) => Object.assign(parent.appendChild(doc.createElement(tag)), props);
  add(add(root, 'div', { className: 'modal-head' }), 'div');
  const tab = add(root, 'button', { textContent: '语音服务' }); tab.dataset.gtab = 'inference'; tab.setAttribute('data-gtab', 'inference');
  tab.addEventListener('click', () => opened.push('inference'));
  const panel = add(root, 'div', { id: 'gp-inference', className: 'gtab-panel hidden' });
  const folded = add(panel, 'details');
  const field = add(folded, 'div', { className: 'field' });
  add(field, 'label', { className: 'adv-config-label', textContent: '语速' });
  const input = add(field, 'input');
  add(add(panel, 'div', { className: 'hidden' }), 'h4', { textContent: '语速（旧）' });
  const search = createSettingsSearch(root);
  const type = value => { search.input.value = value; search.input.dispatchEvent({ type: 'input' }); };
  const press = key => search.input.dispatchEvent({ type: 'keydown', key, preventDefault() {}, stopPropagation() {} });
  type('语速');
  assert.deepEqual(search.list.children.map(option => option.children.map(part => part.textContent)), [['语速', '语音服务']]);
  press('Enter');
  assert.deepEqual([opened, folded.open, doc.activeElement === input, search.input.value, search.list.hidden],
    [['inference'], true, true, '', true]);
  type('没有的'); assert.match(search.list.children[0].textContent, /没有找到/);
  press('Escape');
  assert.deepEqual([search.input.value, search.list.hidden], ['', true]);
});
