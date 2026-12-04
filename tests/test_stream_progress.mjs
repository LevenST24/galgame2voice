import assert from 'node:assert/strict';
import test from 'node:test';
import { streamChat } from '../frontend/src/ai.js';
import { fakeClock, microtasks } from './helpers/adv_dom.mjs';

async function setup(t, { policy = true, voiceBudget = 1000, idleTimeoutMs = 100 } = {}) {
  const clock = fakeClock(), ends = [], chunks = [], cleared = new Set();
  t.mock.method(globalThis, 'setTimeout', clock.setTimeout);
  t.mock.method(globalThis, 'clearTimeout', id => { cleared.add(id); clock.clearTimeout(id); });
  t.mock.method(globalThis.performance, 'now', clock.now);
  let pending, fail, signal, cancelled = 0, released = 0;
  const reader = {
    read: () => new Promise((resolve, reject) => { pending = resolve; fail = reject; }),
    async cancel() { cancelled++; pending?.({ done: true }); pending = null; },
    releaseLock() { released++; },
  };
  const stop = streamChat({ prompt: 'synthetic', idleTimeoutMs,
    fetch: async (_url, options) => { signal = options.signal; return { ok: true,
      headers: new Headers(policy ? { 'X-G2V-Progress-Policy': '1', 'X-G2V-Voice-Job-Timeout-Ms': String(voiceBudget) } : {}),
      body: { getReader: () => reader } }; },
    onChunk: full => chunks.push(full), onEnd: (text, meta) => ends.push({ text, ...meta }),
  });
  t.after(async () => { stop(); await microtasks(); });
  await microtasks();
  const raw = async text => {
    const complete = pending; pending = null;
    assert.ok(complete, 'a reader owns the next packet');
    complete({ done: false, value: new TextEncoder().encode(text) });
    await microtasks();
  };
  const drop = async error => {
    const reject = fail; pending = null; fail = null;
    assert.ok(reject, 'a reader owns the next packet');
    reject(error);
    await microtasks();
  };
  return { clock, ends, chunks, stop, raw, drop,
    event: (name, value) => raw(`event: ${name}\ndata: ${JSON.stringify(value)}\n\n`),
    tick: async ms => { clock.tick(ms); await microtasks(); },
    // The PC sleeps: no timer runs, then on wake the clock has jumped and every
    // overdue timer fires at once (Chrome/Edge on Windows keep counting in sleep).
    sleep: async (ms, { beforeTimers } = {}) => {
      const overdue = [...clock.timers].filter(([, timer]) => timer.due <= clock.now() + ms)
        .sort((a, b) => a[1].due - b[1].due);
      for (const [id] of overdue) clock.timers.delete(id);
      clock.tick(ms);
      if (beforeTimers) await beforeTimers();
      for (const [id, timer] of overdue) {
        if (!cleared.has(id)) timer.fn();
      }
      await microtasks();
    },
    get signal() { return signal; }, get cancelled() { return cancelled; }, get released() { return released; },
  };
}

test('heartbeats keep the transport alive but cannot keep an idle reply pending forever', async t => {
  const h = await setup(t);
  for (let i = 0; i < 3; i++) { await h.tick(25); await h.raw(': keep-alive\n\n'); }
  await h.tick(25);
  assert.equal(h.ends.length, 1);
  assert.match(h.ends[0].error, /超时/);
  assert.equal(h.ends[0].cancelled, false);
  assert.equal(h.ends[0].errorCode, 'stream_idle_timeout');
  assert.equal(h.signal.aborted, true);
  assert.equal(h.cancelled, 1); assert.equal(h.released, 1);
  assert.equal(h.clock.timers.size, 0);
});

test('empty deltas, unknown events and malformed frames cannot renew the reply budget', async t => {
  const h = await setup(t);
  await h.tick(25); await h.event('text', { delta_chinese: '' });
  await h.tick(25); await h.event('ping', { alive: true });
  await h.tick(25); await h.raw('event: text\ndata: {malformed}\n\n');
  await h.tick(25);
  assert.equal(h.ends.length, 1);
  assert.match(h.ends[0].error, /超时/);
});

test('a packet dribbling an unfinished JSON frame does not renew the reply budget', async t => {
  const h = await setup(t);
  for (const fragment of ['event: text\n', 'data: {"delta_', 'chinese":"']) {
    await h.tick(25); await h.raw(fragment);
  }
  await h.tick(25);
  assert.equal(h.ends.length, 1);
  assert.match(h.ends[0].error, /超时/);
});

