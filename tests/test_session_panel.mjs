// 「角色与会话」: what 保存 stores, the persona box, and choosing, making, deleting and rescanning voices.
import assert from 'node:assert/strict';
import test from 'node:test';
import { DEFAULT_SESSION_SETTINGS, state } from '../frontend/src/store.js';
import { FIRST_USE_VOICE_HINT } from '../frontend/src/controllers/voice_settings.js';
import {
  all, click, deferred, enter, fire, openPanel, panel, reply, settle, shows, textOf,
} from './helpers/session_panel.mjs';

const SAVE = 'POST /api/chat/sessions';
const LIST = 'GET /api/voice/profiles';
const PERSONA_1 = 'PUT /api/characters/1/system-prompt';
const cast = () => [
  { id: 1, name: '芳乃', system_prompt: '人设一\r\n第二行', default_tts_speed: 0.875 },
  { id: 2, name: '丛雨', system_prompt: '人设二' },
  { id: 3, name: '茉子' },
];

test('opening shows the chat, saving stores every control and closes the panel', async (t) => {
  const h = panel(t, { voices: cast(), bound: 1, settings: { ttsSpeed: 0.875 } });
  const { dom } = h;
  await h.open();
  assert.deepEqual([dom.sTitle.value, dom.sVoice.value, dom.sTtsSpeed.value], ['这个会话', '1', '0.88']);
  assert.equal(dom.sVoiceActive.textContent, '语音已加载：芳乃');
  assert.equal(dom.sTtsSpeed.disabled, true, 'automatic mode ignores the sliders');
  assert.match(dom.sAiAdaptiveVoiceHint.textContent, /自动模式/);
  await h.save({ sTitle: '   ' });
  assert.equal(h.session.title, '这个会话', 'a blank name keeps the old one');
  assert.equal(h.session.settings.ttsSpeed, 0.875, 'a speed between two slider steps is not rounded by a save');
  assert.equal(h.sent(PERSONA_1).length, 0, 'Windows line ends in a pack persona are not an edit');

  await h.open();
  enter(dom.sAiAdaptiveVoice, 'false');
  assert.equal(dom.sTtsSpeed.disabled, false);
  const typed = {
    sTemp: ['0.35', 'temperature'], sTopP: ['0.8', 'topP'], sFreq: ['0.5', 'freqPenalty'],
    sPres: ['-0.5', 'presPenalty'], sCtx: ['30', 'maxContext'], sTtsSpeed: ['1.2', 'ttsSpeed'],
    sTtsTopK: ['9', 'ttsTopK'], sTtsTopP: ['0.7', 'ttsTopP'], sTtsTemp: ['0.6', 'ttsTemperature'],
  };
  for (const [id, [value]] of Object.entries(typed)) {
    enter(dom[id], value, 'input');
    assert.equal(Number(dom[`${id}Val`].textContent), Number(value));
  }
  dom.sTitle.value = '  放学后  ';
  for (const value of ['', '-5', '100.5', '40000']) {
    await h.save({ sMaxTokens: value });
    assert.match(h.toast().msg, /16 到 32768 之间的整数/);
  }
  await h.save({ sMaxTokens: '2048' });
  const { title, voice_profile_id: voiceId, settings } = h.sent(SAVE)[1];
  assert.deepEqual([title, voiceId, settings.maxTokens, settings.aiAdaptiveVoice], ['放学后', 1, 2048, false]);
  assert.deepEqual([h.closed, h.toast().msg, h.toast().kind], [2, '设置已保存。', 'success']);
  assert.deepEqual([dom.smTitle.textContent, h.header, h.sidebar[0]], ['· 放学后', '放学后', '放学后']);
  assert.deepEqual([h.session.updatedAt > 1000, h.cancelled], [true, 2], 'the chat list shows it as the latest');
  await h.press('sReset');
  await h.open();
  for (const [id, [value, name]] of Object.entries(typed)) {
    assert.deepEqual([settings[name], Number(dom[id].value)], [Number(value), Number(value)], name);
  }
  assert.deepEqual([dom.sMaxTokens.value, dom.sAiAdaptiveVoice.value], ['2048', 'false']);
});

