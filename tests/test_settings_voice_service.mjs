// 设置中心 → 语音服务: edits save themselves, in order, and never overwrite what was not edited here.
import assert from 'node:assert/strict';
import test from 'node:test';
import * as settings from '../frontend/src/controllers/global_settings.js';
import { sovitsUrlOverrideNotice } from '../frontend/src/controllers/settings_draft_store.js';
import { flush, offline, refuse, settingsPage } from './helpers/settings_page.mjs';

const LOAD = 'GET /api/config';
const SAVE = 'POST /api/config';
const FOLDER = 'PUT /api/system/sovits-directory';
const BROWSE = 'POST /api/voice/browse-file';
const RESTART = 'POST /api/system/restart_sovits';
const voicePage = (t, options = {}) => settingsPage(t, { tab: 'inference', ...options });
const refuseChineseColon = (body, next) => (/：/.test(body.gpt_sovits_url || '')
  ? refuse('语音引擎地址格式无效：地址里有中文标点「：」') : next());

test('a finished edit is stored at once and sends only that field', async t => {
  const { dom, server, ...p } = await voicePage(t, { config: {} });
  const values = () => ['gParamSovitsUrl', 'gPrecision', 'gVoiceKeep', 'gAudioRetention'].map(id => dom[id].value);
  assert.deepEqual(values(), ['http://127.0.0.1:9880', 'auto', '7', 30]);
  await p.edit('gAudioRetention', '60');
  // Another tab or the phone saves other fields after this page read them.
  server.config.gpt_sovits_url = 'http://192.168.1.20:9880';
  server.config.inference_precision = 'cpu';
  await p.edit('gVoiceKeep', '0');
  assert.deepEqual(server.sent(SAVE), [{ audio_retention_minutes: 60 }, { voice_keep_days: 0 }]);
  assert.deepEqual(values(), ['http://192.168.1.20:9880', 'cpu', '0', 60]);
  await p.edit('gParamSovitsUrl', '');
  assert.deepEqual(server.sent(SAVE)[2], { gpt_sovits_url: 'http://127.0.0.1:9880' });
  assert.deepEqual(p.toasts(), ['success: 语音服务设置已自动保存']);
});

test('an edit made while a save runs is saved right after it, even if that save fails', async t => {
  const { server, ...p } = await voicePage(t);
  for (const failure of [undefined, refuse('格式错误')]) {
    p.forget();
    const answer = server.hold(SAVE);
    await p.edit('gAudioRetention', '45');
    await p.edit('gAudioRetention', '60');
    await answer(failure);
    assert.deepEqual(server.sent(SAVE).map(body => body.audio_retention_minutes), [45, 60]);
    assert.equal(server.config.audio_retention_minutes, 60);
    assert.deepEqual(p.toasts(), [...(failure ? ['error: 自动保存失败: 格式错误'] : []), 'success: 语音服务设置已自动保存']);
  }
  // A model being saved holds the config; the edit waits for it instead of getting lost.
  const answer = server.hold('POST /api/providers');
  const saving = settings.handleActivateProvider();
  await p.edit('gVoiceKeep', '30');
  assert.equal(server.config.voice_keep_days, 7);
  answer();
  await saving;
  await p.tick(300);
  assert.equal(server.config.voice_keep_days, 30);
});

test('nothing is written before the stored settings were read', async t => {
  const before = server => { server.on[LOAD] = () => refuse('后端正在重启', 503); };
  const { dom, server, ...p } = await voicePage(t, { before });
  assert.equal(dom.gConfigError.textContent, '后端正在重启');
  assert.equal(dom.gConfigError.classList.contains('hidden'), false);
  await p.edit('gParamSovitsUrl', 'http://10.0.0.2:9880');
  assert.match(p.toasts()[0], /自动保存失败：尚未读取到当前配置/);
  await settings.saveGlobalConfig();
  await flush();
  assert.match(p.toasts().at(-1), /保存会用默认值覆盖已有设置/);
  assert.equal(server.sent(SAVE).length, 0);

  // An edit that finishes while the first read is still running is saved once the read is done.
  delete server.on[LOAD];
  const answer = server.hold(LOAD);
  await p.edit('gAudioRetention', '90');
  assert.equal(server.sent(SAVE).length, 0);
  await answer();
  assert.deepEqual(server.sent(SAVE), [{ gpt_sovits_url: 'http://10.0.0.2:9880', audio_retention_minutes: 90 }]);
  assert.equal(dom.gConfigError.classList.contains('hidden'), true);
});

