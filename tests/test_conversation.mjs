import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createConversation } from '../frontend/src/conversation.js';
import { mergeChatBackup } from '../frontend/src/chat_backup.js';
import { fetchAndCacheAudio as loadAndCacheAudio } from '../frontend/src/cache.js';
import { fakeChatStream, tick } from './helpers/chat_stream.mjs';

function presentationEvents(app) {
  const events = [];
  for (const type of ['line', 'line_audio', 'done', 'error', 'cancelled']) {
    app.conversation.on(type, event => events.push({ type, ...event }));
  }
  return events;
}

const finalLine = (index, status = 'ready') => ({ index, zh: `终稿第${index}句`, ja: `最終${index}。`,
  emotion: 'gentle', act: {}, audio: { status, chunks: status === 'ready' ? [{ index: 0, audio_url: `/audio/final${index}.wav` }] : [] } });

test('final reply: non-lines line shown before audio stays off stored history', async () => {
  const app = setup();
  const events = presentationEvents(app);
  app.conversation.send('旧格式迟到语音');
  const request = app.stream.requests[0];
  await request.event('line', {
    index: 0, zh: '早安。下次见。', ja: 'おはよう。また今度。', emotion: 'happy', act: {},
  });
  assert.equal(events.filter(event => event.type === 'line').length, 1);
  assert.equal(app.session.messages.filter(message => message.role === 'assistant').length, 0);
  await request.event('line_audio', {
    line: 0, status: 'ready',
    chunks: [
      { index: 0, line: 0, audio_url: '/audio/a.wav', sentence: 'おはよう。' },
      { index: 1, line: 0, audio_url: '/audio/b.wav', sentence: 'また今度。' },
    ],
  });
  await request.onEnd('早安。下次见。', {
    japanese: 'おはよう。また今度。', lines: null, reply_format: 'unknown',
  });
  assert.equal(events.filter(event => event.type === 'line').length, 1);
  assert.equal(app.session.messages.at(-1).lines, undefined);
  assert.equal(events.at(-1).type, 'done');
});

test('final reply: whole-reply format reaches the stage without changing stored line identity', async () => {
  const app = setup(); app.session.settings.advReplyFormat = 'legacy';
  const events = presentationEvents(app);
  app.conversation.send('旧格式');
  const request = app.stream.requests[0];
  assert.equal(request.reply_format, 'lines');
  await request.onEnd('终稿中文', { japanese: '最終の日本語。', total_audio_url: '/audio/whole.wav' });
  assert.deepEqual(events.map(event => event.type), ['line', 'line_audio', 'done']);
  assert.equal(events[0].line.zh, '终稿中文');
  assert.equal(events[0].line.ja, '最終の日本語。');
  assert.equal(events[1].status, 'ready');
  assert.deepEqual(events[1].chunks.map(chunk => chunk.audio_url), ['/audio/whole.wav']);
  const stored = app.session.messages.at(-1);
  assert.equal(stored.lines, undefined, 'presentation line zero is not a server history line');
  assert.equal(events.at(-1).message, stored);
});

test('final reply: terminal-only structured lines are delivered in order before completion', async () => {
  const app = setup(); const events = presentationEvents(app);
  app.conversation.send('终稿给出台词');
  await app.stream.requests[0].onEnd('', { lines: [finalLine(1), finalLine(0)] });
  assert.deepEqual(events.filter(event => event.type === 'line').map(event => event.line.index), [0, 1]);
  assert.deepEqual(events.filter(event => event.type === 'line_audio').map(event => event.line), [0, 1]);
  assert.equal(events.at(-1).type, 'done');
  assert.equal(app.session.messages.at(-1).lines.length, 2);
});

test('final reply: completes missing lines without replaying an already announced line or audio', async () => {
  const app = setup(); const events = presentationEvents(app);
  app.conversation.send('部分事件已收到');
  const request = app.stream.requests[0];
  await request.event('line', finalLine(0));
  await request.event('line_audio', { line: 0, ...finalLine(0).audio });
  await request.onEnd('', { lines: [finalLine(0), finalLine(1)] });
  assert.deepEqual(events.filter(event => event.type === 'line').map(event => event.line.index), [0, 1]);
  assert.deepEqual(events.filter(event => event.type === 'line_audio').map(event => event.line), [0, 1]);
});

test('final reply: terminal audio releases a line whose earlier audio event was absent', async () => {
  const app = setup(); const events = presentationEvents(app);
  app.conversation.send('等待音频');
  const request = app.stream.requests[0];
  await request.event('line', finalLine(0));
  await request.onEnd('', { lines: [finalLine(0)] });
  assert.equal(events.filter(event => event.type === 'line').length, 1);
  assert.equal(events.filter(event => event.type === 'line_audio').length, 1);
  assert.equal(events.find(event => event.type === 'line_audio').status, 'ready');
});

test('final reply: a pending audio result at stream completion becomes an explicit failure', async () => {
  const app = setup(); const events = presentationEvents(app);
  app.conversation.send('没有音频');
  const request = app.stream.requests[0];
  await request.event('line', finalLine(0));
  await request.onEnd('', { lines: [finalLine(0, 'pending')] });
  assert.equal(events.find(event => event.type === 'line_audio')?.status, 'failed');
});

test('final reply: Japanese-only whole reply is saved and presented', async () => {
  const app = setup(); const events = presentationEvents(app);
  app.conversation.send('只有日文');
  await app.stream.requests[0].onEnd('', { japanese: '日本語だけの回答。' });
  assert.equal(app.session.messages.at(-1).role, 'assistant');
  assert.equal(app.session.messages.at(-1).japanese, '日本語だけの回答。');
  assert.equal(events.find(event => event.type === 'line')?.line.ja, '日本語だけの回答。');
});

