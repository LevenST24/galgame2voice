// The tools in 「角色与会话」: 试听台, reference clips per emotion, 导出, 新建角色; and the player's own readings.
import assert from 'node:assert/strict';
import test from 'node:test';
import { initVoiceReadings } from '../frontend/src/controllers/voice_readings.js';
import {
  all, attr, click, deferred, enter, fire, openPanel, packResponse, page, reply, shows, textOf, tick, withGlobals,
} from './helpers/session_panel.mjs';

const cast = () => [{ id: 1, name: '琉璃' }, { id: 2, name: '栞', is_builtin: true }, { id: 3, name: '小灯' }];
const byText = (root, label) => all(root).find((el) => el.tagName === 'BUTTON' && el.textContent === label);
const choose = (input, file) => { input.files = [file]; return fire(input); };
const png = (name, size = 4) => new File([new Uint8Array(size)], name);

/** A mono WAV of the given length. */
function clip(name, seconds, lastModified = 1) {
  const wav = Buffer.alloc(44 + seconds * 100);
  for (const [at, text] of [[0, 'RIFF'], [8, 'WAVEfmt '], [36, 'data']]) wav.write(text, at);
  for (const [at, number] of [[16, 16], [28, 100], [40, seconds * 100]]) wav.writeUInt32LE(number, at);
  return new File([wav], name, { lastModified });
}

const LIST = 'GET /api/characters/1/voice-audition';
const PLAY = 'POST /api/characters/1/voice-audition';
const PUT = 'PUT /api/characters/1/emotions';
const row = (emotion, more) => ({ emotion, text: '台词', lang: 'ja', duration_s: 4.2, playable: true, ...more });
const TOO_SHORT = { playable: false, duration_s: 1.5, issues: [{ code: 'too_short', message: '引擎会拒绝' }] };

async function bench(t, emotions, more) {
  const h = await openPanel(t, { voices: cast(), bound: 1, routes: {
    [LIST]: () => ({ kind: 'package', default_lang: 'zh', emotions, ...more }),
    [PLAY]: ({ emotion }) => ({ audio_url: `/audio/${emotion}` }),
    'GET /api/characters/2/voice-audition': () => ({ kind: 'builtin', text_only: true, emotions: [] }),
  } });
  for (const { emotion } of emotions) h.routes[`GET /audio/${emotion}`] = () => packResponse();
  const root = h.dom.sVoiceAuditionPanel;
  Object.assign(h, {
    root, text: () => textOf(root), asked: () => h.sent(PLAY).map(({ emotion }) => emotion),
    play: (index) => click(root.querySelectorAll('.audition-play-btn')[index]),
    playAll: () => click(root.querySelector('.audition-play-all-btn')),
    reopen: async () => { await h.press('sVoiceAudition'); await h.press('sVoiceAudition'); },
  });
  await h.press('sVoiceAudition');
  return h;
}

test('试听台 shows each clip\'s problem, plays one line at a time and stops with the panel', async (t) => {
  const h = await bench(t, [row('gentle'), row('broken', TOO_SHORT), row('my_mood')]);
  assert.deepEqual(h.root.querySelectorAll('.audition-play-btn').map((el) => el.disabled), [false, true, false]);
  shows(h.root, '试听样句 全部试听 温柔.*gentle 4.2s 正常 试听 修改 台词 broken 1.5s 太短 试听 引擎会拒绝 my_mood 添加情绪');
  const sample = h.root.querySelector('.audition-sample-input');
  assert.match(sample.value, /^你好呀/);
  const slow = deferred();
  h.routes[PLAY] = ({ emotion }) => (emotion === 'gentle' ? slow.promise : { audio_url: '/audio/my_mood' });
  enter(sample, ' 早上好 ', 'input');
  await h.play(0);
  assert.match(h.text(), /■ 合成中…/);
  await h.play(2);
  await slow.resolve({ audio_url: '/audio/gentle' });
  assert.deepEqual([h.sent('GET /audio/gentle'), h.audio.playing], [[], 'blob:1'], 'a line clicked away is not played');
  assert.match(h.text(), /■ 停止/);
  await fire(h.audio, 'ended');
  assert.doesNotMatch(h.text(), /■/, 'a line that ended can be played again');
  await h.play(2);
  await h.press('close');
  assert.deepEqual([h.audio.playing, h.closed], ['', 1]);
  await h.play(2);
  enter(sample, '  ', 'input');
  await h.play(0);
  assert.match(h.toast().msg, /请先输入试听样句/);
  const said = (emotion) => ({ emotion, text: '早上好' });
  assert.deepEqual(h.sent(PLAY), [said('gentle'), said('my_mood'), said('my_mood'), said('my_mood')]);
  await h.pick(2);
  assert.equal(h.audio.playing, '', 'another character does not go on with this voice');
  assert.match(h.text(), /内置文字角色/);
  await h.pick('');
  assert.match(h.text(), /请先在上方选择一个已保存的角色/);
});

