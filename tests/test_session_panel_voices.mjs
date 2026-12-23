// 「角色与会话」: loading a chat's voice, making and deleting voices, rescanning packs, choosing weights.
import assert from 'node:assert/strict';
import test from 'node:test';
import { state } from '../frontend/src/store.js';
import { modelFileLabels } from '../frontend/src/controllers/voice_custom.js';
import { all, deferred, enter, fire, openPanel, panel, reply, settle, textOf } from './helpers/session_panel.mjs';

const SAVE = 'POST /api/chat/sessions';
const SWITCH = 'POST /api/voice/switch';
const CREATE = 'POST /api/voice/profiles';
const DELETE_2 = 'DELETE /api/voice/profiles/2';
const SCAN = 'GET /api/voice/scan-models';
const cast = () => [{ id: 1, name: '芳乃' }, { id: 2, name: '丛雨' }, { id: 3, name: '茉子' }];
const files = (...paths) => paths.map((path) => ({ path, name: path.split(/[\\/]/).at(-1) }));
const models = {
  gpt_weights: files('C:\\app\\characters\\star\\mine.ckpt', 'D:\\GPT\\GPT_weights\\b.ckpt'),
  sovits_weights: files('D:\\GPT\\SoVITS_weights\\a.pth', 'D:\\GPT\\SoVITS_weights_v4\\k.pth'),
  audio_files: files('/refs/a.wav', '/refs/b.wav'),
};

test('saving a new character closes at once, and the last choice is the voice that ends up loaded', async (t) => {
  const first = deferred();
  const h = await openPanel(t, { voices: cast(), active: 1, bound: 1, settings: { advOutfit: 'casual' }, routes: {
    [SWITCH]: ({ profile_id: id }) => (id === 2 ? first.promise : { profile: `#${id}` }),
  } });
  for (const [index, id] of [2, 3, 1].entries()) {
    await h.pick(id);
    await h.save();
    assert.equal(h.closed, index + 1, 'the panel does not wait for the engine');
    await h.open();
  }
  assert.equal(h.toasts[0].msg, '已换上「丛雨」。');
  assert.equal(h.sent(SAVE)[0].settings.advOutfit, '', 'an outfit belongs to the character before');
  first.resolve({ profile: '丛雨' });
  await settle();
  assert.deepEqual(h.sent(SWITCH).map((body) => body.profile_id), [2, 1], 'a choice replaced while waiting is skipped');
  assert.equal(h.voice.getActiveProfileId(), 1);
  assert.equal(h.dom.sVoiceActive.textContent, '语音已加载：芳乃');

  const late = deferred();
  h.routes[SWITCH] = () => late.promise;
  h.other.settings.voiceProfileId = 3;
  const switching = h.voice.ensureSessionVoice(h.session);
  await settle();
  state.activeId = h.other.id;
  late.resolve({ profile: '丛雨' });
  await switching;
  assert.equal(h.toasts.some(({ msg }) => msg.startsWith('已切换音色')), false, 'an answer for the chat before is dropped');
  await h.voice.ensureSessionVoice(h.other);
  assert.equal(h.voice.getActiveProfileId(), 3);
  assert.equal(h.toast().msg, '已切换音色：丛雨');
});