test('final reply: presentation keeps duplicate audio URLs in their sentence positions', async () => {
  const app = setup(); const events = presentationEvents(app);
  app.conversation.send('重复句');
  const request = app.stream.requests[0];
  await request.event('audio_chunk', { audio_url: '/audio/same.wav', sentence: 'はい。' });
  await request.event('audio_chunk', { audio_url: '/audio/same.wav', sentence: 'はい。' });
  await request.onEnd('是的。是的。');
  const audio = events.find(event => event.type === 'line_audio');
  assert.deepEqual(audio?.chunks.map(chunk => chunk.audio_url), ['/audio/same.wav', '/audio/same.wav']);
  assert.deepEqual(audio.chunks.map(chunk => chunk.sentence), ['はい。', 'はい。']);
});

test('final reply: failure does not start playback of a partial legacy reply', async () => {
  const app = setup(); const events = presentationEvents(app);
  app.conversation.send('中断');
  const request = app.stream.requests[0];
  await request.onChunk('已收到的部分');
  await request.onEnd('', { error: '模拟连接中断' });
  assert.deepEqual(events.map(event => event.type), ['error']);
  assert.equal(app.session.messages.at(-1).content, '已收到的部分');
});

test('final reply: listeners cannot start another request before final presentation is settled', async () => {
  const app = setup();
  const attempts = [];
  app.conversation.on('line', () => attempts.push(app.conversation.send('不能抢先发出')));
  app.conversation.send('终稿');
  await app.stream.requests[0].onEnd('终稿内容');
  assert.deepEqual(attempts, [false]);
  assert.equal(app.stream.requests.length, 1);
  assert.equal(app.conversation.busy, false);
});

function setup({ voiceMode = false, fetchHistory, fetchAndCacheAudio = null } = {}) {
  const session = { id: 's', title: '新对话', settings: { temperature: 0.7, voiceProfileId: 3 }, messages: [] };
  const state = { activeId: 's', global: { voiceMode, ttsPreset: 'balanced' } };
  const stream = fakeChatStream(); let deleting = false;
  const saves = [], persisted = [], cached = [], recordings = [], blocked = [], audio = [];
  let sequence = 0, currentVoice = null, control = null;
  const audioPlayer = {
    isPlaying: false, currentMsgId: null, paused: false,
    pause() { this.paused = true; }, resume() { this.paused = false; },
    interrupt(ms) { this.isPlaying = false; audio.push(['interrupt', ms]); },
  };
  const saveState = () => saves.push({ busy: conversation.busy, messages: structuredClone(session.messages) });
  const conversation = createConversation({
    state, getActive: () => session, getSession: id => id === session.id ? session : null,
    uid: prefix => `${prefix}_${++sequence}`, saveState,
    addMessage(role, content) {
      const message = { id: `m_${++sequence}`, role, content, ts: Date.now() };
      session.messages.push(message); session.title = content; saveState(); return message;
    },
    persistSession: async s => persisted.push(s.id), isSessionDeleting: () => deleting,
    audioStore: new Map(), putCachedAudioBlob: (...args) => recordings.push(args),
    fetchAndCacheAudio: fetchAndCacheAudio || (async url => cached.push(url)), audioPlayer,
    getCurrentVoice: () => currentVoice,
    stopCurrentVoice: () => { currentVoice = null; audioPlayer.interrupt(40); },
    getAudioControl: () => control, onBlocked: reason => blocked.push(reason),
    fetch: stream.fetch, ...(fetchHistory ? { fetchHistory } : {}),
  });
  return { conversation, session, state, stream, saves, persisted, cached, recordings, blocked, audio, audioPlayer,
    get voice() { return currentVoice; }, set control(value) { control = value; }, setDeleting: value => { deleting = value; } };
}

const voiceChunk = (line, url) => ['audio_chunk', { index: line, line, audio_url: url, sentence: `${line}。` }];

test('voice warm-up downloads one clip at a time in line order', async t => {
  const started = [], finish = new Map();
  const app = setup({ fetchAndCacheAudio: url => {
    started.push(url); return new Promise(resolve => finish.set(url, resolve));
  } });
  t.after(() => app.conversation.stop());
  app.conversation.send('三句台词');
  await app.stream.requests[0].packet([0, 1, 2].map(i => voiceChunk(i, `/audio/l${i}.wav`)));
  assert.deepEqual(started, ['/audio/l0.wav'], 'later lines took bandwidth from the line on stage');
  finish.get('/audio/l0.wav')(null); await tick();
  assert.deepEqual(started, ['/audio/l0.wav', '/audio/l1.wav']);
  finish.get('/audio/l1.wav')(null); await tick();
  assert.deepEqual(started, ['/audio/l0.wav', '/audio/l1.wav', '/audio/l2.wav']);
});

test('a queued voice warm-up starts its 15 s deadline only when it runs', async t => {
  const responses = new Map(), signals = new Map(), realFetch = globalThis.fetch;
  globalThis.fetch = (url, { signal }) => {
    signals.set(url, signal); return new Promise(resolve => responses.set(url, resolve));
  };
  const app = setup({ fetchAndCacheAudio: loadAndCacheAudio });
  t.after(() => { app.conversation.stop(); globalThis.fetch = realFetch; });
  t.mock.timers.enable({ apis: ['setTimeout'] });
  app.conversation.send('慢速网络');
  const settle = async () => { for (let i = 0; i < 10; i++) await new Promise(resolve => setImmediate(resolve)); };
  const [first, second] = ['/audio/slow-net-0.wav', '/audio/slow-net-1.wav'];
  void app.stream.requests[0].packet([voiceChunk(0, first), voiceChunk(1, second)]);
  await settle();
  assert.deepEqual([...signals.keys()], [first]);
  t.mock.timers.tick(14000);
  responses.get(first)(new Response(new Blob(['RIFF line zero'], { type: 'audio/wav' })));
  await settle();
  assert.deepEqual([...signals.keys()], [first, second]);
  t.mock.timers.tick(14000);
  assert.equal(signals.get(second).aborted, false, 'time spent queued counted against its deadline');
  t.mock.timers.tick(1500);
  assert.equal(signals.get(second).aborted, true, 'its own 15 s deadline still applies once it runs');
});

