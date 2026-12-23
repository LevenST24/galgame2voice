// 「重念」: making the voice of one line again, for the right message, line and voice.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { test } from 'node:test';
import { createLineAudioRecovery } from '../frontend/src/controllers/line_audio_recovery.js';
import { resolveTurnReplyIdentity } from '../frontend/src/controllers/turn_reply_identity.js';
import { tick } from './helpers/chat_stream.mjs';

const failedLine = index => ({ index, zh: `第${index}句`, ja: `${index}番。`, emotion: 'sad', act: {},
  audio: { status: 'failed', chunks: [] } });
const readyAudio = (line, sentence, url = '/audio/repair_new.wav') => ({
  status: 'ready', generated_at: 9, voice_profile_id: 7, voice_name: '栞',
  chunks: [{ index: 0, line, audio_url: url, sentence }],
});
const conflict = () => { throw Object.assign(new Error('已有其他修复结果'), { status: 409 }); };

// A chat with one saved reply, and a server that answers a repair unless `answers` says otherwise.
function setup({ legacy = false, message: extra, settings, profiles = [{ id: 7 }], saved = true, ...answers } = {}) {
  const message = { id: 'm_local', serverMessageId: 42, role: 'assistant', content: '旧中文', japanese: '旧日本語。', ts: 1,
    audioUrls: ['/audio/old.wav'], ...(legacy ? {} : { lines: [failedLine(0), failedLine(1)] }), ...extra };
  const session = { id: 's', settings: { voiceProfileId: 7, ...settings }, messages: [message] };
  const f = { message, session, calls: [], saves: 0, active: session, deleting: false, abort: new AbortController() };
  const recover = createLineAudioRecovery({
    getSession: () => f.active, getVoiceProfiles: () => profiles, isSessionDeleting: () => f.deleting,
    saveState: () => { f.saves++; return saved; },
    request: async (url, { method, body } = {}, limits) => {
      const [path] = url.split('?'), sent = body && JSON.parse(body);
      f.calls.push({ path, query: Object.fromEntries(new URLSearchParams(url.split('?')[1])), sent, limits });
      if (path === '/api/chat/turn-reply') return answers.identity(f.calls.at(-1).query);
      if (path === '/api/chat/history') return answers.history();
      assert.deepEqual([path, method], ['/api/voice/regenerate-line', 'POST']);
      return (answers.repair || (reply => reply))({ session_id: sent.session_id, message_id: sent.message_id,
        line_index: sent.line_index, voice_profile_id: 7, persisted: sent.message_id !== null,
        audio: readyAudio(sent.line_index, sent.text) });
    },
  });
  f.recover = (lineIndex = legacy ? 0 : 1, { id } = message) => (
    recover({ messageId: id, lineIndex, signal: f.abort.signal }));
  f.paths = () => f.calls.map(call => call.path.split('/').at(-1));
  return f;
}

test('one line is voiced again, once, and nothing else of the reply changes', async () => {
  const f = setup(), before = structuredClone(f.message);
  const result = await f.recover();
  const sent = { session_id: 's', message_id: 42, line_index: 1, text: '1番。', voice_profile_id: 7, emotion: 'sad',
    ai_adaptive_voice: true };
  assert.deepEqual(f.calls.map(call => [call.sent, call.limits]), [[sent, { timeoutMs: 600000 }]]);
  const lines = [before.lines[0], { ...before.lines[1], audio: readyAudio(1, '1番。') }];
  assert.deepEqual(f.message, { ...before, lines, audioUrls: ['/audio/repair_new.wav'],
    audioChunks: [{ url: '/audio/repair_new.wav', sentence: '1番。', emotion: 'sad', line: 1, index: 0 }] });
  assert.deepEqual([result.persisted, result.saved, result.line, f.saves], [true, true, f.message.lines[1], 1]);
});

