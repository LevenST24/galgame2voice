// The page's side of one streamed reply: reading the frames, what the server is asked, errors, waiting and stopping.
import assert from 'node:assert/strict';
import test from 'node:test';
import { streamChat } from '../frontend/src/ai.js';
import { fakeClock, microtasks } from './helpers/adv_dom.mjs';

const encoder = new TextEncoder();
const frame = (event, data) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
const HEARTBEAT = ': keep-alive\n\n';
const KEPT = /已收到的台词保留在「对话记录」/;

// A fetch whose response body arrives in the given pieces and then closes.
const body = (...pieces) => async () => new Response(new ReadableStream({
  start(output) {
    for (const piece of pieces) output.enqueue(typeof piece === 'string' ? encoder.encode(piece) : piece);
    output.close();
  },
}));

function readReply(fetch, options = {}) {
  const seen = [];
  return new Promise(resolve => streamChat({
    prompt: '你好', sessionId: 's', ...options, fetch,
    onChunk: (full, delta) => seen.push(['text', full, delta]),
    onAudio: (url, position, sentence, meta) => seen.push(['audio', url, position, sentence, meta]),
    onEvent: (type, data) => seen.push([type, data]),
    onEnd: (text, meta) => resolve({ text, meta, seen }),
  }));
}

test('a reply reads the same wherever the network cuts it', async () => {
  const line = { index: 0, zh: '早安。😀', ja: 'おはよう。' };
  const audio = { audio_url: '/audio/a.wav', sentence: 'おはよう。', emotion: 'happy', line: 0, index: 0 };
  const bytes = encoder.encode([
    ': keep-alive\r\n\r\n',
    `event:line\r\ndata:${JSON.stringify(line)}\r\n\r\n`,
    `event:   audio_chunk\r\ndata:   ${JSON.stringify(audio)}\r\n`, // The event name ends with its data...
    'data: {"delta_chinese":"早安。"}\r\n\r\n',
    'event: audio_chunk\n\n', // ...and at an empty frame.
    'event: message\ndata: {"delta_chinese":"😀"}\n\n',
    'data: {broken\n\nretry: 5\n\n',
    'event: done\ndata: {"chinese":"早安。😀","japanese":"おはよう。"}', // The last line has no line end.
  ].join(''));
  const whole = await readReply(body(bytes));
  assert.deepEqual(whole.seen, [['line', line], ['audio_chunk', audio],
    ['audio', '/audio/a.wav', 0, 'おはよう。', { emotion: 'happy', line: 0, chunkIndex: 0 }],
    ['text', '早安。', '早安。'], ['text', '早安。😀', '😀']]);
  assert.deepEqual([whole.text, whole.meta.japanese, whole.meta.error], ['早安。😀', 'おはよう。', null]);
  for (let cut = 1; cut < bytes.length; cut++) {
    assert.deepEqual(await readReply(body(bytes.subarray(0, cut), bytes.subarray(cut))), whole, `cut at byte ${cut}`);
  }
  assert.deepEqual(await readReply(body(...Array.from(bytes, byte => Uint8Array.of(byte)))), whole);
});

test('the request carries the player settings, voice choices and flags', async () => {
  const sliders = { ttsSpeed: 1.1, ttsTopK: 15.2, ttsTopP: 0.85, ttsTemperature: 0.6 };
  const fixed = { prompt: '你好', session_id: 's', stream: true,
    utc_offset_minutes: 0 - new Date().getTimezoneOffset() };
  for (const [options, expected] of [
    [{}, {}],
    [{ retryOfMessageId: -3, redoEdited: true, settings: { ...sliders, aiAdaptiveVoice: true } },
      { reply_format: 'lines', ai_adaptive_voice: true, tts_options: { ai_adaptive_voice: true } }],
    [{ retryOfMessageId: 7, preset: 'warm', picture: 'a.jpg', resend: true, redoReplyId: 5, redoEdited: true,
      interruptVoiceTail: true, settings: { ...sliders, voiceProfileId: 3, temperature: 0.7, maxContext: 12.6,
        topP: 0.9, maxTokens: 256.4, freqPenalty: 0.1, presPenalty: 0.2, advOutfit: 'maid', aiAdaptiveVoice: false } },
    { retry_of_message_id: 7, preset: 'warm', picture: 'a.jpg', resend: true, redo_reply_id: 5, redo_edited: true,
      interrupt_voice_tail: true, voice_profile_id: 3, temperature: 0.7, max_context: 13, top_p: 0.9, max_tokens: 256,
      frequency_penalty: 0.1, presence_penalty: 0.2, outfit: 'maid', reply_format: 'lines', ai_adaptive_voice: false,
      tts_options: { speed: 1.1, top_k: 15, top_p: 0.85, temperature: 0.6, ai_adaptive_voice: false } }],
  ]) {
    let request;
    await readReply((url, init) => {
      request = [url, init.method, JSON.parse(init.body)];
      return body(frame('done', {}))();
    }, options);
    assert.deepEqual(request, ['/api/chat/stream', 'POST', { ...fixed, ...expected }]);
  }
});