test('a new message aborts the previous reply warm-up and drops its remaining queue', async t => {
  const signals = new Map(), realFetch = globalThis.fetch;
  globalThis.fetch = (url, { signal }) => {
    signals.set(url, signal); return new Promise(() => {});
  };
  const app = setup({ fetchAndCacheAudio: loadAndCacheAudio });
  t.after(() => { app.conversation.stop(); globalThis.fetch = realFetch; });
  app.conversation.send('第一轮');
  await app.stream.requests[0].packet([voiceChunk(0, '/audio/turn1-0.wav'), voiceChunk(1, '/audio/turn1-1.wav')]);
  await app.stream.requests[0].onEnd('第一轮完成');
  await tick();
  assert.deepEqual([...signals.keys()], ['/audio/turn1-0.wav']);

  app.conversation.send('第二轮');
  await app.stream.requests[1].packet([voiceChunk(0, '/audio/turn2-0.wav')]);
  await tick();
  assert.equal(signals.get('/audio/turn1-0.wav')?.aborted, true, 'previous reply warm-up kept using bandwidth');
  assert.deepEqual([...signals.keys()], ['/audio/turn1-0.wav', '/audio/turn2-0.wav'], 'new reply warm-up stayed blocked');
});

test('stop and draft line-zero reset abort and clear stale warm-ups', async t => {
  const signals = new Map(), realFetch = globalThis.fetch;
  globalThis.fetch = (url, { signal }) => {
    signals.set(url, signal); return new Promise(() => {});
  };
  const app = setup({ fetchAndCacheAudio: loadAndCacheAudio });
  t.after(() => { app.conversation.stop(); globalThis.fetch = realFetch; });

  app.conversation.send('草稿重置');
  const req1 = app.stream.requests[0];
  await req1.event('line', { index: 0, zh: '草稿', ja: '下書き', emotion: '', act: {} });
  await req1.packet([voiceChunk(0, '/audio/draft-0.wav'), voiceChunk(1, '/audio/draft-1.wav')]);
  await tick();
  assert.deepEqual([...signals.keys()], ['/audio/draft-0.wav']);

  await req1.event('line', { index: 0, zh: '正稿', ja: '本番', emotion: '', act: {} });
  await req1.packet([voiceChunk(0, '/audio/real-0.wav'), voiceChunk(1, '/audio/real-1.wav')]);
  await tick();
  assert.equal(signals.get('/audio/draft-0.wav')?.aborted, true, 'discarded draft warm-up was not aborted');
  assert.deepEqual([...signals.keys()], ['/audio/draft-0.wav', '/audio/real-0.wav']);

  app.conversation.stop();
  await tick();
  assert.equal(signals.get('/audio/real-0.wav')?.aborted, true, 'stop did not abort active warm-up');
  assert.equal(signals.has('/audio/real-1.wav'), false, 'stop did not drop queued warm-ups');
});

test('send explicitly reports acceptance and busy includes loading/deleting', () => {
  const h = setup();
  assert.equal(h.conversation.send(' '), false);
  h.session.loadingOlder = true; assert.equal(h.conversation.busy, true); assert.equal(h.conversation.send('问题'), false);
  h.session.loadingOlder = false; h.setDeleting(true);
  assert.equal(h.conversation.busy, true); assert.equal(h.conversation.send('问题'), false);
  h.setDeleting(false); assert.equal(h.conversation.busy, false);
  assert.equal(h.conversation.send('问题'), true); assert.equal(h.conversation.send('忙碌'), false);
  h.conversation.stop();
});

test('one failing UI listener cannot block the request, other listeners or saving the reply', async t => {
  const h = setup();
  const errors = [], seen = [];
  t.mock.method(console, 'error', (...args) => errors.push(args));
  for (const type of ['turnstart', 'text', 'line', 'line_audio', 'done']) {
    h.conversation.on(type, () => { throw new Error(`synthetic ${type} failure`); });
    h.conversation.on(type, () => seen.push(type));
  }
  assert.equal(h.conversation.send('测试请求'), true);
  assert.equal(h.stream.requests.length, 1);
  const request = h.stream.requests[0];
  await request.onChunk('已收到');
  await request.event('line', finalLine(0));
  await request.event('line_audio', { line: 0, ...finalLine(0).audio });
  await request.onEnd('已收到', { lines: [finalLine(0)] });
  assert.deepEqual(seen, ['turnstart', 'text', 'line', 'line_audio', 'done']);
  assert.equal(errors.length, seen.length);
  assert.equal(h.conversation.busy, false);
  assert.equal(h.session.messages.at(-1).content, '已收到');
  assert.equal(h.stream.requests.length, 1, 'a UI error must not resend the request');
});