for (const [name, status, detail, button, message = detail, bound = 2, active = null] of [
  ['an engine that is not ready', 502, '语音模型尚未加载。', '检查运行状态', '语音引擎还没准备好，现在只有文字、没有声音'],
  ['an engine that takes too long', 'REQUEST_TIMEOUT', '', '检查运行状态', '切换音色等待超时'],
  ['a reason the engine gave', 502, '语音引擎显存不足，无法加载模型。请到「运行状态」重启引擎。', '检查运行状态'],
  ['too little memory', 503, '系统空闲内存不足（0.62 GB < 1.50 GB）。请关闭占内存的程序后重试。', undefined],
  ['weights of another engine', 502, '角色模型权重与当前引擎版本不匹配。请在「设置中心 → 语音服务」改选引擎目录。', '去语音服务'],
  ['missing voice files', 502, '找不到角色「丛雨」的语音文件。可以到「设置中心 → 角色与会话」重新选择角色。', '去选择角色'],
  ['a choice that was not stored', 500, { message: '没有记住这次选择', error_code: 'VOICE_PROFILE_SAVE_FAILED' }, '重新选择音色',
    '没有记住这次选择'],
  ['a voice deleted elsewhere', 404, 'Not found', '选择音色', '这个会话绑定的音色已被删除，原选择已保留', 9, 1],
]) {
  test(`a failed voice switch explains ${name}`, async (t) => {
    const opened = [];
    const open = (label) => () => opened.push(label);
    const h = panel(t, { voices: cast(), bound, isVoiceEnabled: () => true, onOpenEngineStatus: open('检查运行状态'),
      onOpenVoiceSettings: open('去语音服务'), onOpenSessionSettings: open(button) });
    h.routes[SWITCH] = () => {
      if (Number(status)) return reply(status, { detail });
      throw Object.assign(new Error(), { code: status });
    };
    await h.voice.ensureSessionVoice(h.session);
    assert.equal(h.toasts.length, 1);
    assert.ok(h.toast().msg.startsWith(message), h.toast().msg);
    h.toast().button?.click();
    assert.deepEqual([h.toast().button?.textContent, opened], [button, button ? [button] : []]);
    assert.deepEqual([h.voice.getActiveProfileId(), h.session.settings.voiceProfileId], [active, bound]);
  });
}

test('after a failed switch no voice is shown as loaded until the engine is up or that voice is gone', async (t) => {
  let down = true;
  const h = panel(t, { voices: cast(), active: 2, bound: 2, isVoiceEnabled: () => false, routes: {
    [SWITCH]: ({ profile_id: id }) => (down && id === 2 ? reply(502, {}) : { profile: '丛雨' }),
    [DELETE_2]: () => { Object.assign(h, { voices: [cast()[0]], active: 1 }); },
  } });
  await h.voice.ensureSessionVoice(h.session);
  assert.deepEqual(h.toasts, [], 'with voice off this is no news');
  await h.open();
  assert.equal(h.dom.sVoiceActive.textContent, '');
  assert.equal(h.options().some((label) => label.includes('语音已加载')), false);
  down = false;
  await h.voice.retryFailedSessionVoice();
  assert.equal(h.voice.getActiveProfileId(), 2);
  assert.equal(h.voice.retryFailedSessionVoice(), undefined, 'nothing failed any more');
  down = true;
  await h.voice.ensureSessionVoice(h.session);
  h.redraws = 0;
  await h.press('sVoiceDelete');
  assert.deepEqual([h.voice.getActiveProfileId(), h.dom.sVoiceActive.textContent], [1, '语音已加载：芳乃']);
  assert.equal(h.options()[1], '芳乃（语音已加载）');
  assert.ok(h.redraws > 0);
});

async function customForm(t, routes) {
  const h = panel(t, { voices: cast(), routes: { [SCAN]: () => models, ...routes } });
  h.dom.sCvName.value = '新音色';
  h.dom.sCvPromptText.value = ' こんにちは ';
  await h.open();
  await h.pick('__custom__');
  return h;
}

test('a custom voice is made once and used by the chat it was started in', async (t) => {
  const made = deferred();
  const h = await customForm(t, { [CREATE]: () => made.promise });
  h.dom.sCvGpt.value = models.gpt_weights[1].path;
  h.dom.sCvLang.value = 'zh';
  h.dom.sSystem.value = '新人设';
  await h.press('sCvCreate');
  await h.press('sCvCreate');
  state.activeId = h.other.id;
  h.voices.push({ id: 7, name: '新音色' });
  made.resolve({ id: 7, name: '新音色' });
  await settle();
  assert.deepEqual(h.sent(CREATE), [{
    name: '新音色', gpt_weights_path: models.gpt_weights[1].path, sovits_weights_path: models.sovits_weights[0].path,
    ref_audio_path: '/refs/a.wav', prompt_text: 'こんにちは', prompt_lang: 'zh', text_lang: 'ja', system_prompt: '新人设',
  }]);
  assert.deepEqual([h.session.settings.voiceProfileId, h.other.settings.voiceProfileId], [7, null]);
  assert.deepEqual([h.sent(SAVE)[0].id, h.sent(SAVE)[0].voice_profile_id], [h.session.id, 7]);
  assert.equal(h.toast().msg, '音色「新音色」已创建，已绑定到「这个会话」');

  h.routes[SAVE] = () => reply(500, {});
  await h.press('sCvCreate');
  assert.deepEqual([h.dom.sVoice.value, h.other.settings.voiceProfileId], ['7', 7]);
  assert.deepEqual(h.sent(SWITCH), [{ profile_id: 7 }]);
  assert.ok(h.toasts.some(({ msg }) => msg.includes('会话绑定尚未同步到本机服务')));
});