test('a refused address is dropped when the settings close, also while its save still runs', async t => {
  const { dom, server, ...p } = await voicePage(t, { before: server => { server.on[SAVE] = refuseChineseColon; } });
  for (const closeFirst of [false, true]) {
    p.forget();
    const answer = server.hold(SAVE);
    await p.edit('gParamSovitsUrl', 'http://192.168.1.20：9880');
    if (closeFirst) await p.close();
    await answer();
    if (!closeFirst) await p.close();
    assert.match(p.toasts().at(-1), /自动保存失败: 语音引擎地址格式无效/);
    await p.open();
    assert.equal(dom.gParamSovitsUrl.value, 'http://127.0.0.1:9880');
    await p.edit('gAudioRetention', '60');
    assert.deepEqual(server.sent(SAVE).at(-1), { audio_retention_minutes: 60 });
  }
});

test('a retention time that is not 1 to 10080 whole minutes saves nothing', async t => {
  const { server, ...p } = await voicePage(t);
  p.type('gSovitsDirectory', 'D:/engine');
  for (const value of ['-5', '0', '', '1.5', '10081']) {
    p.forget();
    await p.edit('gAudioRetention', value);
    await p.click('gTgSave');
    assert.match(p.toasts().join(), /「临时语音保留时间」请填 1 到 10080 之间的整数分钟/, value);
    assert.equal(server.calls.length, 0);
  }
});

test('the save button stores the page, but no model draft', async t => {
  const { dom, server, ...p } = await voicePage(t);
  await p.edit('gProvider', 'deepseek');
  p.type('gChatModel', 'model-draft');
  p.type('gAudioRetention', '45');
  const answer = server.hold(SAVE);
  await p.click('gTgSave');
  assert.deepEqual(p.disabled('gTgSave', 'gProviderActivate'), [true, true]);
  p.type('gAudioRetention', '60');
  await answer();
  assert.deepEqual(server.sent(SAVE), [{ gpt_sovits_url: 'http://127.0.0.1:9880', inference_precision: 'auto',
    voice_keep_days: 7, audio_retention_minutes: 45 }]);
  assert.equal(dom.gAudioRetention.value, '60');
  assert.deepEqual(p.toasts(), ['success: 之前的配置已保存；当前修改尚未保存。']);
  await p.click('gTgSave');
  assert.equal(server.config.audio_retention_minutes, 60);
  assert.equal(p.toasts().at(-1), 'success: 全局配置已保存');
  assert.equal(server.calls.some(call => call.key.startsWith('POST /api/providers')), false);
  assert.deepEqual([dom.gProvider.value, dom.gChatModel.value], ['deepseek', 'model-draft']);
  assert.equal(settings.getCurrentActiveProvider().id, 'openai');
});

test('a lost or failed answer is checked by reading once, never by saving again', async t => {
  const { server, ...p } = await voicePage(t);
  for (const [stored, answer, toast] of [
    [true, offline(), /^success: 语音服务设置已自动保存$/],
    [true, refuse('x', 500), /^success: 语音服务设置已自动保存$/],
    [false, offline(), /error: 自动保存失败: 无法连接本机服务/],
    [false, refuse('数值无效', 422), /error: 自动保存失败: 数值无效/],
  ]) {
    server.config.voice_keep_days = 7;
    p.forget();
    server.on[SAVE] = (_body, next) => { if (stored) next(); return answer; };
    await p.edit('gVoiceKeep', '90');
    assert.equal(server.sent(SAVE).length, 1);
    assert.match(p.toasts().join(), toast);
    await p.close();
    await p.open();
  }
});