test('real text progress renews the idle budget rather than imposing a total turn limit', async t => {
  const h = await setup(t);
  for (const text of ['一', '二', '三']) {
    await h.tick(80); await h.event('text', { delta_chinese: text });
    assert.equal(h.ends.length, 0);
  }
  await h.tick(80); await h.event('done', { chinese: '一二三' });
  assert.equal(h.ends.length, 1);
  assert.equal(h.ends[0].text, '一二三');
  assert.equal(h.ends[0].error, null);
  assert.equal(h.clock.timers.size, 0);
});

test('structured lines and completed audio jobs are progress during long turns', async t => {
  const h = await setup(t);
  for (const [name, payload] of [
    ['line', { index: 0, zh: '中文', ja: '日本語', emotion: 'neutral' }],
    ['audio_chunk', { line: 0, index: 0, audio_url: '/audio/synthetic.wav' }],
    ['line_audio', { line: 0, status: 'failed', chunks: [] }],
    ['audio_chunk_error', { line: 1, index: 0, error: 'Synthetic synthesis failure' }],
  ]) {
    await h.tick(80); await h.event(name, payload);
    assert.equal(h.ends.length, 0, name);
  }
  await h.tick(80); await h.event('done', { chinese: '中文' });
  assert.equal(h.ends[0].error, null);
});

test('timeout after partial text preserves the received reply despite continuing heartbeats', async t => {
  const h = await setup(t);
  await h.tick(80); await h.event('text', { delta_chinese: '已收到的文字' });
  for (let i = 0; i < 3; i++) { await h.tick(25); await h.raw(': keep-alive\n\n'); }
  await h.tick(25);
  assert.equal(h.ends.length, 1);
  assert.equal(h.ends[0].text, '已收到的文字');
  assert.match(h.ends[0].error, /超时/);
  // The partial text is saved with the turn, so the copy must not ask for a resend.
  assert.match(h.ends[0].error, /已收到的台词保留在「对话记录」/);
  assert.doesNotMatch(h.ends[0].error, /重新发送/);
  assert.equal(h.ends[0].errorCode, 'stream_idle_timeout');
});

test('a dropped connection after lines arrived says the lines are kept, without asking to retry', async t => {
  const h = await setup(t);
  await h.event('line', { index: 0, zh: '早上好呀。', ja: 'おはよう。', emotion: 'happy' });
  await h.drop(new TypeError('network error'));
  assert.equal(h.ends.length, 1);
  assert.match(h.ends[0].error, /已收到的台词保留在「对话记录」/);
  assert.match(h.ends[0].error, /启动\.bat/);
  assert.doesNotMatch(h.ends[0].error, /再试|重新发送/);
  assert.equal(h.ends[0].cancelled, false);
});

test('a dropped connection before any line keeps the reconnect-and-retry guidance', async t => {
  const h = await setup(t);
  await h.drop(new TypeError('network error'));
  assert.equal(h.ends.length, 1);
  assert.equal(h.ends[0].error, '无法连接本机服务。请保留启动窗口；若已关闭，请双击「启动.bat」，然后刷新网页再试。');
});

test('manual stop during heartbeat-only waiting stays cancellation, with no timeout or retry', async t => {
  const h = await setup(t);
  await h.tick(50); await h.raw(': keep-alive\n\n');
  h.stop(); await microtasks(); await h.tick(500);
  assert.equal(h.ends.length, 1);
  assert.equal(h.ends[0].cancelled, true);
  assert.equal(h.ends[0].error, null);
  assert.equal(h.signal.aborted, true);
  assert.equal(h.cancelled, 1); assert.equal(h.released, 1);
  assert.equal(h.clock.timers.size, 0);
});

test('an announced slow voice job keeps its own bounded budget across ordinary model progress', async t => {
  const h = await setup(t);
  await h.event('voice_job', { index: 0, status: 'started' });
  await h.tick(80); await h.event('text', { delta_chinese: '模型仍在生成' });
  for (let i = 0; i < 8; i++) { await h.tick(50); await h.raw(': keep-alive\n\n'); }
  assert.equal(h.ends.length, 0, 'the model budget cannot shorten the active voice budget');
  await h.event('voice_job', { index: 0, status: 'finished' });
  await h.event('audio_chunk', { index: 0, audio_url: '/audio/slow.wav' });
  await h.event('done', { chinese: '模型仍在生成' });
  assert.equal(h.ends[0].error, null);
});