test('canRetry is pure and matches retry eligibility, including partial failure', async () => {
  const h = setup(); h.conversation.send('问题');
  await h.stream.requests[0].onEnd('', { error: '离线' });
  const user = h.session.messages[0], before = structuredClone(user);
  assert.equal(h.conversation.canRetry(user), true); assert.deepEqual(user, before);
  assert.equal(h.stream.requests.length, 1);
  h.session.loadingOlder = true; assert.equal(h.conversation.canRetry(user), false); h.conversation.retry(user);
  h.session.loadingOlder = false; h.setDeleting(true); assert.equal(h.conversation.canRetry(user), false); h.conversation.retry(user);
  h.setDeleting(false); assert.equal(h.stream.requests.length, 1);
  h.conversation.retry(user); assert.equal(h.stream.requests.length, 2); assert.equal(h.conversation.canRetry(user), false);
  await h.stream.requests[1].event('line', { index: 0, zh: '部分', ja: '', emotion: '', act: {} });
  await h.stream.requests[1].onEnd('', { error: '中断' });
  assert.equal(h.conversation.canRetry(user), false); h.conversation.retry(user);
  assert.equal(h.stream.requests.length, 2); assert.equal(h.session.messages.length, 2);
});

test('normal turn emits in order, sends the same payload, and saves before unlocking', async () => {
  const app = setup();
  const events = [];
  for (const type of ['turnstart', 'text', 'audio_chunk', 'done', 'error', 'cancelled']) {
    app.conversation.on(type, payload => events.push([type, payload]));
  }
  app.conversation.send('  你好  ');
  assert.equal(app.conversation.busy, true);
  const request = app.stream.requests[0];
  assert.equal(request.url, '/api/chat/stream');
  assert.equal(request.options.method, 'POST');
  assert.deepEqual(request.options.headers, { 'Content-Type': 'application/json' });
  assert.deepEqual(JSON.parse(request.options.body), {
    prompt: '你好', session_id: 's', stream: true, voice_profile_id: 3,
    temperature: 0.7, reply_format: 'lines', preset: 'balanced',
  });
  await request.event('text', { delta_chinese: '你好' });
  await request.event('text', { delta_chinese: '！' });
  const chunk = { audio_url: '/audio/one.wav', sentence: 'こんにちは', emotion: 'happy', future_field: [1] };
  await request.event('audio_chunk', chunk);
  await request.onEnd('你好！', { tts_params: { speed: 1.1 } });
  assert.deepEqual(events.map(([type]) => type), ['turnstart', 'text', 'text', 'audio_chunk', 'done']);
  assert.equal(events[0][1].userMessage, app.session.messages[0]);
  assert.equal(events[0][1].assistantMessage.role, 'assistant');
  assert.deepEqual(events[1][1], { delta: '你好', text: '你好' });
  assert.deepEqual(events[2][1], { delta: '！', text: '你好！' });
  assert.deepEqual(events[3][1], chunk, 'audio events keep all server fields');
  const final = events.at(-1)[1].message;
  assert.equal(final, app.session.messages.at(-1));
  assert.equal(final.content, '你好！');
  assert.equal(final.japanese, 'こんにちは');
  assert.deepEqual(final.audioUrls, ['/audio/one.wav']);
  assert.deepEqual(final.audioChunks, [{ url: '/audio/one.wav', sentence: 'こんにちは', emotion: 'happy' }]);
  assert.deepEqual(final.ttsParams, { speed: 1.1 });
  assert.deepEqual(app.cached, ['/audio/one.wav']);
  assert.deepEqual(app.persisted, ['s']);
  assert.equal(app.saves.length, 2);
  assert.equal(app.saves.at(-1).busy, true);
  assert.equal(app.saves.at(-1).messages.length, 2);
  assert.equal(app.conversation.busy, false);
});

test('unknown server event types pass through unchanged and listeners unsubscribe', async () => {
  const app = setup();
  const received = [];
  const off = app.conversation.on('custom_event', payload => received.push(payload));
  app.conversation.send('下一句');
  const request = app.stream.requests[0];
  const custom = { id: 4, speaker: 'alice', text: '下一句', metadata: { pause: 0.5 } };
  await request.event('custom_event', custom);
  off();
  await request.event('custom_event', { id: 5 });
  assert.deepEqual(received, [custom]);
  await request.onEnd('');
});

test('busy ignores a second send without stopping audio or adding messages', async () => {
  const app = setup({ voiceMode: true });
  app.conversation.send('第一条');
  const request = app.stream.requests[0];
  await request.event('audio_chunk', { audio_url: '/audio/one.wav' });
  const previousAudio = [...app.audio];
  app.conversation.send('第二条');
  assert.equal(app.stream.requests.length, 1);
  assert.equal(app.session.messages.length, 1);
  assert.deepEqual(app.audio, previousAudio);
  await request.onEnd('');
  app.conversation.send('第二条');
  assert.equal(app.stream.requests.length, 2);
  app.conversation.stop();
});

test('stop aborts the stream, preserves partial text and emits cancelled once', async () => {
  const app = setup();
  const cancelled = [], done = [];
  app.conversation.on('cancelled', event => cancelled.push(event));
  app.conversation.on('done', event => done.push(event));
  app.conversation.send('等一下');
  const request = app.stream.requests[0];
  await request.onChunk('部分回复');
  app.conversation.stop();
  app.conversation.stop();
  await tick();
  assert.equal(request.options.signal.aborted, true);
  assert.equal(app.conversation.busy, false);
  assert.equal(cancelled.length, 1);
  assert.equal(cancelled[0].message.content, '部分回复');
  assert.equal(app.session.messages.at(-1), cancelled[0].message);
  assert.equal(app.session.messages[0].failed, undefined);
  assert.equal(done.length, 0);
});

test('stop from a listener prevents later events in the same network chunk', async () => {
  const app = setup();
  const received = [];
  app.conversation.on('text', () => app.conversation.stop());
  app.conversation.on('line_audio', event => received.push(event));
  app.conversation.send('停止');
  // A listener aborts synchronously while streamChat is parsing this packet.
  await app.stream.requests[0].packet([
    ['text', { delta_chinese: '收到' }],
    ['line_audio', { audio_url: '/audio/must-not-play.wav' }],
    ['done', { chinese: '收到更多内容' }],
  ]);
  assert.equal(app.conversation.busy, false);
  assert.deepEqual(received, []);
  assert.equal(app.session.messages.at(-1).content, '收到');
});