test('an old reply without lines is voiced whole, with the fixed voice settings, and becomes line 0', async () => {
  const f = setup({ legacy: true, saved: false,
    settings: { aiAdaptiveVoice: false, ttsSpeed: 1.25, ttsTemperature: 0.85, ttsTopK: 22, ttsTopP: 0.92 } });
  const result = await f.recover();
  const [{ sent }] = f.calls;
  assert.deepEqual([sent.text, sent.line_index, sent.emotion, sent.ai_adaptive_voice], ['旧日本語。', 0, 'neutral', false]);
  assert.deepEqual(sent.options, { speed_factor: 1.25, temperature: 0.85, top_k: 22, top_p: 0.92 });
  assert.deepEqual(f.message.lines, [{ index: 0, zh: '旧中文', ja: '旧日本語。', emotion: 'neutral', act: {},
    audio: readyAudio(0, '旧日本語。') }]);
  assert.deepEqual([f.message.audioUrls, result.persisted, result.saved], [['/audio/repair_new.wav'], true, false]);
});

for (const [name, error, options, line] of [
  ['the line is not there', /缺少日文台词/, {}, 5],
  ['an old reply is asked for a second line', /缺少日文台词/, { legacy: true }, 1],
  ['the line has no Japanese', /缺少日文台词/, { legacy: true, message: { japanese: ' ' } }],
  ['the line is too long', /这句台词过长/, { legacy: true, message: { japanese: 'あ'.repeat(2001) } }],
  ['the chat has no voice', /选择当前音色/, { settings: { voiceProfileId: null } }],
  ['the character has text only', /未配置语音权重/, { profiles: [{ id: 7, text_only: true }] }],
  ['the character is the built-in one', /内置文字角色不包含语音/, { profiles: [{ id: 7, is_builtin: true }] }],
  ['the reply may be another one', /回复身份存在冲突/, { message: { turnConflict: true } }],
]) {
  test(`nothing is sent when ${name}`, async () => {
    const f = setup(options);
    await assert.rejects(f.recover(line), error);
    assert.deepEqual([f.calls, f.saves], [[], 0]);
  });
}

for (const [name, error, repair] of [
  ['takes too long', /结果尚未确认，原音频已保留/, () => { throw Object.assign(new Error(), { code: 'REQUEST_TIMEOUT' }); }],
  ['is for another voice', /原音频记录已保留/, reply => ({ ...reply, voice_profile_id: 9 })],
  ['is for another line', /原音频记录已保留/, reply => ({ ...reply, line_index: 0 })],
  ['is for another reply', /原音频记录已保留/, reply => ({ ...reply, message_id: 9 })],
  ['is for another chat', /原音频记录已保留/, reply => ({ ...reply, session_id: 'x' })],
  ['was not stored', /原音频记录已保留/, reply => ({ ...reply, persisted: false })],
  ['says another sentence', /原音频记录已保留/, reply => ({ ...reply, audio: readyAudio(1, '違う。') })],
  ['failed', /原音频记录已保留/, reply => ({ ...reply, audio: { status: 'failed', chunks: [] } })],
]) {
  test(`the old voice stays when the answer ${name}, and the request is not repeated`, async () => {
    const f = setup({ repair }), before = structuredClone(f.message);
    await assert.rejects(f.recover(), error);
    assert.deepEqual([f.message, f.calls.length, f.saves], [before, 1, 0]);
  });
}

const changes = {
  'the player stops': f => f.abort.abort(),
  'another chat is opened': f => { f.active = { ...f.session }; },
  'the chat is being deleted': f => { f.deleting = true; },
  'the voice changes': f => { f.session.settings.voiceProfileId = 9; },
  'the reply is replaced': f => { f.session.messages = []; },
  'the reply turns out to be another one': f => { f.message.serverMessageId = 99; },
  'the question changes': f => { f.message.serverUserMessageId = 8; },
  'a conflict shows up': f => { f.message.turnConflict = true; },
};
const lineChanges = {
  'the lines are replaced': f => { f.message.lines = []; },
  'the line changes': f => { f.message.lines[1].ja = '違う。'; },
  'the line gets another voice': f => { f.message.lines[1].audio = readyAudio(1, '1番。'); },
};
const legacyChanges = {
  'its lines arrive': f => { f.message.lines = []; },
  'the text changes': f => { f.message.content = '新'; },
  'the Japanese changes': f => { f.message.japanese = '新。'; },
  'its voice changes': f => { f.message.audioUrls = []; },
};