test('a custom voice with something missing or refused keeps the form and says why', async (t) => {
  let detail = '本机磁盘空间不足，数据没能保存。';
  const h = await customForm(t, { [CREATE]: () => reply(500, { detail }) });
  for (const [id, value, message] of [
    ['sCvName', '', /请填写音色名称/], ['sCvName', '名'.repeat(101), /「音色名称」最多 100 字/],
    ['sCvRef', '', /必须选择参考音频/], ['sCvPromptText', '', /必须填写参考音频里说的话/],
    ['sCvPromptText', 'あ'.repeat(501), /「参考音频里说的话」最多 500 字，现在有 501 字/],
    ['sSystem', '设'.repeat(20001), /「角色人设」最多 20000 字/],
  ]) {
    const before = h.dom[id].value;
    h.dom[id].value = value;
    await h.press('sCvCreate');
    assert.match(h.toast().msg, message);
    h.dom[id].value = before;
  }
  assert.deepEqual(h.sent(CREATE), []);
  await h.press('sCvCreate');
  assert.equal(h.toast().msg, detail);
  detail = 'SQLite disk I/O error';
  await h.press('sCvCreate');
  assert.match(h.toast().msg, /^音色创建失败：当前输入已保留/);
  assert.deepEqual([h.dom.sCvName.value, h.dom.sCvCreate.disabled], ['新音色', false]);
});

test('the file lists keep a choice, never swap a missing file silently, and read again after a change', async (t) => {
  const h = await customForm(t);
  const gpt = h.dom.sCvGpt;
  const rescan = async (answer) => {
    h.voice.invalidateScannedModels();
    h.routes[SCAN] = answer;
    await h.voice.populateScanOptions();
  };
  gpt.value = models.gpt_weights[1].path;
  await Promise.all([h.voice.populateScanOptions(), h.voice.populateScanOptions()]);
  assert.deepEqual([gpt.value, h.sent(SCAN).length], [models.gpt_weights[1].path, 1]);
  await rescan(() => reply(503, {}));
  assert.match(h.toast().msg, /模型扫描失败，已有选择已保留/);
  assert.equal(gpt.value, models.gpt_weights[1].path);
  await rescan(() => ({ gpt_weights: models.gpt_weights.slice(0, 1), hidden: { gpt_weights: 120 } }));
  assert.equal(gpt.value, '');
  assert.match(h.options('sCvGpt')[0], /原选文件未扫描到/);
  assert.match(h.options('sCvGpt').at(-1), /还有 120 个没列出，只显示前 1 个/);
  // The engine folder changed while a scan was running: its old files must not come back.
  const old = deferred();
  const stale = rescan(() => old.promise);
  await rescan(() => models);
  old.resolve({ gpt_weights: files('/old.ckpt') });
  await stale;
  assert.equal(h.options('sCvGpt').some((label) => label.includes('old')), false);
  assert.deepEqual(modelFileLabels(files('/a/丛雨/x.ckpt', '/b/茉子/x.ckpt', '/c/丛雨/x.ckpt', '/x/solo.ckpt')),
    ['/a/丛雨/x.ckpt', '茉子 / x.ckpt', '/c/丛雨/x.ckpt', 'solo.ckpt']);
});