test('a turnstart listener can stop before fetch begins', () => {
  const app = setup();
  const cancelled = [];
  app.conversation.on('turnstart', () => app.conversation.stop());
  app.conversation.on('cancelled', event => cancelled.push(event));
  app.conversation.send('先别发送');
  assert.equal(app.conversation.busy, false);
  assert.equal(app.stream.requests.length, 0);
  assert.equal(cancelled.length, 1);
  assert.equal(cancelled[0].message, null);
  assert.equal(cancelled[0].failedInline, true);
  assert.deepEqual(app.session.messages[0].failed, { error: '对话已中断，未收到回复', code: 'cancelled' });
  assert.equal(app.conversation.canRetry(app.session.messages[0]), true);
});

test('stopping before first reply cleans serverMessageId, marks failure and allows retry', async () => {
  const app = setup();
  const cancelled = [];
  app.conversation.on('cancelled', event => cancelled.push(event));
  app.conversation.send('等待模型首字');
  const userMsg = app.session.messages[0];
  userMsg.serverMessageId = 101;
  const request = app.stream.requests[0];
  await request.event('turn_started', { session_id: app.session.id, user_message_id: 101 });
  app.conversation.stop();
  assert.equal(app.conversation.busy, false);
  assert.equal(cancelled.length, 1);
  assert.equal(cancelled[0].message, null);
  assert.equal(cancelled[0].failedInline, true);
  assert.equal(userMsg.serverMessageId, undefined, 'serverMessageId pruned by backend must be cleaned on cancel');
  assert.deepEqual(userMsg.failed, { error: '对话已中断，未收到回复', code: 'cancelled' });
  assert.equal(app.conversation.canRetry(userMsg), true);

  // Calling retry (retryFailedMessage) resends the user message
  const retryFailedMessage = msg => app.conversation.retry(msg);
  const retried = retryFailedMessage(userMsg);
  assert.equal(retried, true);
  assert.equal(userMsg.failed, undefined);
  assert.equal(app.stream.requests.length, 2);
  assert.equal(app.stream.requests[1].prompt, '等待模型首字');
  await app.stream.requests[1].onChunk('恢复后的回答');
  await app.stream.requests[1].onEnd('恢复后的回答');
  assert.equal(app.session.messages.length, 2);
  assert.equal(app.session.messages[0], userMsg);
  assert.equal(app.session.messages[1].content, '恢复后的回答');
});

test('a server error emits its kind and persists the inline failure on the user message', async () => {
  const app = setup();
  const errors = [];
  app.conversation.on('error', event => errors.push(event));
  app.conversation.send('提问');
  await app.stream.requests[0].onEnd('', { error: '尚未填写 API Key', errorCode: 'API_KEY_MISSING' });
  assert.equal(errors.length, 1);
  assert.equal(errors[0].error, '尚未填写 API Key');
  assert.equal(errors[0].kind, 'API_KEY_MISSING');
  assert.equal(errors[0].failedInline, true);
  assert.equal(errors[0].message, null);
  assert.deepEqual(app.session.messages[0].failed, { error: '尚未填写 API Key', code: 'API_KEY_MISSING' });
  assert.deepEqual(app.saves.at(-1).messages[0].failed, app.session.messages[0].failed);
  assert.equal(app.conversation.busy, false);
});

test('retry resends only the last failed message, keeping its position and recording', async () => {
  const app = setup();
  const blob = new Blob(['recording']);
  app.conversation.send('保留录音', { url: 'blob:recording', dur: 3, blob });
  await app.stream.requests[0].onEnd('', { error: '请求过于频繁', errorCode: 'RATE_LIMIT' });
  const user = app.session.messages[0];
  const id = user.id;
  app.conversation.retry(user);
  assert.equal(user.failed, undefined);
  assert.equal(app.session.messages.length, 1);
  assert.equal(user.id, id);
  assert.equal(user.dur, 3);
  assert.equal(user.voiceKey, `user_${id}`);
  assert.deepEqual(app.recordings, [[`user_${id}`, blob]]);
  assert.equal(app.stream.requests.length, 2);
  assert.equal(app.stream.requests[1].prompt, '保留录音');
  await app.stream.requests[1].onChunk('恢复了');
  await app.stream.requests[1].onEnd('恢复了');
  assert.equal(app.session.messages[0], user);
  assert.equal(app.session.messages[1].content, '恢复了');
  app.conversation.retry(user);
  assert.equal(app.stream.requests.length, 2);
});

// The phone loses Wi-Fi after the server started the turn but before any line
// arrived. The server never saw the drop and saved its reply.
async function droppedAfterTurnStarted(history) {
  const reads = [];
  const app = setup({ fetchHistory: (sessionId, options) => { reads.push({ sessionId, options }); return history(); } });
  const events = presentationEvents(app);
  app.conversation.send('今天去哪里玩？');
  await app.stream.requests[0].event('turn_started', { session_id: 's', user_message_id: 41 });
  await app.stream.requests[0].drop();
  const user = app.session.messages[0];
  assert.match(user.failed.error, /无法连接本机服务/);
  assert.equal(app.conversation.canRetry(user), true);
  return { app, events, user, reads };
}