for (const [legacy, during] of [[false, 'repair'], [false, 'history'], [true, 'repair'], [true, 'history']]) {
  test(`a voice from the ${during} request is dropped when ${legacy ? 'an old' : 'the'} reply changed`, async () => {
    for (const [name, apply] of Object.entries({ ...changes, ...(legacy ? legacyChanges : lineChanges) })) {
      let release;
      const waiting = new Promise(resolve => { release = resolve; });
      const [line, text] = legacy ? [0, '旧日本語。'] : [1, '1番。'];
      const lines = [{ index: line, ja: text, audio: readyAudio(line, text) }];
      const f = setup({ legacy, repair: during === 'repair' ? reply => waiting.then(() => reply) : conflict,
        history: () => waiting.then(() => ({ session_id: 's', messages: [{ id: 42, role: 'assistant', lines }] })) });
      const pending = assert.rejects(f.recover(), { name: 'AbortError' }, name);
      await tick();
      apply(f);
      const before = structuredClone(f.message);
      release();
      await pending;
      assert.deepEqual([f.message, f.saves], [before, 0], name);
    }
  });
}

test('a line another tab already repaired takes that voice, and only if it fits exactly', async () => {
  const history = edit => () => {
    const line = { ...failedLine(1), audio: readyAudio(1, '1番。', '/audio/repair_other.wav') };
    const message = { id: 42, role: 'assistant', lines: [failedLine(0), line] };
    const page = { session_id: 's', messages: [message] };
    edit?.({ page, message, line, audio: line.audio });
    return page;
  };
  const f = setup({ repair: conflict, history: history() });
  const result = await f.recover();
  assert.deepEqual([result.remoteUpdated, result.persisted, f.message.lines[1].audio.chunks[0].audio_url],
    [true, true, '/audio/repair_other.wav']);
  assert.deepEqual([f.paths(), f.saves], [['regenerate-line', 'history'], 1]);
  assert.deepEqual(f.calls[1].query, { session_id: 's', limit: '1', before_id: '43' });
  for (const edit of [
    () => { throw new Error('offline'); },
    ({ page }) => { page.session_id = 'x'; },
    ({ message }) => { message.id = 9; },
    ({ message }) => { message.lines.pop(); },
    ({ line }) => { line.ja = '違う。'; },
    ({ audio }) => { audio.voice_profile_id = 9; },
    ({ audio }) => { delete audio.generated_at; },
    ({ audio }) => { audio.chunks.push(audio.chunks[0]); },
    ({ audio }) => { audio.chunks[0].audio_url = '/audio/stream.wav'; },
  ]) {
    const refused = setup({ repair: conflict, history: history(edit) });
    await assert.rejects(refused.recover(), /已有其他修复结果/);
    assert.deepEqual([refused.message.lines[1].audio.status, refused.saves, refused.paths()],
      ['failed', 0, ['regenerate-line', 'history']], String(edit));
  }
  const local = setup({ repair: conflict, message: { serverMessageId: undefined } });
  await assert.rejects(local.recover(), /已有其他修复结果/);
  assert.deepEqual(local.paths(), ['regenerate-line'], 'a reply the server never had has no history');
});

const cut = { serverMessageId: undefined, serverUserMessageId: 5 };
const samples = JSON.parse(fs.readFileSync(new URL('./contracts/sse_turn_reply_v1.json', import.meta.url), 'utf8'));
const answer = (status, extra = {}) => () => (
  { ...samples.turn_reply_responses[status], status, session_id: 's', user_message_id: 5, ...extra });