const voiced = (name, line = 0) => ({
  audio_url: `/audio/${name}.wav`, sentence: `${name}。`, emotion: 'calm', line, index: line,
});
const chunk = (name, line) => frame('audio_chunk', voiced(name, line));
const done = data => frame('done', { chinese: '终稿', japanese: '全文。', ...data });

for (const [name, frames, voices, japanese] of [
  ['a repeated line 0 throws the draft and its voice away', [
    frame('line', { index: 0, zh: '草稿' }), chunk('draft'), frame('audio_chunk_error', { error: 'busy' }),
    frame('line', { index: 0, zh: '正稿' }), chunk('real'), done({ japanese: '' }),
  ], ['real'], 'real。'],
  ['sentences missing from the stream are filled in, equal ones each in its place',
    [chunk('a'), done({ chunks: [voiced('a'), voiced('b', 1), voiced('b', 2)] })], ['a', 'b', 'b'], '全文。'],
  ['voice that is not part of the final reply is dropped',
    [chunk('thought'), chunk('a'), done({ chunks: [voiced('a')] })], ['a'], '全文。'],
]) {
  test(`the final frame settles the reply: ${name}`, async () => {
    const { text, meta, seen } = await readReply(body(...frames));
    assert.equal(text, '终稿');
    assert.deepEqual(seen.findLast(([type]) => type === 'text'), ['text', '终稿', '']);
    assert.deepEqual(meta.audioUrls, voices.map(voice => `/audio/${voice}.wav`));
    assert.deepEqual(meta.chunks.map(c => [c.url, c.sentence, c.emotion]),
      voices.map(voice => [`/audio/${voice}.wav`, `${voice}。`, 'calm']));
    assert.deepEqual([meta.japanese, meta.error, meta.audioError, meta.cancelled], [japanese, null, null, false]);
  });
}

test('what the server says about the finished reply reaches the page', async () => {
  const same = { truncated: true, emotion: 'happy', affection: { score: 5 }, choices: ['去'], telemetry: {}, lines: [] };
  const { meta } = await readReply(body(done({ ...same, message_id: 9, latency_ms: 120, story_event: { id: 'e' },
    remembered: ['海边'], tts_params: { speed: 1 }, reply_format: 'lines', total_audio_url: '/audio/whole.wav' })));
  assert.deepEqual(meta, { ...same, messageId: 9, latencyMs: 120, storyEvent: { id: 'e' }, remembered: ['海边'],
    ttsParams: { speed: 1 }, replyFormat: 'lines', japanese: '全文。', audioUrls: ['/audio/whole.wav'], chunks: [],
    cancelled: false, error: null, errorCode: null, audioError: null });
});

test('every failure says in Chinese what to do next', async () => {
  const http = (status, text) => async () => new Response(text, { status });
  const text = frame('text', { delta_chinese: '半句' });
  const provider = { summary_zh: '额度不足。', action_zh: '请充值后重新发送', diagnostic_code: 'QUOTA' };
  for (const [fetch, error, code] of [
    [body(frame('error', provider)), /^额度不足：请充值后重新发送$/, 'quota'],
    [body(text, frame('error', provider)), /^额度不足。已收到的台词保留.*里。直接输入下一句即可继续对话。$/, 'quota'],
    [body(text, frame('error', { ...provider, action_zh: '请稍后再试' })), /对话记录」里。请稍后再试$/, 'quota'],
    [body(text, frame('error', { error_code: 'turn_unavailable' })), /^对话已被删除或清空，/, 'turn_unavailable'],
    [body(frame('error', { error: 'raw' })), /检查「设置中心」中的模型地址、密钥与模型名称，再重新发送/, null],
    [body(text, frame('error', { error: 'raw' })), KEPT, null],
    [body(frame('ping', {})), /提前结束，没有收到回复.*重新发送上一条消息/, null],
    [body(text), /提前结束，已收到的台词保留/, null],
    [http(400, JSON.stringify({ ...provider, error_code: 'bad_key' })), /^额度不足：请充值后重新发送$/, 'bad_key'],
    [http(502, '<html>502 Bad Gateway</html>'), /运行状态/, null],
    [http(401, 'Unauthorized'), /访问令牌/, null],
    [async () => ({ ok: true, body: null }), /不支持流式响应/, null],
  ]) {
    const { meta } = await readReply(fetch);
    assert.match(meta.error, error);
    assert.deepEqual([meta.errorCode, meta.cancelled], [code, false]);
  }
  const { meta } = await readReply(body(frame('audio_chunk_error', { error: 'GPT-SoVITS timeout' }), done()));
  assert.equal(meta.error, null, 'a voice that failed does not fail the reply');
  assert.match(meta.audioError, /语音/);
});

