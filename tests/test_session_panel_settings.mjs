// 「角色与会话」: what 保存 stores, what stays when a save or the voice list fails, and the persona box.
import assert from 'node:assert/strict';
import test from 'node:test';
import { DEFAULT_SESSION_SETTINGS, state } from '../frontend/src/store.js';
import { FIRST_USE_VOICE_HINT } from '../frontend/src/controllers/voice_settings.js';
import { deferred, enter, openPanel, panel, reply, settle } from './helpers/session_panel.mjs';

const SAVE = 'POST /api/chat/sessions';
const LIST = 'GET /api/voice/profiles';
const PERSONA_1 = 'PUT /api/characters/1/system-prompt';
const cast = () => [
  { id: 1, name: '芳乃', system_prompt: '人设一\r\n第二行', default_tts_speed: 0.875 },
  { id: 2, name: '丛雨', system_prompt: '人设二' },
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
  assert.equal(h.sent(SAVE).length, 1);
  await h.save({ sMaxTokens: '2048' });
  const { title, voice_profile_id: voiceId, settings } = h.sent(SAVE).at(-1);
  assert.deepEqual([title, voiceId, settings.maxTokens, settings.aiAdaptiveVoice], ['放学后', 1, 2048, false]);
  for (const [value, name] of Object.values(typed)) assert.equal(settings[name], Number(value), name);
  assert.deepEqual([h.closed, h.toast().msg, h.toast().kind], [2, '设置已保存。', 'success']);
  assert.deepEqual([h.sidebar[0], h.session.updatedAt > 1000], ['放学后', true], 'the chat list shows it as the latest');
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
  save.resolve({});
  await settle();
  assert.deepEqual([h.closed, h.dom.sSystem.value, h.dom.sSave.disabled], [0, '第二稿', false]);
  assert.match(h.toast().msg, /保存期间新增的修改已保留在面板中，请再次保存$/);
  assert.equal(h.sent(PERSONA_1)[0].system_prompt, '第一稿');
  wait = refresh.promise;
  await h.save();
  state.sessions = [h.other];
  refresh.resolve();
  await settle();
  assert.match(h.toast().msg, /当前会话已不存在/);
  assert.equal(h.sent(SAVE).length, 1);
});

test('a slow voice list does not replace what was picked meanwhile, or another chat', async (t) => {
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
  const late = h.voice.loadSessionVoiceSelect(h.session);
  state.activeId = h.other.id;
  h.dom.sVoice.value = '1';
  await late;
  assert.equal(h.dom.sVoice.value, '1');
});

test('恢复默认 resets the sliders to the character speed and leaves character and persona alone', async (t) => {
  const h = await openPanel(t, { voices: cast(), bound: 1, settings: { temperature: 1.5, aiAdaptiveVoice: false } });
  h.dom.sSystem.value = '改过的人设';
  await h.press('sReset');
  assert.deepEqual([h.dom.sVoice.value, h.dom.sSystem.value], ['1', '改过的人设']);
  assert.equal(h.dom.sTtsSpeed.disabled, true);
  await h.save();
  assert.equal(h.session.settings.temperature, DEFAULT_SESSION_SETTINGS.temperature);
  assert.equal(h.session.settings.ttsSpeed, 0.875);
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
    assert.equal(h.dom.sSystem.value, text);
  }
  assert.deepEqual(h.sent(PERSONA_1).map((body) => body.system_prompt), ['新人设', '另一版']);
  assert.equal(h.sent(SAVE).length, 3, 'the over-long persona stops the whole save');
  assert.equal(h.closed, 1, 'the panel only closes when everything was saved');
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
  h.dom.sVoice.value = '1'; // Changed without a question: the draft must not reach the wrong pack.
  await h.save();
  assert.match(h.toast().msg, /人设草稿与当前角色不一致/);
  assert.equal(h.calls.some(({ call }) => call.startsWith('PUT')), false);
  h.answer = () => true;
  h.dom.sVoice.value = '2';
  await h.pick(1);
  assert.equal(h.dom.sSystem.value, '人设一\n第二行');
  assert.equal(h.voice.unsavedPersona(), null);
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

test('saving while the voice list is still loading, or cannot be read, keeps the character', async (t) => {
  const list = deferred();
  const h = panel(t, { voices: cast(), bound: 1, routes: { [LIST]: () => list.promise } });
  const saved = () => ['voiceProfileId', 'temperature', 'ttsSpeed'].map((name) => h.session.settings[name]);
  state.activeId = h.other.id;
  h.open();
  assert.deepEqual([h.dom.sVoice.value, h.options()], ['', []]);
  state.activeId = h.session.id;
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
});

test('a chat whose character is gone keeps it until the player chooses another', async (t) => {
  const h = await openPanel(t, { voices: cast(), bound: 99 });
  assert.equal(h.dom.sVoice.value, '99');
  assert.equal(h.options().at(-1), '原音色已不可用，请重新选择音色');
  assert.equal(h.dom.sVoiceDelete.disabled, true);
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
  assert.equal(h.dom.sVoice.value, '__custom__');
  assert.equal(h.dom.sVoiceActive.textContent, FIRST_USE_VOICE_HINT);
  assert.equal(h.dom.sVoiceImport.classList.contains('primary'), true);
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
  h.voices = cast();
  await h.open();
  await h.pick('__custom__');
  await h.save();
  assert.equal(h.sent(SAVE).length, 1);
});