test('duplicate starts cannot extend the fixed voice lease', async t => {
  const h = await setup(t);
  await h.event('voice_job', { index: 0, status: 'started' });
  // Advance a slow job using heartbeats. There is still a network budget per read.
  for (let i = 0; i < 9; i++) { await h.tick(99); await h.raw(': keep-alive\n\n'); }
  await h.event('voice_job', { index: 0, status: 'started' });
  for (let i = 0; i < 2 && h.ends.length === 0; i++) {
    await h.tick(99);
    if (!h.ends.length) await h.raw(': keep-alive\n\n');
  }
  assert.equal(h.ends.length, 1);
  assert.match(h.ends[0].error, /超时/);
});

test('a network stall still ends a voice wait even when its job lease has time left', async t => {
  const h = await setup(t);
  await h.event('voice_job', { index: 0, status: 'started' });
  await h.tick(100);
  assert.equal(h.ends.length, 1);
  assert.equal(h.signal.aborted, true);
});

test('a 4-minute sleep while the last line is being voiced does not end the reply', async t => {
  const h = await setup(t, { idleTimeoutMs: 120000, voiceBudget: 600000 });
  await h.event('line', { index: 0, zh: '你好', ja: 'こんにちは', emotion: 'gentle' });
  await h.event('voice_job', { index: 0, status: 'started' });
  for (let i = 0; i < 6; i++) { await h.tick(5000); await h.raw(': keep-alive\n\n'); }
  // Lid closed for 4 minutes; the backend and GPT-SoVITS slept too.
  await h.sleep(240000);
  assert.equal(h.ends.length, 0, h.ends[0]?.error);
  await h.tick(1000); await h.raw(': keep-alive\n\n');
  await h.event('voice_job', { index: 0, status: 'finished' });
  await h.event('audio_chunk', { line: 0, index: 0, audio_url: '/audio/cache/a.wav' });
  await h.event('done', { chinese: '你好' });
  assert.equal(h.ends.length, 1);
  assert.equal(h.ends[0].error, null);
  assert.equal(h.ends[0].audioUrls.length, 1);
});

test('a sleep while the model is still thinking gives the reply a fresh window after wake', async t => {
  const h = await setup(t, { idleTimeoutMs: 120000, voiceBudget: 600000 });
  for (let i = 0; i < 6; i++) { await h.tick(5000); await h.raw(': keep-alive\n\n'); }
  await h.sleep(240000);
  await h.tick(1000); await h.raw(': keep-alive\n\n');
  await h.tick(1000); await h.event('text', { delta_chinese: '醒了' });
  await h.event('done', { chinese: '醒了' });
  assert.equal(h.ends.length, 1);
  assert.equal(h.ends[0].error, null);
});

test('a connection that died during the sleep still ends one idle window after wake', async t => {
  const h = await setup(t, { idleTimeoutMs: 120000, voiceBudget: 600000 });
  await h.event('voice_job', { index: 0, status: 'started' });
  await h.sleep(240000);
  assert.equal(h.ends.length, 0);
  await h.tick(119999);
  assert.equal(h.ends.length, 0);
  await h.tick(1);
  assert.equal(h.ends.length, 1);
  assert.equal(h.ends[0].errorCode, 'stream_idle_timeout');
  assert.equal(h.signal.aborted, true);
});

test('a wake-up keep-alive arriving before the overdue timer still shifts the reply deadline', async t => {
  const h = await setup(t, { idleTimeoutMs: 120000, voiceBudget: 600000 });
  for (let i = 0; i < 6; i++) { await h.tick(5000); await h.raw(': keep-alive\n\n'); }
  await h.sleep(240000, { beforeTimers: () => h.raw(': keep-alive\n\n') });
  assert.equal(h.ends.length, 0, h.ends[0]?.error);
  await h.tick(1000); await h.event('text', { delta_chinese: '醒了' });
  await h.event('done', { chinese: '醒了' });
  assert.equal(h.ends.length, 1);
  assert.equal(h.ends[0].error, null);
});