test('edits made while a save is running stay in the open panel; a chat deleted meanwhile stays deleted', async (t) => {
  const save = deferred();
  const refresh = deferred();
  let wait;
  const routes = { [PERSONA_1]: () => save.promise };
  const h = await openPanel(t, { voices: cast(), bound: 1, routes, waitForSessionRefresh: () => wait });
  await h.save({ sSystem: '第一稿' });
  assert.equal(h.dom.sSave.disabled, true);
  h.dom.sSystem.value = '第二稿';
  await save.resolve({});
  assert.deepEqual([h.closed, h.dom.sSystem.value, h.dom.sSave.disabled], [0, '第二稿', false]);
  assert.match(h.toast().msg, /保存期间新增的修改已保留在面板中，请再次保存$/);
  assert.equal(h.sent(PERSONA_1)[0].system_prompt, '第一稿');
  wait = refresh.promise;
  await h.save();
  state.sessions = [h.other];
  await refresh.resolve();
  assert.deepEqual([h.toast().msg, h.sent(SAVE).length], ['当前会话已不存在，设置未保存。', 1]);
});

test('a slow voice list does not replace what was picked meanwhile', async (t) => {
  const h = await openPanel(t, { voices: cast(), bound: 1 });
  const list = deferred();
  h.routes[LIST] = () => list.promise;
  const loading = h.voice.loadSessionVoiceSelect(h.session);
  await h.pick(2);
  h.dom.sSystem.value = '只给丛雨';
  list.resolve({ profiles: h.voices, active_profile_id: 1 });
  await loading;
  assert.deepEqual([h.dom.sVoice.value, h.dom.sSystem.value], ['2', '只给丛雨']);
  h.voice.invalidateEngineDirectoryScan();
  const again = h.voice.ensureSessionVoiceSelect();
  assert.ok(again, 'after the engine folder changed the list is read again');
  await again;
  assert.equal(h.dom.sSystem.value, '只给丛雨', 'coming back to the panel keeps the draft');
  assert.equal(h.voice.ensureSessionVoiceSelect(), undefined, 'a list that is there is not read again');
});

test('恢复默认 resets the sliders to the character speed and leaves character and persona alone', async (t) => {
  const h = await openPanel(t, { voices: cast(), bound: 1, settings: { temperature: 1.5, aiAdaptiveVoice: false } });
  h.dom.sSystem.value = '改过的人设';
  await h.press('sReset');
  assert.deepEqual([h.dom.sVoice.value, h.dom.sSystem.value], ['1', '改过的人设']);
  assert.equal(h.dom.sTtsSpeed.disabled, true);
  await h.save();
  const { temperature, ttsSpeed } = h.session.settings;
  assert.deepEqual([temperature, ttsSpeed], [DEFAULT_SESSION_SETTINGS.temperature, 0.875]);
  await h.open();
  await h.press('sReset');
  enter(h.dom.sTtsSpeed, '0.88', 'input');
  await h.save();
  assert.equal(h.session.settings.ttsSpeed, 0.88, 'dragging after a reset wins');
  h.session.settings.voiceProfileId = 2;
  await h.open();
  await h.press('sReset');
  assert.equal(Number(h.dom.sTtsSpeed.value), DEFAULT_SESSION_SETTINGS.ttsSpeed);
});

test('an edited persona is written to its own character, and refusals say what was not saved', async (t) => {
  let refuse = false;
  const h = await openPanel(t, { voices: cast(), bound: 1, routes: {
    [PERSONA_1]: () => (refuse ? reply(500, { detail: '角色包是只读的' }) : { manifest_path: 'characters/a/manifest.json' }),
  } });
  for (const [text, status, message] of [
    ['长'.repeat(20001), false, /^「角色人设」最多 20000 字，现在有 20001 字.*设置未保存。$/],
    ['新人设', false, /^设置已保存；人设已写回角色包「芳乃」$/],
    ['另一版', true, /^人设没有保存：角色包是只读的。其他会话设置已保存$/],
    ['', false, /^人设没有保存：人设提示词不能为空。其他会话设置已保存$/],
  ]) {
    refuse = status;
    await h.save({ sSystem: text });
    assert.match(h.toast().msg, message);
    assert.deepEqual([h.dom.sSystem.value, h.voice.unsavedPersona()?.text], [text, text === '新人设' ? undefined : text]);
  }
  assert.deepEqual(h.sent(PERSONA_1).map((body) => body.system_prompt), ['新人设', '另一版']);
  assert.deepEqual([h.sent(SAVE).length, h.closed], [3, 1], 'the panel only closes when everything was saved');
});