test('restoring the defaults asks first and stores them at once', async t => {
  const config = { inference_precision: 'fp32', audio_retention_minutes: 120, voice_keep_days: 0 };
  const { dom, server, ...p } = await voicePage(t, { config });
  globalThis.confirm = () => false;
  await p.click('gResetBtn');
  assert.equal(server.calls.length, 0);
  globalThis.confirm = () => true;
  await p.click('gResetBtn');
  assert.deepEqual(server.config, { inference_precision: 'auto', audio_retention_minutes: 30, voice_keep_days: 7 });
  assert.deepEqual([dom.gPrecision.value, dom.gAudioRetention.value, dom.gVoiceKeep.value], ['auto', 30, '7']);
});

test('an address that the environment or .env overrides is not reported as in effect', async t => {
  const { server, ...p } = await voicePage(t);
  const notice = (wanted, effective, source) => sovitsUrlOverrideNotice({ gpt_sovits_url: wanted },
    { effective_sovits_url: effective, effective_sovits_source: source });
  for (const [source, where] of [['env', /系统环境变量/], ['dotenv', /\.env 文件/]]) {
    p.forget();
    server.on[SAVE] = () => ({ effective_sovits_url: 'http://192.168.1.50:9880', effective_sovits_source: source });
    await p.edit('gParamSovitsUrl', 'http://127.0.0.1:9881');
    assert.match(p.toasts()[0], /^info: 设置已保存，但语音服务地址未生效.*192\.168\.1\.50:9880.*127\.0\.0\.1:9881/);
    assert.match(p.toasts()[0], where);
    await p.click('gTgSave');
    assert.match(p.toasts().at(-1), /未生效/);
  }
  for (const [wanted, effective, source] of [
    ['http://127.0.0.1:9881', 'http://127.0.0.1:1', 'db'], ['HTTP://LOCALHOST:9880/', 'http://localhost:9880', 'env'],
    ['http://192.168.1.50', 'http://192.168.1.50:9880', 'env'], ['https://a.test', 'https://a.test:443/', 'env'],
    ['', 'http://a.test', 'env'], ['ftp://a', 'ftp://a/', 'env'], ['not an address', 'not an address', 'env'],
  ]) assert.equal(notice(wanted, effective, source), '', wanted);
  assert.match(notice('http://192.168.1.50:80', 'http://192.168.1.50:9880', 'env'), /未生效/);
});

test('the calculation mode saves itself, and the last choice wins', async t => {
  const { dom, server, ...p } = await voicePage(t);
  const first = server.hold(SAVE);
  await p.edit('gPrecision', 'fp16');
  await p.edit('gPrecision', 'cpu');
  assert.equal(server.sent(SAVE).length, 1, 'writes wait for each other');
  await first();
  assert.deepEqual(server.sent(SAVE), [{ inference_precision: 'fp16' }, { inference_precision: 'cpu' }]);
  assert.deepEqual(p.toasts(), ['info: 已保存计算方式：CPU 稳定模式 (免显存)。在「运行状态」启动或重启 SoVITS 引擎后生效。']);
  // Saved, so a later choice from another tab shows up here.
  server.config.inference_precision = 'fp32';
  await settings.loadGlobalConfig();
  assert.equal(dom.gPrecision.value, 'fp32');
  // A settings read that started before the save must not bring the old mode back.
  const old = server.hold(LOAD, { stale: true });
  const loading = settings.loadGlobalConfig();
  await p.edit('gPrecision', 'cpu');
  old();
  await loading;
  assert.equal(dom.gPrecision.value, 'cpu');

  server.status = { hardware: { gpu_available: false } };
  await p.open('dashboard');
  p.forget();
  await p.edit('gPrecision', 'fp32');
  assert.match(p.toasts()[0], /^warning: 已保存计算方式：FP32 单精度。本机未检测到 NVIDIA 显卡/);
  server.on[SAVE] = () => refuse('磁盘空间不足', 507);
  await p.edit('gPrecision', 'auto');
  assert.match(p.toasts().at(-1), /error: 计算方式尚未保存：磁盘空间不足。当前选择已保留/);
  assert.equal(dom.gPrecision.value, 'auto');
});