test('a wake-up keep-alive arriving before the overdue timer preserves the active voice job lease', async t => {
  const h = await setup(t, { idleTimeoutMs: 120000, voiceBudget: 600000 });
  await h.event('voice_job', { index: 0, status: 'started' });
  for (let i = 0; i < 6; i++) { await h.tick(5000); await h.raw(': keep-alive\n\n'); }
  await h.sleep(240000, { beforeTimers: () => h.raw(': keep-alive\n\n') });
  assert.equal(h.ends.length, 0, h.ends[0]?.error);
  // 420s more awake work (450s total awake < 600s lease, but 690s wall clock > 600s).
  for (let i = 0; i < 14; i++) {
    await h.tick(30000);
    assert.equal(h.ends.length, 0, h.ends[0]?.error);
    await h.raw(': keep-alive\n\n');
  }
  await h.event('voice_job', { index: 0, status: 'finished' });
  await h.event('audio_chunk', { line: 0, index: 0, audio_url: '/audio/cache/a.wav' });
  await h.event('done', { chinese: '你好' });
  assert.equal(h.ends.length, 1);
  assert.equal(h.ends[0].error, null);
  assert.equal(h.ends[0].audioUrls.length, 1);
});

test('a completed voice job releases the model budget and cannot be finished again to renew it', async t => {
  const h = await setup(t);
  await h.event('voice_job', { index: 0, status: 'started' });
  await h.tick(80); await h.event('voice_job', { index: 0, status: 'finished' });
  await h.tick(80); await h.event('voice_job', { index: 0, status: 'finished' });
  await h.tick(20);
  assert.equal(h.ends.length, 1);
  assert.match(h.ends[0].error, /超时/);
});

test('the old-server compatibility window also expires despite a continuous heartbeat', async t => {
  const h = await setup(t, { policy: false });
  for (let elapsed = 99; elapsed < 600000; elapsed += 99) {
    await h.tick(99); await h.raw(': keep-alive\n\n');
  }
  await h.tick(99);
  assert.equal(h.ends.length, 1);
  assert.equal(h.ends[0].errorCode, 'stream_idle_timeout');
});

test('reasoning progress renews the idle budget and the reply text still arrives', async t => {
  const h = await setup(t);
  for (let i = 0; i < 4; i++) {
    await h.tick(80);
    if (h.ends.length) break;
    await h.event('progress', { stage: 'thinking' });
    assert.equal(h.chunks.length, 0);
  }
  if (!h.ends.length) {
    await h.tick(80);
    await h.event('text', { delta_chinese: '想完了' });
    await h.event('done', { chinese: '想完了', japanese: 'はい' });
  }
  const end = h.ends.at(-1) || {};
  assert.equal(end.error ?? null, null,
    `思考进度没有续上等待时间，用户看到 ${end.error}（${end.errorCode}）`);
  assert.equal(end.text, '想完了');
  assert.equal(end.japanese, 'はい');
  assert.deepEqual(h.chunks, ['想完了']);
});

test('a later progress stage uses the same idle renewal as thinking', async t => {
  const h = await setup(t);
  await h.tick(80);
  await h.event('progress', { stage: 'queued' });
  await h.tick(80);
  if (!h.ends.length) {
    await h.event('text', { delta_chinese: '排到了' });
    await h.event('done', { chinese: '排到了' });
  }
  const end = h.ends.at(-1) || {};
  assert.equal(end.error ?? null, null, `${end.errorCode || ''} ${end.error || ''}`);
  assert.equal(end.text, '排到了');
});

test('a progress event without a stage cannot renew the reply budget', async t => {
  const h = await setup(t);
  await h.tick(25); await h.event('progress', {});
  await h.tick(25); await h.event('progress', { stage: '' });
  await h.tick(25); await h.event('progress', { stage: '   ' });
  await h.tick(25);
  assert.equal(h.ends.length, 1);
  assert.equal(h.ends[0].errorCode, 'stream_idle_timeout');
});

test('non-JSON HTTP errors from /api/chat/stream show actionable Chinese guidance', async () => {
  const cases = [
    [502, '<html>502 Bad Gateway</html>', /运行状态/],
    [401, 'Unauthorized', /访问令牌/],
    [429, 'Too Many Requests', /稍候再试/],
  ];
  for (const [status, body, expected] of cases) {
    const meta = await new Promise(resolve => streamChat({
      prompt: '你好',
      sessionId: 's1',
      fetch: async () => new Response(body, { status, headers: { 'Content-Type': 'text/plain' } }),
      onChunk() {},
      onEnd: (_text, info) => resolve(info),
    }));
    assert.match(meta.error, expected);
    assert.doesNotMatch(meta.error, /请求失败 \(\d+\)/);
  }
});