test('who the player is belongs to each character and waits for 保存', async (t) => {
  const ROLE_1 = 'PUT /api/voice/profiles/1', ROLE_2 = 'PUT /api/voice/profiles/2';
  let refuse = true;
  const h = await openPanel(t, { voices: [{ ...cast()[0], player_role: '我是你的邻居' }, cast()[1]], bound: 1,
    routes: { [ROLE_2]: () => (refuse ? reply(500, { detail: '磁盘满了' }) : {}) } });
  const role = h.dom.sPlayerRole;
  assert.equal(role.value, '我是你的邻居');
  await enter(role, '我是你的同学', 'input');
  assert.match(h.dom.sPlayerRoleHint.textContent, /保存/);
  await h.pick(2);
  assert.equal(role.value, '');
  await enter(role, '我是你的主人', 'input');
  await h.pick(1);
  assert.deepEqual([h.asked.length, role.value], [0, '我是你的同学'], 'nothing typed is lost, so nothing is asked');
  assert.deepEqual(h.voice.unsavedProfileFields(), ['你在故事里是谁']);
  await h.save();
  assert.match(h.toast().msg, /没有保存：磁盘满了。$/);
  assert.deepEqual([h.closed, h.sent(SAVE).length], [0, 0]);
  refuse = false;
  await h.save();
  assert.deepEqual([h.sent(ROLE_1), h.sent(ROLE_2).at(-1)], [[{ player_role: '我是你的同学' }], { player_role: '我是你的主人' }]);
  assert.deepEqual([h.closed, h.voice.unsavedProfileFields()], [1, []]);
  await enter(role, '', 'input');
  await h.save();
  assert.deepEqual(h.sent(ROLE_1).at(-1), { player_role: '' }, 'emptied, the character forgets it');
  await h.pick('');
  assert.deepEqual([role.disabled, role.value], [true, '']);
});

test('「配音语言」 belongs to each character and is saved with what else was changed', async (t) => {
  const PUT = 'PUT /api/voice/profiles/1';
  const h = await openPanel(t, { voices: [cast()[0], { ...cast()[1], voice_lang: 'zh' }], bound: 1 });
  const { sVoiceLang: lang, sVoiceLangHint: hint, sPlayerRole: role } = h.dom;
  assert.equal(lang.value, 'ja');
  await enter(lang, 'zh');
  assert.match(hint.textContent, /不用再写一份日语.*保存/);
  await enter(lang, 'ja');
  assert.deepEqual(h.voice.unsavedProfileFields(), [], 'changed back, nothing is left to save');
  await enter(lang, 'zh');
  await enter(role, '我是你的邻居', 'input');
  await h.pick(2);
  assert.equal(lang.value, 'zh');
  assert.doesNotMatch(hint.textContent, /保存/);
  await h.pick(1);
  await h.save();
  assert.deepEqual(h.sent(PUT), [{ voice_lang: 'zh', player_role: '我是你的邻居' }]);
  assert.deepEqual([h.closed, h.voice.unsavedProfileFields()], [1, []]);
});

test('changing character with an unsaved persona asks first', async (t) => {
  const h = await openPanel(t, { voices: cast(), bound: 1 });
  await h.pick(2);
  assert.deepEqual([h.asked.length, h.dom.sSystem.value], [0, '人设二']);
  h.dom.sSystem.value = '写给丛雨的';
  h.answer = () => false;
  await h.pick(1);
  assert.match(h.asked[0], /未保存的修改/);
  assert.deepEqual([h.dom.sVoice.value, h.dom.sSystem.value], ['2', '写给丛雨的']);
  assert.deepEqual(h.voice.unsavedPersona(), { text: '写给丛雨的', voice: '2' });
  h.answer = () => true;
  await h.pick(1);
  assert.equal(h.dom.sSystem.value, '人设一\n第二行');
});