test('a restart waits for earlier saves and is not sent when they fail', async t => {
  const { dom, server, ...p } = await voicePage(t);
  const answer = server.hold(SAVE);
  await p.edit('gPrecision', 'cpu');
  const restarting = settings.handleRestartSovits('fp32');
  await flush();
  assert.equal(server.sent(RESTART).length, 0);
  answer();
  await restarting;
  assert.deepEqual(server.sent(RESTART), [{ precision: 'fp32' }]);
  assert.deepEqual([dom.gPrecision.value, server.config.inference_precision], ['fp32', 'fp32']);

  // Choosing while the restart is being asked for keeps the newer choice.
  const started = server.hold(RESTART);
  const second = settings.handleRestartSovits('fp16');
  await p.edit('gPrecision', 'cpu');
  started();
  await second;
  await flush();
  assert.deepEqual([dom.gPrecision.value, server.config.inference_precision], ['cpu', 'cpu']);

  p.forget();
  const lost = server.hold(SAVE);
  await p.edit('gPrecision', 'fp16');
  await p.edit('gPrecision', 'fp32');
  const blocked = settings.handleRestartSovits();
  lost(offline());
  await blocked;
  await flush();
  assert.deepEqual([server.sent(SAVE).length, server.sent(RESTART).length], [1, 0]);
  assert.match(p.toasts().join(), /此前的设置保存尚未完成，当前操作没有发送/);
  await p.click('gTgSave');
  assert.equal(server.config.inference_precision, 'fp32', 'a new save works again');
});

test('allowing local model services saves itself, or goes back to the confirmed choice', async t => {
  const { dom, server, ...p } = await settingsPage(t);
  const box = dom.gAllowPrivateEndpoints;
  const tick = async value => { box.checked = value; box.dispatchEvent({ type: 'change' }); await flush(); };
  assert.equal(box.checked, false);
  const answer = server.hold(SAVE);
  await tick(true);
  assert.equal(box.disabled, true);
  await p.click('gProviderTest');
  await p.click('gProviderActivate');
  await settings.savePrivateEndpointPreference();
  assert.equal(server.calls.length, 1, 'testing and saving wait for the choice');
  assert.match(p.toasts()[0], /正在保存模型连接范围/);
  await answer();
  assert.deepEqual([server.sent(SAVE), box.disabled], [[{ allow_private_llm_endpoints: true }], false]);
  assert.match(dom.gPrivateEndpointsStatus.textContent, /^已保存：允许/);

  server.on[SAVE] = () => refuse('配置目录不可写');
  await tick(false);
  assert.equal(box.checked, true);
  assert.match(dom.gPrivateEndpointsStatus.textContent, /尚未确认保存.*配置目录不可写/);
  // A read that began before the choice must not undo it.
  delete server.on[SAVE];
  const old = server.hold(LOAD, { stale: true });
  const loading = settings.loadGlobalConfig();
  await tick(false);
  assert.match(dom.gPrivateEndpointsStatus.textContent, /^已保存：尚未允许/);
  server.config.allow_private_llm_endpoints = true;
  old();
  await loading;
  assert.equal(box.checked, false);
});