// A reply on a fake clock: `after` waits and then delivers bytes.
async function waitingReply(t, { voiceBudget = 1000, idleTimeoutMs = 100 } = {}) {
  const clock = fakeClock(), ends = [], cleared = new Set();
  t.mock.method(globalThis, 'setTimeout', clock.setTimeout);
  t.mock.method(globalThis, 'clearTimeout', id => cleared.add(id) && clock.clearTimeout(id));
  t.mock.method(globalThis.performance, 'now', clock.now);
  const h = { clock, ends, released: 0 };
  let next;
  const reader = {
    read: () => new Promise((resolve, reject) => { next = { resolve, reject }; }),
    cancel: async () => { h.released++; },
    releaseLock() {},
  };
  const headers = new Headers({ 'X-G2V-Progress-Policy': '1', 'X-G2V-Voice-Job-Timeout-Ms': String(voiceBudget) });
  h.stop = streamChat({
    prompt: '你好', idleTimeoutMs, onEnd: (text, meta) => ends.push({ text, ...meta }),
    fetch: async (_url, { signal }) => {
      h.signal = signal;
      return { ok: true, body: { getReader: () => reader }, headers };
    },
  });
  t.after(() => {
    h.stop();
    t.mock.restoreAll();
  });
  await microtasks();
  h.tick = async ms => {
    clock.tick(ms);
    await microtasks();
  };
  h.after = async (ms, bytes) => {
    await h.tick(ms);
    next.resolve({ done: false, value: encoder.encode(bytes) });
    await microtasks();
  };
  h.drop = async () => {
    next.reject(new TypeError('network error'));
    await microtasks();
  };
  h.heartbeats = async (count, everyMs) => {
    for (let i = 0; i < count; i++) await h.after(everyMs, HEARTBEAT);
  };
  // The computer sleeps: no timer runs, and every overdue one fires on wake (Chrome and Edge on Windows).
  h.sleep = async (ms, { heartbeatFirst = false } = {}) => {
    const overdue = [...clock.timers].filter(([, timer]) => timer.due <= clock.now() + ms);
    for (const [id] of overdue) clock.timers.delete(id);
    await (heartbeatFirst ? h.after(ms, HEARTBEAT) : h.tick(ms));
    for (const [id, timer] of overdue) if (!cleared.has(id)) timer.fn();
    await microtasks();
  };
  return h;
}

function assertTimedOut(h) {
  assert.equal(h.ends.length, 1);
  assert.match(h.ends[0].error, /超时/);
  assert.deepEqual([h.ends[0].errorCode, h.ends[0].cancelled], ['stream_idle_timeout', false]);
  assert.deepEqual([h.signal.aborted, h.clock.timers.size], [true, 0]);
}
const voiceJob = status => frame('voice_job', { index: 0, status });
const text = words => frame('text', { delta_chinese: words });

for (const [name, bytes, isProgress] of [
  ['a heartbeat', HEARTBEAT, false],
  ['an unknown event', frame('ping', { alive: true }), false],
  ['an unfinished frame', 'event: text\ndata: {"delta_chinese":"', false],
  ['empty text', text(' '), false],
  ['progress without a stage', frame('progress', { stage: ' ' }), false],
  ['a line without words', frame('line', { index: 0, zh: '', ja: '' }), false],
  ['a line without its number', frame('line', { zh: '你好' }), false],
  ['an unsettled voice', frame('line_audio', { line: 0, status: 'pending' }), false],
  ['text', text('好'), true],
  ['thinking', frame('progress', { stage: 'thinking' }), true],
  ['a line', frame('line', { index: 0, zh: '', ja: 'はい' }), true],
  ['a voiced sentence', frame('audio_chunk', { audio_url: '/audio/a.wav' }), true],
  ['a voice that failed', frame('audio_chunk_error', { error: 'busy' }), true],
  ['a settled voice', frame('line_audio', { line: 0, status: 'skipped' }), true],
]) {
  test(`${name} ${isProgress ? 'gives the reply more time' : 'cannot keep a silent reply waiting'}`, async t => {
    const h = await waitingReply(t);
    await h.after(80, bytes);
    await h.tick(30);
    if (!isProgress) return assertTimedOut(h);
    assert.equal(h.ends.length, 0);
    await h.after(50, frame('done', { chinese: '好' }));
    assert.deepEqual(h.ends.map(end => [end.text, end.error]), [['好', null]]);
    assert.equal(h.clock.timers.size, 0);
  });
}

