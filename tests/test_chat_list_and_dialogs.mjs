// The chat drawer (delete, rename, order), notices, dialog focus and the texts of the settings center.
import assert from 'node:assert/strict';
import test from 'node:test';
import { fakeDocument } from './helpers/adv_dom.mjs';
import { fakeServer, openPage, chat, saved, local, onServer, settle, hasFocus, json, texts, textOf, T0 }
  from './helpers/app_page.mjs';
import { closeAllModals, closeModal, hasOpenModal, initSettingsTabs, initSettingsUi, openModal }
  from '../frontend/src/settings_ui.js';
import { chatModelsIn, describeProviderModelCheck, formatProviderDiagnostic, formatUpdateStatus,
  resolvePresetCapabilities } from '../frontend/src/settings.js';
import { validateAdvField, validateAdvLanguages } from '../frontend/src/adv/settings.js';
import { getModelStatus } from '../frontend/src/model_badge.js';
import { DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { showToast } from '../frontend/src/ui.js';

// The dialogs' key handler stays on the first document it is installed on: the dialog tests share this one.
const doc = fakeDocument();
doc.querySelectorAll = selector => doc.body.querySelectorAll(selector);
globalThis.document = doc;
initSettingsUi();
delete globalThis.document;

const TALK = [saved(1, '你好'), saved(2, '你好呀')];
async function openDrawer(t, options = {}) {
  const server = fakeServer({ sessions: ['a', 'b', 'c'].map((id, n) => onServer(id, ['你好', '你好呀'],
    { updated_at: `2023-11-1${n + 2} 10:00:00` })), ...options.server });
  const chats = ['a', 'b', 'c'].map(id => chat(id, TALK));
  const page = await openPage(t, { home: false, activeId: 'b', chats, ...options, server });
  const rowOf = id => page.dom.sessionList.children.find(n => n.dataset.id === id);
  return Object.assign(page, { rowOf, ids: () => page.dom.sessionList.children.map(n => n.dataset.id).join(''),
    trash: id => rowOf(id).querySelector('.si-del'),
    async remove(id) { page.trash(id).click(); page.trash(id).click(); await settle(); } });
}

test('the drawer lists the most recently used chat first, with its character and last line', async t => {
  const page = await openDrawer(t, { server: { profiles: [{ id: 7, name: '芳乃' }] }, chats: [chat('c'),
    chat('a', TALK, { settings: { voiceProfileId: 7 } }), chat('b', [...TALK, local('u', 'user', '🌙'.repeat(30))])] });
  assert.equal(page.ids(), 'cba');
  const preview = id => page.rowOf(id).querySelector('.si-preview').textContent;
  assert.deepEqual([preview('a'), preview('b')], ['你好呀', `你：${'🌙'.repeat(26)}`]);
  assert.equal(page.rowOf('a').querySelector('.si-who').textContent, '芳乃');
  assert.equal(page.dom.sessionCount.textContent, '3');
  assert.equal(page.rowOf('b').classList.contains('active'), true);
  page.rowOf('a').dispatchEvent({ type: 'keydown', key: 'Enter' }); await settle();
  assert.equal(page.state.activeId, 'a');
});

test('deleting takes a second click on the same bin within five seconds', async t => {
  const page = await openDrawer(t);
  t.mock.timers.enable({ apis: ['setTimeout'] });
  page.trash('b').click();
  assert.deepEqual([page.trash('b').textContent, page.trash('b').getAttribute('aria-label')], ['确认删除', '再点一次删除「对话b」']);
  t.mock.timers.tick(5000);
  assert.deepEqual([page.trash('b').textContent, page.trash('b').getAttribute('aria-label')], ['', '删除对话']);
  page.trash('b').click();
  page.trash('c').click();
  page.trash('b').click();
  page.trash('b').focus();
  page.app.fullRender();
  hasFocus(page.trash('b'), 'a redrawn list keeps the focus');
  page.trash('b').click();
  assert.equal(page.server.calls.some(call => call.startsWith('DELETE')), false);
  assert.equal(page.state.activeId, 'b', 'nor does the bin open the chat');
});

test('deleting the open chat stops its reply and opens the most recent one with its history', async t => {
  const page = await openDrawer(t, { chats: [chat('a', TALK), chat('b', TALK), chat('c', [])] });
  page.app.sendMessage('在吗'); await settle(2);
  page.trash('a').focus();
  await page.remove('a');
  assert.deepEqual([page.ids(), page.app.conversation.busy, page.notices()], ['bc', true, ['对话已删除']]);
  hasFocus(page.rowOf('c'), 'focus moves to a neighbouring chat');
  await page.remove('b');
  assert.deepEqual([page.app.conversation.busy, page.state.activeId], [false, 'c']);
  assert.equal(page.notices().at(-1), '对话已删除，现在是「对话c」。');
  assert.deepEqual(texts(page.live().messages), ['你好', '你好呀']);
  assert.equal(page.stored('b'), undefined);
});

test('a chat stays listed when the server does not confirm its deletion', async t => {
  const route = (_path, { method }) => (method === 'DELETE' ? json({ detail: '数据库忙' }, 500) : undefined);
  const page = await openDrawer(t, { server: { route } });
  await page.remove('b');
  assert.deepEqual([page.ids(), page.state.activeId], ['cba', 'b']);
  assert.match(page.notices().at(-1), /^尚未确认删除，对话保留在列表中。数据库忙.*重试/);
});

test('the chat that replaces the last deleted one keeps the reading settings', async t => {
  const look = { advPlayerName: '阿树', advPrimaryLanguage: 'ja', advSubtitleLanguage: 'zh', advTextIntervalMs: 60 };
  const page = await openDrawer(t, { server: { sessions: [] }, activeId: 'a',
    chats: [chat('a', [{ id: 'u', role: 'user', content: '你好' }], { settings: { ...look, advOutfit: 'x' } })] });
  await page.remove('a');
  const { id, settings } = page.stored();
  assert.notEqual(id, 'a');
  assert.deepEqual({ ...settings, ...look, advOutfit: '' }, settings);
});

test('renaming in the drawer saves on Enter, gives up on Escape or a blank name, and undoes a refusal', async t => {
  let refuse = false;
  const route = (_path, { method }) => (method === 'PATCH' && refuse ? json({ detail: '数据库忙' }, 500) : undefined);
  const page = await openDrawer(t, { server: { route } });
  const title = () => textOf(page.rowOf('b').querySelector('.si-title'));
  const rename = (text, ...keys) => {
    page.rowOf('b').querySelector('.si-rename').click();
    const input = page.rowOf('b').querySelector('.si-rename-input');
    assert.equal(input.value, page.live('b').title);
    input.value = text;
    input.click();
    for (const key of keys) input.dispatchEvent({ type: 'keydown', ...key });
  };
  const [ENTER, ESCAPE] = [{ key: 'Enter' }, { key: 'Escape' }];
  for (const [text, key] of [['放弃', ESCAPE], ['   ', ENTER], ['对话b', ENTER], ['长'.repeat(121), ENTER]]) {
    rename(text, { ...ENTER, isComposing: true }, key);
    assert.equal(title(), '对话b');
  }
  assert.deepEqual(page.notices(), ['标题不能超过 120 个字符']);
  assert.equal(page.server.count('PATCH /api/chat/sessions/b'), 0);
  rename(' 樱花树下 ', ENTER); await settle();
  assert.deepEqual([title(), page.stored('b').title], ['樱花树下', '樱花树下']);
  assert.equal(page.server.count('PATCH /api/chat/sessions/b'), 1);
  refuse = true;
  rename('改不了', ENTER);
  await settle();
  assert.deepEqual([title(), page.stored('b').title], ['樱花树下', '樱花树下']);
  assert.match(page.notices().at(-1), /数据库忙/);
});

test('notices replace older ones, never pile up beyond two, and one with a button outlives plain ones', t => {
  t.mock.timers.enable({ apis: ['setTimeout', 'Date'], now: T0 });
  globalThis.document = fakeDocument();
  const root = document.body.appendChild(Object.assign(document.createElement('div'), { id: 'toastRoot' }));
  const show = (text, wait = 100, action) => { showToast(text, 'info', action); t.mock.timers.tick(wait); };
  const visible = () => root.children.map(n => n.dataset.msg).join('');
  let pressed = 0;
  show('甲');
  show('乙');
  show('丙', 1001);
  assert.equal(visible(), '乙丙');
  show('丁', 100, { actionLabel: '去设置', onAction() { pressed++; } });
  show('戊');
  show('己');
  assert.equal(visible(), '丁己');
  show('己', 3100);
  assert.equal(visible(), '丁己', 'showing it again starts its time over');
  t.mock.timers.tick(100);
  t.mock.timers.tick(260);
  assert.equal(visible(), '丁');
  root.querySelector('button').click();
  assert.deepEqual([pressed, visible()], [1, '']);
  delete globalThis.document;
});

function add(parent, tag, props) {
  const node = parent.appendChild(Object.assign(doc.createElement(tag), props));
  node.getClientRects = () => [1];
  node.scrollIntoView = () => {};
  return node;
}
function dialogPage() {
  globalThis.document = doc;
  closeAllModals();
  doc.body.replaceChildren();
  const root = add(doc.body, 'div', { id: 'advRoot' });
  const dialog = () => {
    const overlay = add(doc.body, 'div'), modal = add(overlay, 'div', { className: 'modal' });
    const first = add(modal, 'button'), body = add(modal, 'div', { className: 'modal-body', scrollTop: 9 });
    first.setAttribute('data-close', '');
    first.onclick = () => closeModal(overlay);
    return { overlay, modal, body, first, last: add(modal, 'button') };
  };
  const press = (key, extra) => {
    const event = { type: 'keydown', key, stopImmediatePropagation() { this.stopped = true; }, ...extra };
    doc.activeElement.dispatchEvent(event);
    return Boolean(event.defaultPrevented);
  };
  return { root, dialog, press };
}

test('Tab stays inside the open dialog and closing gives focus back to where it was', () => {
  const { root, dialog, press } = dialogPage(), { overlay, modal, body, first, last } = dialog();
  const stage = add(root, 'div', { className: 'adv-stage' }), trigger = add(root, 'button');
  trigger.focus();
  openModal(overlay);
  openModal(overlay);
  hasFocus(modal);
  assert.deepEqual([root.inert, overlay.hidden, body.scrollTop], [true, false, 0]);
  for (const [shiftKey, focused] of [[false, first], [true, last], [false, first]]) {
    assert.equal(press('Tab', { shiftKey }), true);
    hasFocus(focused);
  }
  assert.equal(press('Tab'), false, 'the browser moves between controls itself');
  last.disabled = true;
  assert.equal(press('Tab'), true);
  hasFocus(first);
  closeModal(overlay);
  hasFocus(trigger);
  assert.deepEqual([root.inert, hasOpenModal(), press('Tab')], [false, false, false]);
  const notice = add(doc.body, 'button');
  notice.focus();
  openModal(overlay);
  notice.remove();
  closeModal(overlay);
  hasFocus(stage, 'a button that is gone leaves focus to the stage and its shortcuts');
});

test('Escape closes only the top dialog, once per press and not while composing', () => {
  const { root, dialog, press } = dialogPage(), settings = dialog(), token = dialog();
  openModal(settings.overlay);
  settings.last.focus();
  openModal(token.overlay, { focus: token.last });
  hasFocus(token.last);
  assert.equal(settings.overlay.inert, true);
  for (const typing of [{ isComposing: true }, { keyCode: 229 }]) assert.equal(press('Escape', typing), false);
  assert.equal(token.overlay.hidden, false);
  assert.equal(press('Escape'), true);
  assert.deepEqual([token.overlay.hidden, settings.overlay.inert, root.inert], [true, false, true]);
  hasFocus(settings.last);
  assert.deepEqual([press('Escape', { repeat: true }), hasOpenModal()], [true, true]);
  press('Escape');
  assert.equal(hasOpenModal(), false);
});

test('the settings pages are switched by click and arrow keys', () => {
  dialogPage();
  const bar = add(doc.body, 'nav'), chosen = [], panels = [];
  const tabs = ['models', 'inference', 'dashboard'].map(name => {
    const tab = add(bar, 'button', { className: name === 'models' ? 'active' : '' });
    tab.dataset.gtab = name;
    tab.setAttribute('data-gtab', name);
    panels.push(add(doc.body, 'section', { id: `gp-${name}`, className: name === 'models' ? '' : 'hidden' }));
    return tab;
  });
  const dispose = initSettingsTabs(bar, name => chosen.push(name));
  const press = key => doc.activeElement.dispatchEvent({ type: 'keydown', key });
  tabs[1].click();
  tabs[1].focus();
  for (const key of ['ArrowDown', 'ArrowRight', 'ArrowUp', 'Home', 'End', 'ArrowLeft', 'a']) press(key);
  assert.deepEqual(chosen, ['inference', 'dashboard', 'models', 'dashboard', 'models', 'dashboard', 'inference']);
  assert.deepEqual(panels.map(panel => panel.classList.contains('hidden')), [true, false, true]);
  assert.deepEqual(tabs.map(tab => tab.getAttribute('aria-selected')), ['false', 'true', 'false']);
  assert.deepEqual(tabs.map(tab => tab.tabIndex), [-1, 0, -1]);
  dispose();
  tabs[0].click();
  assert.equal(chosen.length, 7);
});

test('the model status names what is missing', () => {
  const cloud = { id: 'deepseek', name: 'DeepSeek', chat_model: 'v4', api_key: 'sk' };
  for (const [provider, { loaded = true, failed = false, check = null } = {}, state, label, title] of [
    [null, { failed: true }, 'error', '模型配置暂时无法读取', /重试/], [null, { loaded: false }, 'error', '正在读取模型配置…', /配置模型/],
    [null, {}, 'error', '未配置对话模型', /设置中心.*对话模型/], [cloud, {}, 'ok', 'v4', /DeepSeek · v4.*芳乃/],
    [{ ...cloud, api_key: ' ' }, {}, 'error', '未填写 API Key', /尚未填写 API Key.*芳乃/],
    [{ ...cloud, api_key: '', api_key_unreadable: true }, {}, 'error', '需重填 API Key', /读不出来.*芳乃/],
    [{ id: 'custom', name: '本地', chat_model: 'qwen3' }, { check: 'ok' }, 'ok', 'qwen3', /本地 · qwen3/],
    [cloud, { check: 'failed' }, 'error', '连接失败', /DeepSeek.*测试未通过/]]) {
    const status = getModelStatus({ getCurrentActiveProvider: () => provider, haveProvidersLoaded: () => loaded,
      hasProviderReadError: () => failed, getActiveProviderCheck: () => check,
      getActive: () => ({ settings: { voiceProfileId: 7 } }), getVoiceProfiles: () => [{ id: 7, name: '芳乃' }] });
    assert.deepEqual([status.state, status.label], [state, label]);
    assert.match(status.title, title);
    if (check) assert.equal(status.connection, check);
  }
});

test('the connection test compares the typed model name with the listed ones', () => {
  for (const [name, models, ok, words] of [['', null, true, /成功连接/], ['', ['a', 'b'], true, /2 个可用模型/],
    ['gpt', ['gpt'], true, /gpt 就绪/], ['gemini', ['models/gemini'], true, /就绪/], ['qwen', ['qwen:latest'], true, /就绪/],
    ['gpt', [], false, /没有返回模型列表/], ['Gemini', ['models/gemini'], false, /应写成「gemini」.*大小写/],
    ['QWEN', ['qwen:latest'], false, /应写成「qwen:latest」/], ['x', ['a', 'b', 'c', 'd'], false, /没有「x」.*a、b、c…/]]) {
    const result = describeProviderModelCheck(name, models);
    assert.equal(result.ok, ok);
    assert.match(result.title + result.body, words);
  }
  assert.deepEqual(chatModelsIn(['qwen3', ' qwen3 ', 'bge-m3', 'nomic-embed-text', 'whisper-1', '', null]), ['qwen3']);
  assert.deepEqual(chatModelsIn(null), []);
  const nothing = { title: '连通性测试未通过', guidance: '连接失败，请检查网络或参数配置。' };
  assert.deepEqual([formatProviderDiagnostic(), formatProviderDiagnostic({ summary_zh: ' ' })], [nothing, nothing]);
  const full = { summary_zh: 'A', error_title: 'B', action_zh: 'C', message: 'D' };
  assert.deepEqual(formatProviderDiagnostic(full), { title: 'A', guidance: 'C' });
  assert.deepEqual(formatProviderDiagnostic({ error_title: 'B', message: 'D' }), { title: 'B', guidance: 'D' });
});

test('provider presets fall back from the server to the built-in list', () => {
  assert.equal(resolvePresetCapabilities({ providerId: 'custom' }).requires_api_key, false);
  assert.equal(resolvePresetCapabilities({ providerId: 'openai' }).requires_api_key, true);
  const preset = resolvePresetCapabilities({ providerId: 'custom',
    builtinPreset: { requires_api_key: true, default_reasoning_effort: 'high', name: 'S' },
    legacyPreset: { default_reasoning_effort: 'low', name: 'L', preset_models: ['a'] },
    fallbackPreset: { name: 'F', default_base_url: 'u' } });
  assert.deepEqual(preset, { requires_api_key: true, default_reasoning_effort: 'high', name: 'L', description: '',
    default_base_url: 'u', default_chat_model: '', preset_models: ['a'] });
});

test('the update check says which version there is and how to get it', () => {
  const versions = { current_version: '3.11.1', latest_version: '3.12.0' };
  for (const [data, tag, words] of [[null, '未检查', /检查新版本/], [{ error: '超时' }, '检查受阻', /超时.*前往下载页/],
    [{ ...versions, has_update: true, current_branch: 'portable' }, '发现新版本 v3.12.0', /windows-x64/],
    [{ ...versions, has_update: true, current_branch: 'main' }, '发现新版本 v3.12.0', /git pull/],
    [versions, '已是最新', /v3\.11\.1/], [{ current_version: '3.11.1', current_branch: 'portable' }, '便携版', /下载页/],
    [{ current_version: '3.11.1' }, '本地版本', /下载页/]]) {
    const status = formatUpdateStatus(data);
    assert.equal(status.tagText, tag);
    assert.match(status.desc, words);
  }
});

test('reading settings outside their range are refused with the name of the field', () => {
  for (const [key, raw, value, name] of [['advBlink', 'false', false], ['advBlink', true, true],
    ['advPlayerName', '阿树', '阿树'],
    ['advWindowOpacity', ' 40 ', 40], ['advWindowOpacity', '101', null, '窗口不透明度'], ['advBlink', 'x', null, '眨眼动画'],
    ['advTextIntervalMs', '', null, '逐字间隔（毫秒）'], ['advAutoMode', 'x', null, '自动播放模式']]) {
    assert.deepEqual(validateAdvField(key, raw, DEFAULT_SESSION_SETTINGS),
      name ? { valid: false, error: `「${name}」填写有误，请重新输入。` } : { valid: true, value });
  }
  assert.match(validateAdvLanguages('zh', 'zh'), /不能相同/);
  assert.equal(validateAdvLanguages('zh', 'ja'), null);
});