test('全部试听 waits for each clip, skips broken ones and stops when the engine is off', async (t) => {
  const h = await bench(t, [row('gentle'), row('broken', TOO_SHORT), row('my_mood')]);
  await h.playAll();
  assert.deepEqual([h.asked(), h.text().includes('1/3')], [['gentle'], true]);
  await fire(h.audio, 'ended');
  assert.deepEqual(h.asked(), ['gentle', 'my_mood']);
  assert.match(h.text(), /3\/3.*已跳过/s);
  await h.playAll();
  assert.equal(h.audio.playing, '', 'the same button stops the round');
  for (const [status, detail, count] of [[500, '这句合成失败', 4], [503, '语音引擎没有连接', 5]]) {
    h.routes[PLAY] = () => reply(status, { detail });
    await h.playAll();
    assert.equal(h.asked().length, count, 'a failing line is passed over, a missing engine ends the round');
    assert.match(h.text(), new RegExp(`▶ 全部试听.*${detail}`, 's'));
  }
  h.routes['GET /api/system/engine-status'] = () => ({ state: 'stopped' });
  await h.reopen();
  assert.match(h.text(), /请先在「设置中心 → 语音服务」里启动或连接引擎/);
  h.routes[LIST] = () => reply(500, { detail: '角色包读取失败' });
  await h.reopen();
  assert.match(h.text(), /角色包读取失败/);
});

test('an emotion can be added or corrected from the bench; bad input and refusals keep the form', async (t) => {
  const h = await bench(t, [row('gentle', { text: '旧', lang: 'yue' })], { text_only: true });
  assert.equal(h.root.querySelector('.audition-play-btn').disabled, true);
  assert.match(h.text(), /没有配置 GPT\/SoVITS 语音权重/);
  const field = (name) => attr(h.root, 'data-emotion-field', name);
  const act = (name) => click(attr(h.root, 'data-emotion-action', name));
  const sent = () => [...h.sent(PUT).at(-1).values()].map((value) => value.name ?? value);
  h.root.querySelector('.audition-add-btn').click();
  assert.equal(field('emotion').children.length, 6, 'only emotions without a clip are offered');
  field('text').value = ' やった ';
  for (const [file, message] of [
    [null, /请选择参考音频/], [clip('a.txt', 5), /音频格式不支持/], [clip('a.wav', 12), /12\.0 秒，需要 3–10 秒/],
  ]) {
    if (file) await choose(field('audio'), file);
    await act('save');
    assert.match(h.text(), message);
  }
  await choose(field('audio'), clip('happy.wav', 5));
  shows(h.root, '情绪 开心 害羞 参考音频（3–10.秒） 时长.5.0.秒 参考文本 语言 日语 中文 英语 保存这个情绪 取消');
  h.routes[PUT] = () => reply(422, { detail: '这段音频已经用在情绪「gentle」上了' });
  await act('save');
  assert.match(h.text(), /已经用在情绪/);
  delete h.routes[PUT];
  await act('save');
  assert.deepEqual(sent(), ['happy', 'やった', 'ja', 'happy.wav']);
  assert.equal(h.toast().msg, '已保存「开心 (happy)」的参考音频和文字');
  assert.deepEqual([h.sent(LIST).length, field('text')], [2, undefined], 'the list is read again without the form');
  h.root.querySelector('.audition-edit-btn').click();
  field('text').value = ' ';
  await act('save');
  assert.match(h.text(), /请写下这段音频里说的话/);
  field('text').value = '新';
  await act('save');
  assert.deepEqual(sent(), ['gentle', '新', 'yue'], 'the clip and an unlisted language stay');
  h.root.querySelector('.audition-add-btn').click();
  await act('cancel');
  assert.equal(field('text'), undefined);
});