test('retry after a dropped stream adopts the reply the server already saved', async () => {
  const savedLine = { index: 0, zh: '去海边吧。', ja: '海に行こう。', emotion: 'happy', act: {},
    audio: { status: 'ready', chunks: [{ index: 0, line: 0, audio_url: '/audio/saved.wav' }] } };
  const { app, events, user, reads } = await droppedAfterTurnStarted(async () => ({ messages: [
    { id: 41, role: 'user', content_chinese: '今天去哪里玩？', content_japanese: '', audio_url: '' },
    { id: 42, role: 'assistant', content_chinese: '去海边吧。', content_japanese: '海に行こう。', audio_url: '',
      lines: [savedLine], reply_to_message_id: 41 },
  ] }));
  assert.equal(app.conversation.retry(user), true);
  await tick(); await tick();
  assert.deepEqual(reads.map(read => read.sessionId), ['s']);
  assert.equal(app.stream.requests.length, 1, 'the saved reply is adopted without sending the question again');
  assert.equal(user.failed, undefined);
  assert.equal(app.conversation.busy, false);
  assert.equal(app.session.messages.length, 2);
  const reply = app.session.messages[1];
  assert.equal(reply.role, 'assistant');
  assert.equal(reply.serverMessageId, 42);
  assert.equal(reply.content, '去海边吧。');
  assert.equal(reply.japanese, '海に行こう。');
  assert.deepEqual(reply.lines, [savedLine]);
  assert.deepEqual(events.filter(event => event.type !== 'error').map(event => event.type), ['line', 'line_audio', 'done']);
  assert.equal(events.at(-1).message, reply);
  assert.deepEqual(events.find(event => event.type === 'line_audio').chunks.map(chunk => chunk.audio_url), ['/audio/saved.wav']);
});

test('retry after a dropped stream resends once when the server has no reply yet', async (t) => {
  const { app, user, reads } = await droppedAfterTurnStarted(async () => ({ messages: [
    { id: 41, role: 'user', content_chinese: '今天去哪里玩？', content_japanese: '', audio_url: '' },
  ] }));
  t.after(() => app.conversation.stop());
  assert.equal(app.conversation.retry(user), true);
  await tick(); await tick();
  assert.equal(reads.length, 1);
  assert.equal(app.stream.requests.length, 2);
  assert.equal(app.stream.requests[1].prompt, '今天去哪里玩？');
  assert.equal(app.stream.requests[1].retry_of_message_id, 41);
  await app.stream.requests[1].onEnd('去海边吧。');
  assert.deepEqual(app.session.messages.map(message => message.content), ['今天去哪里玩？', '去海边吧。']);
  assert.equal(app.stream.requests.length, 2);
});

test('retry adopts a reply saved while the resent stream waited on the server turn lock', async (t) => {
  const savedLine = { index: 0, zh: '去海边吧。', ja: '海に行こう。', emotion: 'happy', act: {},
    audio: { status: 'ready', chunks: [{ index: 0, line: 0, audio_url: '/audio/saved.wav' }] } };
  const { app, events, user } = await droppedAfterTurnStarted(async () => ({ messages: [
    { id: 41, role: 'user', content_chinese: '今天去哪里玩？', content_japanese: '', audio_url: '' },
  ] }));
  t.after(() => app.conversation.stop());
  assert.equal(app.conversation.retry(user), true);
  await tick(); await tick();
  assert.equal(app.stream.requests.length, 2);
  assert.equal(app.stream.requests[1].retry_of_message_id, 41);
  await app.stream.requests[1].onEnd('去海边吧。', {
    japanese: '海に行こう。', lines: [savedLine], message_id: 42,
  });
  const reply = app.session.messages[1];
  assert.equal(reply.serverMessageId, 42);
  assert.deepEqual(reply.lines, [savedLine]);
  assert.deepEqual(events.filter(event => event.type !== 'error').map(event => event.type), ['line', 'line_audio', 'done']);
});

test('retry while still offline keeps the question failed instead of resending blindly', async () => {
  const { app, events, user } = await droppedAfterTurnStarted(async () => {
    throw new Error('无法连接本机服务。请保留启动窗口；若已关闭，请双击「启动.bat」，然后刷新网页再试。');
  });
  assert.equal(app.conversation.retry(user), true);
  await tick(); await tick();
  assert.equal(app.stream.requests.length, 1);
  assert.equal(app.conversation.busy, false);
  assert.match(user.failed.error, /无法连接本机服务/);
  assert.equal(events.filter(event => event.type === 'error').length, 2);
  assert.equal(events.at(-1).failedInline, true);
  assert.equal(app.session.messages.length, 1);
  assert.equal(app.conversation.canRetry(user), true);
});

test('only 重新发送 asks the server to answer the unanswered question again', async () => {
  const app = setup();
  app.conversation.send('继续');
  await app.stream.requests[0].onEnd('', { error: '请求过于频繁', errorCode: 'RATE_LIMIT' });
  app.conversation.retry(app.session.messages[0]);
  await app.stream.requests[1].onEnd('门开了。');
  // A new send with the same short text is a new question, not a resend.
  app.conversation.send('继续');
  await app.stream.requests[2].onEnd('门外有人。');
  assert.deepEqual(app.stream.requests.map(request => request.resend), [undefined, true, undefined]);
});

test('retrying a failed repeated question after an unpersisted reply does not resend the earlier row', async () => {
  const app = setup();
  // Turn 1: server created row 11 and streamed text, then died before saving the reply.
  app.conversation.send('继续');
  await app.stream.requests[0].event('turn_started', { session_id: app.session.id, user_message_id: 11 });
  await app.stream.requests[0].onChunk('她推开了门。');
  await app.stream.requests[0].onEnd('她推开了门。', { error: '回复连接提前结束' });
  // Turn 2: user sends the same short text as a new question, and it fails transiently.
  app.conversation.send('继续');
  await app.stream.requests[1].onEnd('', { error: '请求过于频繁', errorCode: 'RATE_LIMIT' });
  // Retrying Turn 2 must NOT set resend:true, otherwise the server reuses (or prunes) row 11.
  app.conversation.retry(app.session.messages.at(-1));
  await app.stream.requests[2].onEnd('门外有人。', { message_id: 14 });
  // Once a persisted server reply lands, retrying a later question still sends resend:true.
  app.conversation.send('继续');
  await app.stream.requests[3].onEnd('', { error: '请求过于频繁', errorCode: 'RATE_LIMIT' });
  app.conversation.retry(app.session.messages.at(-1));
  await app.stream.requests[4].onEnd('他开口了。', { message_id: 16 });
  assert.deepEqual(app.stream.requests.map(request => request.resend), [undefined, undefined, undefined, undefined, true]);
});