test('a save the server did not confirm, or that another page blocks, is not called saved', async (t) => {
  let offline = true;
  const server = () => { if (offline) throw new TypeError('Failed to fetch'); };
  const h = await openPanel(t, { voices: cast(), bound: 1, routes: { [SAVE]: server, [PERSONA_1]: server } });
  await h.save({ sTemp: '0.9' });
  assert.match(h.toast().msg, /^设置已在本页保存；本机服务尚未确认保存：无法连接本机服务/);
  assert.deepEqual([h.toast().kind, h.session.unconfirmedSettingsVersion], ['info', 1]);
  await h.save({ sSystem: '新人设' });
  assert.match(h.toast().msg, /^人设没有保存，本机服务也尚未确认其他会话设置：无法连接本机服务/);
  assert.equal(h.closed, 0);

  offline = false;
  h.stored.set('gal2voice.chat.v1', '{"otherTab":true}');
  await h.save();
  assert.match(h.toast().msg, /当前网页已暂停保存，设置未提交到本机服务$/);
  assert.equal(h.sent(SAVE).length, 2);
});

test('a voice list that is still loading, unreadable or without the character does not unbind the chat', async (t) => {
  const list = deferred();
  const h = panel(t, { voices: cast(), bound: 1, routes: { [LIST]: () => list.promise } });
  const saved = () => ['voiceProfileId', 'temperature', 'ttsSpeed'].map((name) => h.session.settings[name]);
  const opening = h.open();
  assert.deepEqual([h.dom.sVoice.value, h.options()], ['1', ['#1']]);
  await h.save({ sTemp: '0.65' });
  assert.deepEqual(saved(), [1, 0.65, 1]);
  list.resolve({ profiles: h.voices, active_profile_id: 1 });
  await opening;
  await settle();
  assert.equal(h.dom.sSystem.value, '人设一\n第二行');
  h.routes[LIST] = () => reply(503, {});
  await h.open();
  assert.equal(h.dom.sVoice.value, '__unavailable__');
  await h.press('sReset');
  await h.save({ sTemp: '0.9' });
  assert.deepEqual(saved(), [1, 0.9, 0.875]);
  assert.match(h.toast().msg, /角色绑定与人设保持不变/);

  // A character that is gone stays with its chat too, until the player chooses another.
  delete h.routes[LIST];
  h.session.settings.voiceProfileId = 99;
  await h.open();
  assert.deepEqual([h.dom.sVoice.value, h.options().at(-1)], ['99', '原音色已不可用，请重新选择音色']);
  await h.save();
  assert.equal(h.sent(SAVE).at(-1).voice_profile_id, 99);
  await h.open();
  await h.pick('');
  assert.equal(h.dom.sSystem.disabled, true, 'without a character there is no persona to edit');
  await h.save();
  assert.equal(h.sent(SAVE).at(-1).voice_profile_id, null);
});

test('an unfinished custom voice is not lost by 保存, but an untouched first-use form does not block it', async (t) => {
  const h = await openPanel(t);
  assert.deepEqual([h.dom.sVoice.value, h.dom.sVoiceActive.textContent], ['__custom__', FIRST_USE_VOICE_HINT]);
  assert.equal(h.dom.sCustomVoiceBox.classList.contains('hidden'), false);
  await h.save({ sTemp: '0.35' });
  assert.equal(h.sent(SAVE)[0].settings.temperature, 0.35);
  for (const id of ['sCvName', 'sCvPromptText', 'sSystem']) {
    h.dom[id].value = '草稿';
    await h.save();
    assert.match(h.toast().msg, /请先点击「创建并绑定」/);
    assert.equal(h.dom[id].value, '草稿');
    h.dom[id].value = '';
  }
  assert.equal(h.sent(SAVE).length, 1);
});

const SWITCH = 'POST /api/voice/switch';
const CREATE = 'POST /api/voice/profiles';
const DELETE_2 = 'DELETE /api/voice/profiles/2';
const SCAN = 'GET /api/voice/scan-models';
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
  await first.resolve({ profile: '丛雨' });
  assert.deepEqual(h.sent(SWITCH).map((body) => body.profile_id), [2, 1], 'a choice replaced while waiting is skipped');
  assert.deepEqual([h.voice.getActiveProfileId(), h.dom.sVoiceActive.textContent], [1, '语音已加载：芳乃']);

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
    assert.ok(h.toast().msg.startsWith(message), h.toast().msg);
    h.toast().button?.click();
    assert.deepEqual([h.toasts.length, h.toast().button?.textContent, opened], [1, button, button ? [button] : []]);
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
  down = true;
  await h.voice.ensureSessionVoice(h.session);
  await h.press('sVoiceDelete');
  assert.deepEqual([h.voice.getActiveProfileId(), h.options()[1]], [1, '芳乃（语音已加载）']);
});