test('the engine folder is stored after typing or picking it', async t => {
  let saved = 0;
  const callbacks = { onSovitsDirectorySaved: () => { saved += 1; } };
  const { dom, server, ...p } = await voicePage(t, { directory: 'D:/old', callbacks });
  const status = () => dom.gSovitsDirectoryStatus.textContent;
  assert.deepEqual([dom.gSovitsDirectory.value, status()], ['D:/old', '引擎目录有效']);
  p.type('gSovitsDirectory', 'D:/typed');
  assert.match(status(), /离开输入框后自动保存/);
  p.type('gSovitsDirectory', 'D:/old');
  assert.equal(status(), '引擎目录有效', 'typed back to the stored folder');
  await p.edit('gSovitsDirectory', 'D:/typed');
  assert.deepEqual([server.directory, saved, status()], ['D:/typed', 1, '引擎目录有效']);
  assert.match(p.toasts()[0], /success: 引擎目录已保存/);

  server.on[BROWSE] = body => ({ selected_path: `${body.initial_dir}/picked` });
  await p.click('gBrowseSovitsDirectory');
  assert.equal(server.directory, 'D:/typed/picked');
  await p.edit('gSovitsDirectory', '');
  await p.click('gSaveSovitsDirectory');
  for (const [answer, shown, message] of [
    [{ selected_path: 'D:/typed/picked' }, status, /与当前目录一致/],
    [{ selected_path: '' }, status, /与当前目录一致/],
    [{ picker_unavailable: true }, () => p.toasts().at(-1), /无法打开文件夹选择窗口/],
    [offline(), () => p.toasts().at(-1), /无法选择文件夹：无法连接本机服务.*也可直接粘贴/],
  ]) {
    server.on[BROWSE] = () => answer;
    await p.click('gBrowseSovitsDirectory');
    assert.match(shown(), message);
    assert.equal(dom.gBrowseSovitsDirectory.disabled, false);
  }
  assert.equal(server.sent(FOLDER).length, 2, 'an emptied box, the same folder or a cancelled picker saves nothing');

  // Leaving the box and pressing 保存 is one save; a folder typed meanwhile is saved next.
  server.calls.length = 0;
  const answer = server.hold(FOLDER);
  await p.edit('gSovitsDirectory', 'D:/a');
  assert.equal(dom.gSaveSovitsDirectory.disabled, true);
  const saving = settings.saveGlobalConfig();
  await p.edit('gSovitsDirectory', 'D:/b');
  answer();
  await saving;
  await flush();
  assert.deepEqual(server.sent(FOLDER), [{ directory: 'D:/a' }, { directory: 'D:/b' }]);
  assert.deepEqual([dom.gSovitsDirectory.value, dom.gSaveSovitsDirectory.disabled], ['D:/b', false]);
  server.on['GET /api/system/sovits-directory'] = () => refuse('数据库忙', 503);
  await settings.loadGlobalConfig();
  await flush();
  assert.match(status(), /读取目录失败：数据库忙/);
});

test('the save button stores an edited folder first and stops when it is refused', async t => {
  const { dom, server, ...p } = await voicePage(t);
  p.type('gSovitsDirectory', 'D:/engine');
  await p.click('gTgSave');
  assert.deepEqual(server.calls.filter(call => /PUT|POST/.test(call.key)).map(call => call.key), [FOLDER, SAVE]);
  p.forget();
  server.on[FOLDER] = () => refuse('所选文件夹需包含 api_v2.py。');
  p.type('gSovitsDirectory', 'D:/incomplete');
  await p.click('gTgSave');
  assert.equal(server.sent(SAVE).length, 0);
  assert.match(p.toasts().join(), /^error: 保存目录失败：所选文件夹需包含 api_v2\.py/);
  assert.deepEqual([dom.gSovitsDirectory.value, dom.gTgSave.disabled], ['D:/incomplete', false]);
});

for (const [state, usable, starts] of [['unavailable', true, true], ['failed', true, true], ['ready', true, false],
  ['starting', true, false], ['unavailable', false, false]]) {
  test(`saving a folder (complete: ${usable}) ${starts ? 'starts' : 'leaves'} an engine that is ${state}`, async t => {
    const engine = { state, ready: state === 'ready', message: state };
    const { dom, server, doc, ...p } = await voicePage(t, { engine });
    server.on[FOLDER] = body => ({ ...body, valid: true, runtime_available: usable });
    await p.edit('gSovitsDirectory', 'D:/engine');
    assert.equal(server.sent(RESTART).length, starts ? 1 : 0);
    assert.equal(p.tab(), starts ? 'dashboard' : 'inference');
    if (starts) return;
    // The notice outlives the window and leads to the start button.
    await p.close();
    p.shown.at(-1).querySelector('button').click();
    assert.equal(dom.globalModal.hidden, false);
    assert.equal(p.tab(), 'dashboard');
    assert.equal(doc.activeElement, dom.gBtnRestartSovits);
    assert.equal(server.sent(RESTART).length, 0);
  });
}