test('audio arrival only caches; ADV owns output, including early chunks', async () => {
  const app = setup({ voiceMode: true });
  app.conversation.send('语音'); const request = app.stream.requests[0];
  await request.event('audio_chunk', { audio_url: '/audio/early.wav' });
  await request.onChunk('回复');
  await request.event('audio_chunk', { audio_url: '/audio/later.wav' });
  await request.onEnd('回复');
  assert.deepEqual(app.audio, []);
  assert.deepEqual(app.cached, ['/audio/early.wav', '/audio/later.wav']);
  assert.equal(app.session.messages.at(-1).content, '回复');
});

test('the final server correction replaces display text and saved history', async () => {
  const app = setup();
  const text = [];
  app.conversation.on('text', event => text.push(event));
  app.conversation.send('修正');
  const request = app.stream.requests[0];
  await request.onChunk('解析中的开场白');
  await request.onEnd('最终回复');
  assert.equal(text.at(-1).text, '最终回复');
  assert.equal(app.session.messages.at(-1).content, '最终回复');
});

test('a partial error stays in history and a switched session receives no autoplay', async () => {
  const app = setup({ voiceMode: true });
  let failure;
  app.conversation.on('error', event => { failure = event; });
  app.conversation.send('断开');
  const request = app.stream.requests[0];
  await request.onChunk('半句');
  app.state.activeId = 'other';
  await request.event('audio_chunk', { audio_url: '/audio/later.wav' });
  await request.onEnd('半句', { error: '回复连接提前结束' });
  assert.equal(failure.failedInline, false);
  assert.equal(failure.message.content, '半句');
  assert.equal(app.session.messages[0].failed, undefined);
  assert.equal(app.session.messages.at(-1).content, '半句');
  assert.deepEqual(app.audio, []);
  assert.deepEqual(app.cached, ['/audio/later.wav']);
});


test('removed turn error code reports the deleted or cleared conversation after partial text', async () => {
  const app = setup(); const events = presentationEvents(app);
  app.conversation.send('提问');
  const request = app.stream.requests[0];
  await request.onChunk('部分回复');
  await request.event('error', { error_code: 'turn_unavailable' });
  const failure = events.find(event => event.type === 'error');
  assert.equal(failure.kind, 'turn_unavailable');
  assert.equal(failure.error, '对话已被删除或清空，本次回复未保存。');
  assert.equal(events.some(event => event.type === 'done'), false);
});

test('send: text exceeding 4000 characters is rejected with onBlocked message and clean state', () => {
  const h = setup();
  const longPrompt = '测'.repeat(4001);
  const result = h.conversation.send(longPrompt);
  assert.equal(result, false);
  assert.equal(h.stream.requests.length, 0);
  assert.equal(h.session.messages.length, 0);
  assert.deepEqual(h.blocked, ['单次发送内容不能超过 4000 字，请删减后再发送。']);
});

test('send: text at exact 4000 characters boundary is accepted and transmitted', () => {
  const h = setup();
  const exactPrompt = '测'.repeat(4000);
  const result = h.conversation.send(exactPrompt);
  assert.equal(result, true);
  assert.equal(h.stream.requests.length, 1);
  assert.equal(h.session.messages.length, 1);
  assert.equal(h.session.messages[0].content, exactPrompt);
  assert.deepEqual(h.blocked, []);
  h.conversation.stop();
});

test('send: whitespace-padded text respects trimmed length against 4000 limit', () => {
  const h1 = setup();
  const acceptedText = `  ${'a'.repeat(4000)}  \n`;
  const result1 = h1.conversation.send(acceptedText);
  assert.equal(result1, true);
  h1.conversation.stop();

  const h2 = setup();
  const rejectedText = `  ${'b'.repeat(4001)}  \n`;
  const result2 = h2.conversation.send(rejectedText);
  assert.equal(result2, false);
  assert.deepEqual(h2.blocked, ['单次发送内容不能超过 4000 字，请删减后再发送。']);
});