test('导出 lists what must be fixed or known, then downloads; a failure or another character stops it', async (t) => {
  const h = await openPanel(t, { voices: cast(), bound: 1 });
  const root = h.dom.sVoiceExportPanel;
  const button = (name) => attr(root, 'data-export-action', name);
  const press = (name) => click(button(name));
  const CHECK = 'GET /api/characters/1/check';
  const EXPORT = 'GET /api/characters/1/export';
  await h.press('sVoiceExport');
  const problem = { severity: 'error', code: 'x', message: '缺少参考音频', path: 'refs/a.wav' };
  const hint = { severity: 'warning', code: 'y', message: '版本号不对' };
  h.routes[CHECK] = () => ({ issues: [hint, problem], weights_bytes: 310 * 1024 ** 2 });
  await press('download');
  shows(root, '不含聊天记录 轻量包 导出.*zip 只检查 必须先改（1） 缺少参考音频 refs/a.wav 提示（1） 版本号不对 约.310.MB');
  assert.deepEqual([h.sent(EXPORT).length, h.toast().msg], [0, '检查发现必须先改的问题，已取消导出']);
  h.routes[CHECK] = () => ({ issues: [hint] });
  const pack = deferred();
  h.routes[EXPORT] = () => pack.promise;
  await press('download');
  assert.deepEqual([button('download').disabled, button('download').textContent], [true, '导出中…']);
  await pack.resolve(packResponse());
  assert.deepEqual([h.downloads.map(([name]) => name), h.toast().msg], [['琉璃.zip'], '已导出角色包：琉璃.zip']);
  assert.equal(h.calls.at(-1).init.headers.get('Authorization'), 'Bearer token-123');
  for (const [answer, message] of [
    [() => reply(507, { detail: '磁盘空间不足' }), /磁盘空间不足/],
    [() => { throw new TypeError('Failed to fetch'); }, /无法连接本机服务/],
  ]) {
    h.routes[EXPORT] = answer;
    await press('download');
    assert.match(h.toast().msg, message);
    assert.equal(button('download').disabled, false);
  }
  h.routes[CHECK] = () => reply(500, { detail: '检查角色包失败' });
  for (const name of ['check', 'download']) {
    await press(name);
    assert.match(textOf(root), /检查角色包失败/);
  }
  tick(attr(root, 'data-behavior-field', 'export_light_pack'));
  const slow = deferred();
  h.routes[`${CHECK}?include_weights=false`] = () => slow.promise;
  await press('download');
  await h.pick(3);
  await slow.resolve({ issues: [hint] });
  assert.doesNotMatch(textOf(root), /版本号不对/);
  assert.equal(h.downloads.length, 1);
  await h.pick(2);
  assert.deepEqual([h.dom.sVoiceExport.hidden, root.classList.contains('hidden')], [true, true]);
});