test('a slow voice may take longer than the model, until it is finished; the words received are kept', async t => {
  const h = await waitingReply(t);
  await h.after(0, voiceJob('started'));
  await h.after(80, text('好'));
  await h.heartbeats(8, 50);
  await h.after(0, voiceJob('finished'));
  await h.after(80, voiceJob('finished'));
  assert.equal(h.ends.length, 0);
  await h.tick(21);
  assertTimedOut(h);
  assert.deepEqual([h.ends[0].text, h.released], ['好', 1], 'and the connection is let go');
  assert.match(h.ends[0].error, KEPT);
  assert.doesNotMatch(h.ends[0].error, /重新发送/);
});

test('starting a voice twice cannot stretch its limit', async t => {
  const h = await waitingReply(t);
  await h.after(0, voiceJob('started'));
  await h.heartbeats(9, 99);
  await h.after(0, voiceJob('started'));
  await h.heartbeats(1, 99);
  assert.equal(h.ends.length, 0);
  await h.tick(99);
  assertTimedOut(h);
});

for (const [name, voiceStarted, heartbeatFirst] of [
  ['while a line is voiced', true, false],
  ['while the model thinks', false, false],
  ['with a heartbeat waiting', false, true],
  ['while voiced, with a heartbeat waiting', true, true],
]) {
  test(`the computer sleeping ${name} does not end the reply`, async t => {
    const h = await waitingReply(t, { idleTimeoutMs: 120000, voiceBudget: 600000 });
    if (voiceStarted) await h.after(0, voiceJob('started'));
    await h.heartbeats(6, 5000);
    await h.sleep(240000, { heartbeatFirst });
    if (voiceStarted) await h.heartbeats(14, 30000);
    assert.equal(h.ends.length, 0, h.ends[0]?.error);
    await h.after(1000, frame('done', { chinese: '醒了' }));
    assert.deepEqual([h.ends[0].text, h.ends[0].error], ['醒了', null]);
  });
}

test('a connection that died during the sleep ends one waiting time after wake, also for a voice', async t => {
  const h = await waitingReply(t, { idleTimeoutMs: 120000, voiceBudget: 600000 });
  await h.after(0, voiceJob('started'));
  await h.sleep(240000);
  await h.tick(119999);
  assert.equal(h.ends.length, 0);
  await h.tick(1);
  assertTimedOut(h);
});

test('stopping by hand is a cancellation, once, and never a timeout', async t => {
  const h = await waitingReply(t);
  await h.after(0, text('半句'));
  h.stop();
  h.stop();
  await h.tick(500);
  assert.deepEqual(h.ends.map(end => [end.text, end.cancelled, end.error]), [['半句', true, null]]);
  assert.deepEqual([h.signal.aborted, h.released, h.clock.timers.size], [true, 1, 0]);
});

for (const [hostname, before, after] of [
  ['127.0.0.1', /启动\.bat.*刷新网页再试/, /启动\.bat/],
  ['192.168.1.23', /Wi-Fi/, /Wi-Fi/],
]) {
  test(`a dropped connection on ${hostname} says what to check, and that received lines are kept`, async t => {
    globalThis.location = { hostname };
    t.after(() => { delete globalThis.location; });
    for (const received of [false, true]) {
      const h = await waitingReply(t);
      if (received) await h.after(0, frame('line', { index: 0, zh: '早上好', ja: 'おはよう' }));
      await h.drop();
      const { error } = h.ends[0];
      assert.match(error, received ? after : before);
      assert.equal(KEPT.test(error), received);
      if (received) assert.doesNotMatch(error, /再试|重新发送/);
      if (hostname !== '127.0.0.1') assert.doesNotMatch(error, /启动\.bat/);
    }
  });
}