async function customForm(t, routes) {
  const h = panel(t, { voices: cast(), routes: { [SCAN]: () => models, ...routes } });
  h.dom.sCvName.value = '新音色';
  h.dom.sCvPromptText.value = ' こんにちは ';
  await h.open();
  await h.pick('__custom__');
  return h;
}

test('a custom voice says what is missing or refused, then is made once, for the chat it was started in', async (t) => {
  let answer = reply(500, { detail: '本机磁盘空间不足，数据没能保存。' });
  const h = await customForm(t, { [CREATE]: () => answer });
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
  assert.equal(h.toast().msg, '本机磁盘空间不足，数据没能保存。');
  answer = reply(500, { detail: 'SQLite disk I/O error' });
  await h.press('sCvCreate');
  assert.match(h.toast().msg, /^音色创建失败：当前输入已保留/);

  const made = deferred();
  answer = made.promise;
  h.dom.sCvGpt.value = models.gpt_weights[1].path;
  h.dom.sCvLang.value = 'zh';
  h.dom.sSystem.value = '新人设';
  await h.press('sCvCreate');
  await h.press('sCvCreate');
  state.activeId = h.other.id;
  h.voices.push({ id: 7, name: '新音色' });
  await made.resolve({ id: 7, name: '新音色' });
  assert.deepEqual(h.sent(CREATE).slice(2), [{
    name: '新音色', gpt_weights_path: models.gpt_weights[1].path, sovits_weights_path: models.sovits_weights[0].path,
    ref_audio_path: '/refs/a.wav', prompt_text: 'こんにちは', prompt_lang: 'zh', text_lang: 'ja', system_prompt: '新人设',
  }]);
  const [{ id, voice_profile_id: voiceId }] = h.sent(SAVE);
  assert.deepEqual([id, voiceId, h.kept(), h.cancelled], [h.session.id, 7, [7, null], 1]);
  assert.equal(h.toast().msg, '音色「新音色」已创建，已绑定到「这个会话」');

  h.routes[SAVE] = () => reply(500, {});
  await h.press('sCvCreate');
  assert.deepEqual([h.dom.sVoice.value, h.kept(), h.sent(SWITCH)], ['7', [7, 7], [{ profile_id: 7 }]]);
  assert.ok(h.toasts.some(({ msg }) => msg.includes('会话绑定尚未同步到本机服务')));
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
  h.routes[SCAN] = () => reply(503, {});
  await h.press('sVoiceRescan');
  assert.match(h.toasts[0].msg, /模型扫描失败，已有选择已保留/);
  assert.equal(gpt.value, models.gpt_weights[1].path);
  await rescan(() => ({ gpt_weights: models.gpt_weights.slice(0, 1), hidden: { gpt_weights: 120 } }));
  assert.equal(gpt.value, '');
  assert.match(h.options('sCvGpt')[0], /原选文件未扫描到/);
  assert.match(h.options('sCvGpt').at(-1), /还有 120 个没列出，只显示前 1 个/);
  // The engine folder changed while a scan was running: its old files must not come back.
  const old = deferred();
  const stale = rescan(() => old.promise);
  await rescan(() => ({ gpt_weights: files('/a/丛雨/x.ckpt', '/b/茉子/x.ckpt', '/c/丛雨/x.ckpt', '/x/solo.ckpt') }));
  old.resolve({ gpt_weights: files('/old.ckpt') });
  await stale;
  assert.deepEqual(h.options('sCvGpt').slice(1), ['/a/丛雨/x.ckpt', '茉子 / x.ckpt', '/c/丛雨/x.ckpt', 'solo.ckpt']);
});