test('新建角色 checks every step, sends all files and starts using the new character', async (t) => {
  const CREATE = 'POST /api/characters/create';
  withGlobals(t, { DataTransfer: class { files = []; items = { add: (file) => this.files.push(file) }; } });
  const h = await openPanel(t, { voices: cast(), bound: 1, settings: { advOutfit: 'casual' } });
  h.routes[CREATE] = () => reply(409, { detail: '已有同名角色包：rin' });
  await h.press('sVoiceCreate');
  const root = h.dom.sVoiceCreatePanel;
  const input = (kind, index) => attr(root, `data-maker-${kind}`, String(index));
  const step = () => root.getAttribute('data-maker-step');
  const go = (label) => click(byText(root, label));
  const fill = (values) => Object.entries(values).forEach(([name, text]) => enter(input('field', name), text, 'input'));
  const blocked = async (message) => {
    const before = step();
    await go('下一步');
    assert.equal(step(), before);
    assert.match(textOf(root), message);
  };
  await blocked(/请填写角色名.*角色名（必填）.*角色 ID.*作品 ID.*角色简介.*人设文字（必填）/s);
  for (const [values, message] of [
    [{ name: ' 星野凛 ', characterId: 'a/b' }, /角色 ID 包含非法字符/],
    [{ characterId: 'rin', work: 'bad work!' }, /作品 ID 只能包含/], [{ work: 'demo', description: '简介' }, /请填写人设文字/],
  ]) {
    fill(values);
    await blocked(message);
  }
  fill({ systemPrompt: '人设' });
  await go('下一步');

  await blocked(/请先上传一张默认立绘/);
  for (const [file, message] of [
    [png('a.gif'), /仅支持 PNG/], [png('a.png', 0), /文件为空/], [png('a.png', 10 * 1024 ** 2 + 1), /10 MiB/],
  ]) {
    await choose(input('field', 'portraitDefault'), file);
    assert.match(textOf(root), message);
  }
  await choose(input('field', 'portraitDefault'), png('hero.png'));
  await choose(input('portrait-emo', 0), png('gentle.png'));
  shows(root, '1.*基本信息 2.*立绘图片 3.*情绪与音频 4.*确认生成 默认立绘 hero.png 温柔 gentle.png 移除 上一步 下一步');
  await go('下一步');

  await blocked(/请为情绪「温柔 \(gentle\)」选择参考音频文件/);
  await choose(input('audio', 0), clip('a.wav', 1.5));
  await blocked(/1\.5 秒，需要 3–10 秒/);
  await choose(input('audio', 0), clip('a.wav', 4, 7));
  await blocked(/请填写情绪「温柔 \(gentle\)」的参考文本/);
  enter(input('emo-text', 0), ' こんにちは ', 'input');
  await go('添加情绪');
  await choose(input('audio', 1), clip('a.wav', 4, 7));
  enter(input('emo-text', 1), 'やった', 'input');
  await blocked(/「开心 \(happy\)」和「温柔 \(gentle\)」选了同一个音频文件/);
  const taken = (index) => input('emo-name', index).children.filter((el) => el.disabled).map((el) => el.value);
  enter(input('emo-name', 1), 'shy');
  assert.deepEqual([taken(0), taken(1)], [['shy'], ['gentle']], 'each emotion can be chosen once');
  await go('添加情绪');
  tick(input('emo-default', 2));
  input('emo-remove', 2).click();
  await choose(input('audio', 1), clip('b.wav', 5));
  shows(root, '默认情绪 温柔 日语 删除 参考音频 a.wav 4.0.秒 参考文本 默认情绪 删除 参考音频 b.wav 5.0.秒 参考文本 添加情绪.上一步.下一步');
  enter(input('emo-lang', 1), 'zh');
  await go('下一步');
  shows(root, '角色名：星野凛 ID：rin ID：demo 情绪数量：2（默认：害羞 温柔 \\[ja\\].·.4.0s.·.含独立立绘 害羞 \\[zh\\].·.5.0s 权重');

  await go('生成角色包');
  assert.match(textOf(root), /已有同名角色包：rin/);
  const files = (kind, ...indexes) => indexes.map((index) => input(kind, index).files?.[0].name);
  await go('上一步');
  assert.doesNotMatch(textOf(root), /已有同名角色包/);
  assert.deepEqual([input('emo-text', 1).value, input('emo-default', 1).checked, ...files('audio', 0, 1)],
    ['やった', true, 'a.wav', 'b.wav'], 'a refusal keeps everything that was typed and chosen');
  await go('上一步');
  assert.deepEqual([...files('field', 'portraitDefault'), ...files('portrait-emo', 0, 1)],
    ['hero.png', 'gentle.png', undefined]);
  await go('移除');
  await go('下一步');
  await go('下一步');
  h.routes[CREATE] = () => {
    assert.equal(byText(root, '正在生成…').disabled, true);
    h.voices.push({ id: 9, name: '星野凛', system_prompt: '人设' });
    return { character_id: 9, name: '星野凛', check: { issues: [{ severity: 'warning', message: '未配置语音权重' }] } };
  };
  await go('生成角色包');
  const [{ emotions, ...form }, last] = h.sent(CREATE).map((sent) => Object.fromEntries(sent));
  assert.equal('portrait_emotion_0' in last, false, 'a picture that was removed is not sent');
  for (const [key, value] of Object.entries(form)) form[key] = value.name ?? value;
  assert.deepEqual(form, {
    name: '星野凛', character_id: 'rin', work: 'demo', description: '简介', system_prompt: '人设', default_emotion: 'shy',
    portrait_default: 'hero.png', portrait_emotion_0: 'gentle.png', emotion_audio_0: 'a.wav', emotion_audio_1: 'b.wav',
  });
  assert.deepEqual(JSON.parse(emotions).map(({ name, text, lang }) => [name, text, lang]),
    [['gentle', 'こんにちは', 'ja'], ['shy', 'やった', 'zh']]);
  shows(root, '角色包「星野凛」已生成 已注册 保存权重 提示（1） 未配置语音权重 再建一个 完成');
  assert.deepEqual([h.dom.sVoice.value, h.session.settings.advOutfit, h.dom.sSystem.value], ['9', '', '人设']);
  assert.deepEqual([h.reloaded, h.sent('POST /api/voice/switch')], [[[9]], [{ profile_id: 9 }]]);
  assert.deepEqual([h.sent('POST /api/chat/sessions')[0].voice_profile_id, h.kept(), h.cancelled], [9, [9, null], 1]);
  assert.equal(h.toast().msg, '已创建并切换到新角色「星野凛」');
  await go('再建一个');
  assert.deepEqual([step(), input('field', 'name').value], ['1', '']);

  // Without a voice only the pictures are asked for.
  h.routes[CREATE] = () => ({ character_id: 9, name: '小夜', check: { issues: [] } });
  fill({ name: '小夜', systemPrompt: '你是小夜。' });
  await go('下一步');
  await choose(input('field', 'portraitDefault'), png('hero.png'));
  await go('下一步');
  tick(input('field', 'textOnly'));
  assert.equal(input('audio', 0), undefined);
  await choose(input('portrait-emo', 0), png('smile.png'));
  await go('下一步');
  shows(root, '角色名：小夜 只用文字聊天，没有声音 含独立立绘');
  await go('生成角色包');
  const silent = Object.fromEntries(h.sent(CREATE).at(-1));
  assert.deepEqual([silent.text_only, silent.portrait_emotion_0.name, silent.emotion_audio_0], ['1', 'smile.png', undefined]);
  assert.match(textOf(root), /现在就可以用文字聊天/);
});