test('send: takes pendingVoice only after validation passes and skips it for retry or explicit voiceMeta', async () => {
  const session = { id: 's_pv', title: '新对话', settings: { temperature: 0.7, voiceProfileId: 3 }, messages: [] };
  const stream = fakeChatStream();
  const audioStore = new Map();
  const recordings = [];
  let seq = 0;
  let pending = { url: 'blob:pending-1', dur: 4, blob: new Blob(['mic-1']) };
  let takeCalls = 0;
  const conversation = createConversation({
    state: { activeId: 's_pv', global: { voiceMode: false, ttsPreset: '' } },
    getActive: () => session,
    getSession: (id) => (id === session.id ? session : null),
    uid: (prefix) => `${prefix}_${++seq}`,
    saveState: () => {},
    addMessage(role, content) {
      const msg = { id: `m_${++seq}`, role, content, ts: Date.now() };
      session.messages.push(msg);
      return msg;
    },
    persistSession: async () => {},
    isSessionDeleting: () => false,
    audioStore,
    putCachedAudioBlob: (...args) => recordings.push(args),
    fetchAndCacheAudio: async () => {},
    audioPlayer: { isPlaying: false, interrupt() {} },
    getCurrentVoice: () => null,
    stopCurrentVoice: () => {},
    takePendingVoice: () => {
      takeCalls += 1;
      const out = pending;
      pending = undefined;
      return out;
    },
    fetch: stream.fetch,
  });

  // Rejected sends (empty or >4000 chars) must not consume pendingVoice
  assert.equal(conversation.send('   '), false);
  assert.equal(conversation.send('超'.repeat(4001)), false);
  assert.equal(takeCalls, 0);

  // Accepted manual send consumes pendingVoice and attaches it
  assert.equal(conversation.send('改短后发送'), true);
  assert.equal(takeCalls, 1);
  const firstUser = session.messages[0];
  assert.equal(firstUser.dur, 4);
  assert.equal(firstUser.voiceKey, `user_${firstUser.id}`);
  assert.deepEqual(audioStore.get(firstUser.id), { url: 'blob:pending-1', dur: 4 });
  assert.equal(recordings.length, 1);
  await stream.requests[0].onEnd('', { error: '模拟错误', errorCode: 'NET_ERR' });

  // Retry (retryOf != null) must not call takePendingVoice
  pending = { url: 'blob:pending-2', dur: 6, blob: new Blob(['mic-2']) };
  assert.equal(conversation.retry(firstUser), true);
  assert.equal(takeCalls, 1);
  assert.deepEqual(audioStore.get(firstUser.id), { url: 'blob:pending-1', dur: 4 });
  await stream.requests[1].onEnd('恢复回复');

  // Explicit voiceMeta (object or null) must not call takePendingVoice
  const explicitBlob = new Blob(['explicit']);
  assert.equal(conversation.send('显式带音', { url: 'blob:explicit', dur: 8, blob: explicitBlob }), true);
  assert.equal(takeCalls, 1);
  const explicitUser = session.messages.at(-1);
  assert.deepEqual(audioStore.get(explicitUser.id), { url: 'blob:explicit', dur: 8 });
  await stream.requests[2].onEnd('收到');

  assert.equal(conversation.send('显式无音', null), true);
  assert.equal(takeCalls, 1);
  const nullVoiceUser = session.messages.at(-1);
  assert.equal(audioStore.get(nullVoiceUser.id), undefined);
  conversation.stop();
});



test('a voice progress frame tells the stage that the reply text is final', async () => {
  const app = setup();
  const received = [];
  app.conversation.on('text_complete', event => received.push(event));
  const progress = [];
  app.conversation.on('progress', event => progress.push(event));
  app.conversation.send('说完再配音');
  const request = app.stream.requests[0];
  await request.event('progress', { stage: 'thinking' });
  await request.event('line', { index: 0, zh: '说完了', ja: '終わり', emotion: 'gentle', act: {} });
  await request.event('progress', { stage: 'voice' });
  assert.equal(received.length, 1);
  assert.ok(received[0].messageId, 'the event names the reply it belongs to');
  assert.deepEqual(progress, [{ stage: 'thinking' }]);
  await request.onEnd('说完了');
});

const spokenLine = (index, zh, ja) => ({ index, zh, ja, emotion: 'gentle', act: {} });

async function twoLinesFirstVoiced(app) {
  app.conversation.send('你好');
  const request = app.stream.requests[0];
  await request.event('text', { delta_chinese: '早上好。' });
  await request.event('line', spokenLine(0, '早上好。', 'おはよう。'));
  await request.event('text', { delta_chinese: '今天也要加油哦。' });
  await request.event('line', spokenLine(1, '今天也要加油哦。', '今日も頑張ってね。'));
  await request.event('progress', { stage: 'voice' });
  await request.event('audio_chunk', { index: 0, line: 0, audio_url: '/audio/a.wav', sentence: 'おはよう。', emotion: 'gentle' });
  return request;
}

test('a reply stopped while its voice is made keeps the Japanese of every received line', async () => {
  const app = setup({ voiceMode: true });
  await twoLinesFirstVoiced(app);
  app.conversation.stop();
  await tick();
  const reply = app.session.messages.at(-1);
  assert.equal(reply.japanese, 'おはよう。今日も頑張ってね。');
  // The server saved every completed line's Japanese for this stopped turn.
  const serverExport = { format: 'galgame2voice.chat', version: 1, sessions: [{
    id: 's', title: '你好', createdAt: 1, updatedAt: 2, settings: {}, messages: [
      { id: 'm_101', role: 'user', content: '你好', japanese: '', ts: 1 },
      { id: 'm_102', role: 'assistant', content: '早上好。今天也要加油哦。', japanese: 'おはよう。今日も頑張ってね。', ts: 1,
        lines: [spokenLine(0, '早上好。', 'おはよう。'), spokenLine(1, '今天也要加油哦。', '今日も頑張ってね。')] },
    ] }] };
  const merged = mergeChatBackup(serverExport, { sessions: [app.session], activeId: 's', global: app.state.global });
  assert.equal(merged.browserCopies, 0);
});

test('a reply that errors while its voice is made keeps the Japanese of every received line', async () => {
  const app = setup({ voiceMode: true });
  const request = await twoLinesFirstVoiced(app);
  await request.onEnd('', { error: '回复连接提前结束' });
  assert.equal(app.session.messages.at(-1).japanese, 'おはよう。今日も頑張ってね。');
});

test('a stopped reply without lines keeps the Japanese of its voiced sentences', async () => {
  const app = setup({ voiceMode: true });
  app.conversation.send('旧格式');
  const request = app.stream.requests[0];
  await request.onChunk('早上好。');
  await request.event('audio_chunk', { index: 0, audio_url: '/audio/a.wav', sentence: 'おはよう。' });
  app.conversation.stop();
  await tick();
  assert.equal(app.session.messages.at(-1).japanese, 'おはよう。');
});