test('deleting a voice asks first, unbinds its chats in place and says where the pack folder went', async (t) => {
  const h = await openPanel(t, { voices: [...cast(), { id: 5, name: '栞', is_builtin: true, text_only: true }], bound: 2,
    settings: { advOutfit: 'casual' }, routes: { [DELETE_2]: () => reply(500, { detail: 'disk I/O error' }) } });
  for (const [id, ...state] of [['', true, false], ['__custom__', true, false], [5, true, true], [2, false, false]]) {
    await h.pick(id);
    assert.deepEqual([h.dom.sVoiceDelete.disabled, h.dom.sVoiceDelete.hidden], state);
  }
  h.answer = () => false;
  await h.press('sVoiceDelete');
  assert.match(h.asked[0], /「丛雨」.*记忆、好感、日记会留着/);
  assert.equal(h.sent(DELETE_2).length, 0);
  h.answer = () => true;
  await h.press('sVoiceDelete');
  assert.match(h.toast().msg, /^音色删除失败：该音色已被保留/);
  assert.equal(h.session.settings.voiceProfileId, 2);
  h.routes[DELETE_2] = () => {
    h.voices = h.voices.filter((p) => p.id !== 2);
    return { moved_to: 'data/deleted_characters/b' };
  };
  h.other.settings.voiceProfileId = 2;
  await h.press('sVoiceDelete');
  for (const { settings, updatedAt } of [h.session, h.other]) {
    assert.deepEqual([settings.voiceProfileId, settings.advOutfit, updatedAt], [null, '', 1000]);
  }
  assert.deepEqual(h.sent(SAVE), [], 'the server already unbound its copy');
  assert.deepEqual(h.reloaded, [[2]]);
  assert.match(h.toast().msg, /^音色「丛雨」已删除，并解除了 2 个会话的绑定。角色包文件夹已移到「data\/deleted_characters\/b」/);
});

test('扫描 keeps an unsaved persona, picks up an edited pack and reports the result', async (t) => {
  let found = { discovered_count: 3 };
  const h = await openPanel(t, { voices: cast(), bound: 1, routes: { 'POST /api/characters/rescan': () => found } });
  h.voices = [{ id: 1, name: '芳乃', system_prompt: '包里改过' }, { id: 2, name: '丛雨', system_prompt: '新的' }];
  await h.press('sVoiceRescan');
  assert.deepEqual([h.dom.sSystem.value, h.toast().msg, h.reloaded], ['包里改过', '已扫描并同步 3 个角色包', [null]]);
  await h.pick(2);
  h.dom.sSystem.value = '草稿';
  h.voices = h.voices.slice(0, 1);
  h.warning = '角色包「坏包」不合格：缺少参考音频';
  found = { discovered_count: 1, catalog_warning: h.warning };
  await h.press('sVoiceRescan');
  assert.deepEqual([h.dom.sVoice.value, h.dom.sSystem.value], ['2', '草稿']);
  assert.match(h.options().at(-1), /人设草稿已保留/);
  assert.deepEqual([h.toast().msg, h.toast().kind], [h.warning, 'error']);
  const shown = h.toasts.length;
  await h.voice.ensureSessionVoice(h.other, { silent: true });
  assert.equal(h.toasts.length, shown, 'the same warning is not repeated on every message');
  for (const [detail, message] of [
    ['角色包 ID 重复：ann', '扫描角色包失败：角色包 ID 重复：ann'],
    ['disk I/O error', '扫描角色包失败：现有角色包列表保持不变，请检查角色包目录后重试'],
  ]) {
    found = reply(500, { detail: `扫描角色包失败: ${detail}` });
    await h.press('sVoiceRescan');
    assert.deepEqual([h.toast().msg, h.dom.sVoiceRescan.disabled], [message, false]);
  }
  found = { discovered_count: 1 };
  h.routes['GET /api/voice/profiles'] = () => reply(503, {});
  await h.press('sVoiceRescan');
  assert.equal(h.toast().kind, 'error', 'an unread list is not reported as scanned');
  assert.equal(h.dom.sSystem.value, '草稿');
});