test('own readings save once both sides are filled, show the spoken kana and keep refused input', async (t) => {
  const h = page(t);
  const API = '/api/voice/readings';
  const [rows, add, status] = ['Rows', 'Add', 'Status'].map((name) => h.make('div', `gVoiceReading${name}`));
  const book = initVoiceReadings({ doc: h.doc });
  const sent = () => h.sent(`PUT ${API}`).map(({ readings }) => readings.map((item) => Object.values(item).join('=')));
  const type = (index, column, value) => enter(rows.children[index].children[column], value);
  h.routes[`GET ${API}`] = () => reply(500, { detail: '读不出' });
  await book.load();
  assert.match(status.textContent, /^读取失败：读不出/);
  add.click();
  await book.save();
  assert.deepEqual([rows.children.length, sent()], [0, []], 'a list that was not read is never overwritten');
  h.routes[`GET ${API}`] = () => ({ readings: [{ written: '葵', reading: 'アオイ' }] });
  h.routes[`PUT ${API}`] = ({ readings }) => ({
    readings: readings.map((item) => ({ ...item, reading: item.reading.replace('kosame', 'コサメ') })),
  });
  await book.load();
  add.click();
  await type(1, 0, '小雨');
  assert.deepEqual([sent(), status.textContent], [[], '词和读音都填好后才会保存。']);
  await type(1, 1, 'kosame');
  assert.equal(rows.children[1].children[1].value, 'コサメ');
  await type(1, 1, 'コサメ');
  h.routes[`PUT ${API}`] = () => reply(422, { detail: '读音看不懂' });
  await type(0, 1, 'xx');
  assert.match(status.textContent, /^没有保存：读音看不懂/);
  assert.equal(rows.children[0].children[1].value, 'xx');
  delete h.routes[`PUT ${API}`];
  await click(rows.children[0].children[2]);
  assert.deepEqual(sent(), [['葵=アオイ', '小雨=kosame'], ['葵=xx', '小雨=コサメ'], ['小雨=コサメ']]);
  assert.match(status.textContent, /^已保存/);
});