test('deleting a voice asks first, unbinds its chats in place and says where the pack folder went', async (t) => {
  const h = await openPanel(t, { voices: [...cast(), { id: 5, name: '栞', is_builtin: true, text_only: true }], bound: 2, active: 2,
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
  h.other.characterName = '丛雨';
  await h.press('sVoiceDelete');
  for (const { settings: { voiceProfileId, advOutfit }, updatedAt, characterName } of [h.session, h.other]) {
    assert.deepEqual([voiceProfileId, advOutfit, updatedAt, characterName], [null, '', 1000, undefined]);
  }
  assert.deepEqual([h.sent(SAVE), h.reloaded], [[], [[2]]], 'the server already unbound its copy');
  assert.deepEqual([h.kept(), h.cancelled], [[null, null], 1]);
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
  await h.save();
  assert.match(h.toast().msg, /人设草稿与当前角色不一致，已保留编辑内容/);
  const shown = h.toasts.length;
  await h.voice.fetchVoiceProfiles({ silent: true });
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
});

test('语音权重: only a file of its own is guessed, a picked pair is checked, and only changes are sent', async (t) => {
  const PUT = 'PUT /api/voice/profiles/4';
  const [own, other] = models.gpt_weights.map(({ path }) => path);
  const [v1, v4] = models.sovits_weights.map(({ path }) => path);
  const h = await openPanel(t, { bound: 4, active: null, voices: [
    { id: 4, name: '轻音', text_only: true, ref_audio_path: 'characters/star/refs/a.wav' },
    { id: 5, name: '栞', is_builtin: true, text_only: true },
    { id: 6, name: '小灯', gpt_weights_path: 'characters/alice/gone.ckpt', sovits_weights_path: v1 },
  ], routes: { [PUT]: () => reply(400, { detail: 'Invalid file path: outside' }) } });
  const root = h.dom.sVoiceWeights;
  const select = (name) => all(root).find((el) => el.id === `sVoiceWeights-${name}_weights`);
  const store = all(root).find((el) => el.tagName === 'BUTTON');
  const shown = () => [root.open, select('gpt').value, select('sovits').value, store.disabled];
  shows(root, '语音权重：未配置 （没有找到..ckpt.文件） （没有找到..pth.文件） 没有找到权重文件：把');
  h.routes[SCAN] = () => models;
  await h.press('sVoiceRescan');
  assert.match(h.options()[1], /轻音.*文字角色（未配置语音权重）/);
  assert.match(h.dom.sVoiceActive.textContent, /轻音 · 文字角色/);
  assert.match(textOf(h.dom.sVoiceLightPackNote), /不含语音权重/);
  await h.voice.ensureSessionVoice(h.session);
  assert.deepEqual([shown(), h.sent(SWITCH)], [[true, own, '', true], []], 'the engine is not asked to load nothing');
  enter(select('sovits'), v4);
  enter(select('gpt'), other);
  assert.match(textOf(root), /不同版本的训练（v1 和 v4）/);
  enter(select('sovits'), v1);
  await h.voice.loadSessionVoiceSelect(h.session, { preserveDraft: true });
  await click(store);
  assert.match(h.toast().msg, /^语音权重没有保存/);
  assert.deepEqual(shown(), [true, other, v1, false], 'a refresh and a refusal keep the choice');
  h.routes[PUT] = (body) => { h.voices[0] = { ...h.voices[0], ...body, text_only: false }; };
  await h.save(); // The panel's own 保存 stores picked files too.
  assert.deepEqual(h.sent(PUT).at(-1), { gpt_weights_path: other, sovits_weights_path: v1 });
  shows(root, '语音权重：b.ckpt（GPT_weights）.·.a.pth（SoVITS_weights） GPT.权重 mine.ckpt（star） SoVITS.权重 k.pth 同一个人的声音');
  assert.deepEqual([shown()[3], h.reloaded.at(-1), h.sent(SWITCH).length], [true, [4], 2]);

  await h.pick(6);
  assert.equal(root.open, false, 'the files of a character with a voice are only listed when asked');
  root.open = true;
  await fire(root, 'toggle');
  assert.deepEqual(shown(), [true, 'characters/alice/gone.ckpt', v1, true], 'a file in use that was not found stays');
  enter(select('gpt'), own);
  await click(store);
  assert.deepEqual(h.sent('PUT /api/voice/profiles/6'), [{ gpt_weights_path: own }]);
  assert.match(h.toast().msg, /「小灯」的语音权重已保存，还差参考音频：点「试听台」/, 'made without a voice');
  h.voices[2].ref_audio_path = 'a.wav';
  await h.voice.fetchVoiceProfiles({ silent: true });
  enter(select('gpt'), other);
  await click(store);
  assert.equal(h.toast().msg, '「小灯」的语音权重已保存');
  for (const id of [5, '__custom__', '']) {
    await h.pick(id);
    assert.deepEqual([textOf(root), textOf(h.dom.sVoiceLightPackNote)], ['', '']);
  }
});