const lightPack = () => ({ id: 4, name: '轻音', text_only: true, ref_audio_path: 'characters/star/refs/a.wav' });
async function weightPanel(t, options) {
  const h = await openPanel(t, { ...options, routes: { [SCAN]: () => models, ...options.routes } });
  const root = h.dom.sVoiceWeights;
  const select = (name) => all(root).find((el) => el.id === `sVoiceWeights-${name}_weights`);
  const save = () => all(root).find((el) => el.tagName === 'BUTTON');
  return Object.assign(h, {
    root, select, text: () => textOf(root), store: async () => { save().click(); await settle(); },
    state: () => [select('gpt').value, select('sovits').value, save().disabled],
  });
}

test('a character without weights gets them on the page: only its own file is guessed', async (t) => {
  const PUT = 'PUT /api/voice/profiles/4';
  const [own, other] = models.gpt_weights.map(({ path }) => path);
  const [v1, v4] = models.sovits_weights.map(({ path }) => path);
  const h = await weightPanel(t, { voices: [...cast(), lightPack()], bound: 4, routes: {
    [PUT]: () => reply(400, { detail: 'Invalid file path: outside' }) } });
  assert.match(h.options().at(-2), /文字角色（未配置语音权重）/);
  assert.match(h.dom.sVoiceActive.textContent, /轻音 · 文字角色/);
  assert.equal(h.dom.sVoiceLightPackNote.classList.contains('hidden'), false);
  assert.match(textOf(h.dom.sVoiceLightPackNote), /不含语音权重/);
  assert.deepEqual([h.root.open, ...h.state()], [true, own, '', true]);
  enter(h.select('sovits'), v4);
  assert.doesNotMatch(h.text(), /不同版本的训练/);
  enter(h.select('gpt'), other);
  assert.match(h.text(), /不同版本的训练（v1 和 v4）/);
  enter(h.select('sovits'), v1);
  await h.voice.loadSessionVoiceSelect(h.session, { preserveDraft: true });
  await settle();
  await h.store();
  assert.match(h.toast().msg, /^语音权重没有保存/);
  assert.deepEqual([h.state(), h.reloaded], [[other, v1, false], []], 'a list refresh and a refusal keep the choice');
  h.routes[PUT] = (body) => { h.voices[3] = { ...h.voices[3], ...body, text_only: false }; };
  await h.save(); // The panel's own 保存 stores picked files too.
  assert.deepEqual(h.sent(PUT).at(-1), { gpt_weights_path: other, sovits_weights_path: v1 });
  assert.match(h.text(), /语音权重：b\.ckpt（GPT_weights） · a\.pth（SoVITS_weights）/);
  assert.deepEqual([h.state()[2], h.reloaded, h.sent(SWITCH).at(-1)], [true, [[4]], { profile_id: 4 }]);
});

test('a character with a voice shows its files when asked and sends only the changed one', async (t) => {
  const used = { gpt_weights_path: 'characters/alice/gone.ckpt', sovits_weights_path: models.sovits_weights[0].path };
  const builtin = { id: 5, name: '栞', is_builtin: true, text_only: true };
  const h = await weightPanel(t, { voices: [{ id: 6, name: '爱丽丝', ...used }, lightPack(), builtin], bound: 6 });
  assert.deepEqual([h.root.open, h.sent(SCAN).length], [false, 0]);
  h.root.open = true;
  fire(h.root, 'toggle');
  await settle();
  assert.deepEqual(h.state(), [...Object.values(used), true]);
  enter(h.select('gpt'), models.gpt_weights[0].path);
  await h.store();
  assert.deepEqual(h.sent('PUT /api/voice/profiles/6'), [{ gpt_weights_path: models.gpt_weights[0].path }]);
  await h.pick(4);
  await h.save();
  assert.equal(h.sent('PUT /api/voice/profiles/4').length, 0, 'a guessed file is never saved by itself');
  for (const id of [5, '__custom__', '']) {
    await h.pick(id);
    assert.deepEqual([h.root, h.dom.sVoiceLightPackNote].map((el) => el.classList.contains('hidden')), [true, true]);
  }
});