test('two stopped replies with equal words are told apart by the question they answer', async () => {
  const f = setup({ message: cut, identity: ({ user_message_id: user }) => (
    { status: 'ready', session_id: 's', user_message_id: Number(user), message_id: user * 10 }) });
  const second = { ...structuredClone(f.message), id: 'm_other', serverUserMessageId: 6 };
  f.session.messages.push(second);
  await f.recover(1, second);
  await f.recover();
  assert.deepEqual(f.paths(), ['turn-reply', 'regenerate-line', 'turn-reply', 'regenerate-line']);
  assert.deepEqual([f.calls[1].sent.message_id, f.calls[3].sent.message_id], [60, 50]);
  assert.deepEqual([f.message.serverMessageId, second.serverMessageId, f.saves], [50, 60, 4]);
});

test('a reply the server never saved is repaired in this browser only', async () => {
  for (const [message, lookups] of [[cut, 1], [{ serverMessageId: undefined }, 0]]) {
    const f = setup({ message, identity: answer('unanswered') });
    const result = await f.recover();
    assert.deepEqual([f.calls.length, f.calls.at(-1).sent.message_id, result.persisted], [lookups + 1, null, false]);
    assert.equal(f.message.serverMessageId, undefined);
  }
  const changed = setup({ message: cut, identity: () => {
    changed.message.serverUserMessageId = 6;
    return answer('ready')();
  } });
  await assert.rejects(changed.recover(), { name: 'AbortError' });
  assert.deepEqual([changed.paths(), changed.message.serverMessageId], [['turn-reply'], undefined]);
});

test('the lookup of a reply asks again only while that can help', async () => {
  const fail = data => () => { throw Object.assign(new Error('失败'), data); };
  const ask = async (steps, options = {}) => {
    const urls = [];
    const request = async (url, { method }, { timeoutMs }) => {
      urls.push([url, method, timeoutMs]);
      return steps[Math.min(urls.length, steps.length) - 1]();
    };
    const params = { sessionId: 's', userMessageId: 5, delayMs: 1, request, ...options };
    const outcome = await resolveTurnReplyIdentity(params)
      .then(result => result.messageId ?? result.status, error => error.message);
    return [outcome, urls.length, urls[0]];
  };
  for (const [steps, outcome, tries] of [
    [[answer('ready')], /^102$/, 1],
    [[answer('pending'), answer('unavailable'), answer('ready')], /^102$/, 3],
    [[answer('unanswered')], /^unanswered$/, 1],
    [[answer('pending')], /尚未就绪/, 3],
    [[answer('unavailable')], /服务暂不可读/, 3],
    [[fail({ status: 500 })], /服务暂不可读/, 3],
    [[fail({ code: 'REQUEST_TIMEOUT' })], /查询中断回复超时/, 3],
    [[fail({ status: 401 })], /^失败$/, 1],
    [[fail({ status: 403 })], /^失败$/, 1],
    [[fail({ name: 'AbortError' })], /操作已取消/, 1],
    [[answer('gone')], /已被删除或清空/, 1],
    [[answer('ambiguous')], /多条匹配/, 1],
    [[answer('new')], /未知的回复状态/, 1],
    [[answer('ready', { message_id: 0 })], /有效的回复编号/, 1],
    [[answer('ready', { session_id: 'x' })], /不匹配/, 1],
    [[answer('ready', { user_message_id: 6 })], /不匹配/, 1],
  ]) {
    const [result, count, first] = await ask(steps);
    assert.match(String(result), outcome);
    assert.equal(count, tries, String(outcome));
    assert.deepEqual(first, ['/api/chat/turn-reply?session_id=s&user_message_id=5', 'GET', 2500]);
  }
  const stop = new AbortController();
  const waiting = ask([answer('pending')], { signal: stop.signal, delayMs: 60000, totalBudgetMs: 90000 });
  await tick();
  stop.abort();
  assert.deepEqual((await waiting).slice(0, 2), ['操作已取消', 1]);
  assert.deepEqual((await ask([answer('ready')], { signal: stop.signal })).slice(0, 2), ['操作已取消', 0]);
});
