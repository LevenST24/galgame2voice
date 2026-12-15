import assert from 'node:assert/strict';
import fs from 'node:fs';
import { test } from 'node:test';
import { streamChat } from '../frontend/src/ai.js';
import { mountAdv, formatTurnTimelineEntry } from '../frontend/src/adv/adv_app.js';
import { createConversation } from '../frontend/src/conversation.js';
import { createLineAudioRecovery } from '../frontend/src/controllers/line_audio_recovery.js';
import { resolveTurnReplyIdentity } from '../frontend/src/controllers/turn_reply_identity.js';
import { mapBackendMessage } from '../frontend/src/main.js';
import { normalizeLines } from '../frontend/src/session_data.js';
import { DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { fakeDocument, fakeClock, Element, microtasks } from './helpers/adv_dom.mjs';

const contract = JSON.parse(fs.readFileSync(new URL('./contracts/sse_turn_reply_v1.json', import.meta.url), 'utf8'));
const ev = contract.sse_events;
const encoder = new TextEncoder();

const formatSseFrame = sample => `event: ${sample.event}\ndata: ${JSON.stringify(sample.data)}\n\n`;

function createRawByteStreamFetch(byteChunks) {
  return async () => new Response(new ReadableStream({
    start(controller) {
      for (const chunk of byteChunks) controller.enqueue(chunk);
      controller.close();
    },
  }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
}

const createSseFetch = sseSamples => createRawByteStreamFetch(sseSamples.map(sample => encoder.encode(formatSseFrame(sample))));

function resolveContractIdentity(response, onAttempt, overrides = {}) {
  return resolveTurnReplyIdentity({
    sessionId: 'sess_contract_1',
    userMessageId: 101,
    maxAttempts: 3,
    delayMs: 5,
    ...overrides,
    request: async () => {
      onAttempt();
      return structuredClone(response);
    },
  });
}

async function runStreamChat({ prompt, sessionId, fetch, onChunk }) {
  const events = [];
  const audioCalls = [];
  const textDeltas = [];
  const end = await new Promise(resolve => {
    streamChat({
      prompt,
      sessionId,
      fetch,
      onEvent: (type, payload) => events.push({ type, payload }),
      onAudio: (url, idx, sentence) => audioCalls.push({ url, idx, sentence }),
      onChunk: onChunk || ((_acc, delta) => { if (delta) textDeltas.push(delta); }),
      onEnd: (acc, meta) => resolve({ acc, meta }),
    });
  });
  return { events, audioCalls, textDeltas, end };
}

// Sends `prompt` through a conversation fed by `sseSamples`; resolves once the turn settles.
async function runConversation(sseSamples, prompt, { sessionId = 'sess_contract_1', on = {} } = {}) {
  const session = { id: sessionId, title: '契约测试会话', settings: { temperature: 0.7, voiceProfileId: 7 }, messages: [] };
  const state = { activeId: sessionId, global: { voiceMode: false, ttsPreset: 'balanced' } };
  let seq = 0;
  const cachedAudio = [];
  const events = [];
  let settle;
  const settled = new Promise(resolve => { settle = resolve; });
  const conversation = createConversation({
    state,
    getActive: () => session,
    getSession: id => (id === session.id ? session : null),
    uid: prefix => `${prefix}_${++seq}`,
    saveState() {},
    addMessage(role, content) {
      const msg = { id: `u_${++seq}`, role, content, ts: Date.now() };
      session.messages.push(msg);
      return msg;
    },
    persistSession: async () => {},
    isSessionDeleting: () => false,
    audioStore: new Map(),
    putCachedAudioBlob() {},
    fetchAndCacheAudio: async url => { cachedAudio.push(url); },
    audioPlayer: { isPlaying: false, interrupt() {} },
    getCurrentVoice: () => null,
    stopCurrentVoice() {},
    onBlocked() {},
    fetch: createSseFetch(sseSamples),
  });
  for (const type of [
    'turnstart', 'turn_started', 'progress', 'text', 'text_complete', 'line',
    'voice_job', 'line_audio', 'audio_chunk', 'audio_chunk_error', 'done', 'error', 'cancelled',
  ]) {
    conversation.on(type, payload => {
      events.push({ type, payload });
      if (type === 'done' || type === 'error' || type === 'cancelled') settle({ type, payload });
    });
  }
  for (const [type, handler] of Object.entries(on)) conversation.on(type, handler);
  const sent = conversation.send(prompt);
  const terminal = await settled;
  const ofType = type => events.filter(e => e.type === type);
  return { session, conversation, cachedAudio, ofType, sent, terminal, assistant: session.messages.find(m => m.role === 'assistant') };
}

async function withControlledStream(opts, fn) {
  const { headers = contract.stream_headers, idleTimeoutMs = 100 } = opts || {};
  const clock = fakeClock();
  const ends = [];
  const chunks = [];
  const events = [];
  const origSetTimeout = globalThis.setTimeout;
  const origClearTimeout = globalThis.clearTimeout;
  const origPerfNow = globalThis.performance.now;
  globalThis.setTimeout = clock.setTimeout;
  globalThis.clearTimeout = clock.clearTimeout;
  globalThis.performance.now = clock.now;
  let pending = null;
  const reader = {
    read: () => new Promise(resolve => { pending = resolve; }),
    async cancel() { pending?.({ done: true }); pending = null; },
    releaseLock() {},
  };
  let stop = () => {};
  try {
    stop = streamChat({
      prompt: '契约进度测试',
      sessionId: 'sess_contract_1',
      idleTimeoutMs,
      fetch: async () => ({
        ok: true,
        headers: new Headers(headers),
        body: { getReader: () => reader },
      }),
      onChunk: (full, delta) => chunks.push({ full, delta }),
      onEvent: (type, payload) => events.push({ type, payload }),
      onEnd: (acc, meta) => ends.push({ acc, meta }),
    });
    await microtasks();
    const raw = async text => {
      const resolve = pending;
      pending = null;
      assert.ok(resolve, 'stream reader must await next packet');
      resolve({ done: false, value: encoder.encode(text) });
      await microtasks();
    };
    const close = async () => {
      const resolve = pending;
      pending = null;
      assert.ok(resolve, 'stream reader must await EOF');
      resolve({ done: true });
      await microtasks();
    };
    await fn({
      clock,
      ends,
      chunks,
      events,
      raw,
      close,
      sendSample: sample => raw(formatSseFrame(sample)),
      tick: async ms => { clock.tick(ms); await microtasks(); },
    });
  } finally {
    stop();
    await microtasks();
    globalThis.setTimeout = origSetTimeout;
    globalThis.clearTimeout = origClearTimeout;
    globalThis.performance.now = origPerfNow;
  }
}

test('SSE events contract: streamChat and createConversation consume complete 3-line turn', async () => {
  assert.equal(contract.schema_version, 'sse_turn_reply_v1');
  assert.deepEqual(
    [...new Set(Object.values(ev).map(sample => sample.event))].sort(),
    ['audio_chunk', 'audio_chunk_error', 'done', 'error', 'line', 'line_audio', 'progress', 'text', 'turn_started', 'voice_job'],
  );
  const run = await runConversation([
    ev.turn_started, ev.progress_thinking, ev.text_delta_0, ev.line_0,
    ev.voice_job_0_started, ev.voice_job_0_finished, ev.audio_chunk_0, ev.line_audio_ready,
    ev.text_delta_1, ev.line_1, ev.line_audio_skipped, ev.line_2,
    ev.voice_job_2_started, ev.progress_voice, ev.voice_job_2_finished,
    ev.audio_chunk_error_2, ev.line_audio_failed, ev.done_complete,
  ], '早安');
  assert.equal(run.sent, true);
  assert.equal(run.terminal.type, 'done');
  assert.equal(run.conversation.busy, false);
  const turnStartedEvents = run.ofType('turn_started');
  assert.equal(turnStartedEvents.length, 1);
  assert.deepEqual(turnStartedEvents[0].payload, ev.turn_started.data);
  assert.deepEqual(run.ofType('progress').map(e => e.payload), [ev.progress_thinking.data]);
  assert.equal(run.ofType('text_complete').length, 1);
  assert.deepEqual(run.ofType('text').map(e => e.payload), [
    { delta: ev.text_delta_0.data.delta_chinese, text: '早安。' },
    { delta: ev.text_delta_1.data.delta_chinese, text: '早安。（轻轻挥手）听得到吗？' },
  ]);
  assert.deepEqual(run.ofType('line').map(e => e.payload.line.index), [0, 1, 2]);
  assert.deepEqual(run.ofType('voice_job').map(e => e.payload), [
    ev.voice_job_0_started.data,
    ev.voice_job_0_finished.data,
    ev.voice_job_2_started.data,
    ev.voice_job_2_finished.data,
  ]);
  assert.deepEqual(run.ofType('audio_chunk_error').map(e => e.payload), [ev.audio_chunk_error_2.data]);
  assert.deepEqual(run.ofType('line_audio').map(e => ({ line: e.payload.line, status: e.payload.status })), [
    { line: 0, status: 'ready' },
    { line: 1, status: 'skipped' },
    { line: 2, status: 'failed' },
  ]);
  assert.ok(run.terminal.payload.meta.audioError, 'non-fatal audio_chunk_error must populate meta.audioError');
  assert.equal(run.terminal.payload.meta.latencyMs, ev.done_complete.data.latency_ms);
  assert.deepEqual(run.terminal.payload.meta.telemetry, ev.done_complete.data.telemetry);

  const msg = run.assistant;
  assert.ok(msg, 'assistant message must be persisted in session');
  assert.equal(msg.serverUserMessageId, 101);
  assert.equal(msg.serverMessageId, 102);
  assert.equal(msg.turnConflict, undefined);
  assert.equal(msg.content, ev.done_complete.data.chinese);
  assert.equal(msg.japanese, ev.done_complete.data.japanese);
  assert.equal(msg.lines.length, 3);
  assert.deepEqual(msg.lines.map(l => l.audio.status), ['ready', 'skipped', 'failed']);
  assert.deepEqual(msg.lines, normalizeLines(ev.done_complete.data.lines));
  assert.deepEqual(run.cachedAudio, ['/audio/cache/contract_0.wav']);
});

test('SSE progress & voice_job contract: queued/thinking/voice stages and stream_headers budget', async () => {
  // 1. progress_queued and progress_thinking renew idle timeout without marking receivedReply.
  await withControlledStream({ idleTimeoutMs: 100 }, async h => {
    await h.tick(70);
    await h.sendSample(ev.progress_queued);
    await h.tick(70);
    await h.sendSample(ev.progress_thinking);
    await h.tick(70);
    assert.equal(h.ends.length, 0);
    assert.deepEqual(h.events, [
      { type: 'progress', payload: ev.progress_queued.data },
      { type: 'progress', payload: ev.progress_thinking.data },
    ]);
    await h.close();
    assert.equal(h.ends.length, 1);
    assert.match(h.ends[0].meta.error, /没有收到回复/, 'progress frames alone must not mark receivedReply');
  });

  // 1b. text_delta_0 renews idle timeout and marks receivedReply; audio_chunk_error_2 and progress_voice also renew idle timeout.
  await withControlledStream({ idleTimeoutMs: 100 }, async h => {
    await h.tick(70);
    await h.sendSample(ev.text_delta_0);
    await h.tick(70);
    await h.sendSample(ev.progress_voice);
    await h.tick(70);
    await h.sendSample(ev.audio_chunk_error_2);
    await h.tick(70);
    assert.equal(h.ends.length, 0);
    await h.close();
    assert.equal(h.ends.length, 1);
    assert.match(h.ends[0].meta.error, /已收到的台词保留在「对话记录」里/, 'text delta must mark receivedReply');
    assert.match(h.ends[0].meta.audioError, /本轮角色语音暂不可用/);
  });

  // 2. stream_headers enable progressPolicy so voice_job started/finished extend budget across keep-alives.
  await withControlledStream({ headers: contract.stream_headers, idleTimeoutMs: 100 }, async h => {
    await h.sendSample(ev.voice_job_0_started);
    for (let i = 0; i < 3; i++) {
      await h.tick(80);
      await h.raw(': keep-alive\n\n');
      assert.equal(h.ends.length, 0);
    }
    await h.sendSample(ev.voice_job_0_finished);
    await h.tick(80);
    assert.equal(h.ends.length, 0);
    await h.sendSample(ev.done_complete);
    assert.equal(h.ends.length, 1);
    assert.equal(h.ends[0].meta.error, null);
    assert.deepEqual(
      h.events.filter(e => e.type === 'voice_job').map(e => e.payload),
      [ev.voice_job_0_started.data, ev.voice_job_0_finished.data],
    );
  });

  // 3. createConversation enters interruptible voice tail ONLY on progress(stage='voice'), never queued/thinking.
  {
    const session = { id: 'sess_contract_1', title: '尾音契约', settings: { temperature: 0.7 }, messages: [] };
    const state = { activeId: session.id, global: { voiceMode: true, ttsPreset: 'balanced' } };
    let seq = 0;
    let streamController = null;
    const seenProgress = [];
    const seenTextComplete = [];
    let settleDone;
    const donePromise = new Promise(resolve => { settleDone = resolve; });
    const conversation = createConversation({
      state,
      getActive: () => session,
      getSession: id => (id === session.id ? session : null),
      uid: prefix => `${prefix}_${++seq}`,
      saveState() {},
      addMessage(role, content) {
        const msg = { id: `u_${++seq}`, role, content, ts: Date.now() };
        session.messages.push(msg);
        return msg;
      },
      persistSession: async () => {},
      isSessionDeleting: () => false,
      audioStore: new Map(),
      putCachedAudioBlob() {},
      fetchAndCacheAudio: async () => {},
      audioPlayer: { isPlaying: false, interrupt() {} },
      getCurrentVoice: () => null,
      stopCurrentVoice() {},
      onBlocked() {},
      fetch: async () => new Response(new ReadableStream({
        start(ctrl) { streamController = ctrl; },
      }), { status: 200, headers: { 'Content-Type': 'text/event-stream', ...contract.stream_headers } }),
    });
    conversation.on('progress', payload => seenProgress.push(payload));
    conversation.on('text_complete', payload => seenTextComplete.push(payload));
    conversation.on('done', payload => settleDone(payload));

    assert.equal(conversation.send('测试尾音阶段'), true);
    await microtasks();
    const push = async sample => {
      streamController.enqueue(encoder.encode(formatSseFrame(sample)));
      await microtasks();
    };
    await push(ev.turn_started);
    await push(ev.progress_queued);
    await push(ev.progress_thinking);
    await push(ev.text_delta_0);
    await push(ev.line_0);
    assert.equal(conversation.busy, true);
    assert.equal(conversation.inVoiceTail, false);
    assert.equal(conversation.canSend, false);
    assert.deepEqual(seenProgress, [ev.progress_queued.data, ev.progress_thinking.data]);
    assert.equal(seenTextComplete.length, 0);

    await push(ev.progress_voice);
    assert.equal(conversation.busy, true);
    assert.equal(conversation.inVoiceTail, true);
    assert.equal(conversation.canSend, true);
    assert.equal(seenTextComplete.length, 1);
    assert.deepEqual(seenProgress, [ev.progress_queued.data, ev.progress_thinking.data]);

    await push(ev.done_complete);
    await donePromise;
    assert.equal(conversation.busy, false);
    assert.equal(conversation.inVoiceTail, false);
  }
});

test('SSE error & audio_chunk_error contract: structured backend errors and non-fatal chunk failure', async () => {
  // 1. error_empty_reply -> structured summary_zh:action_zh, failedInline=true, no assistant row saved.
  const emptyRun = await runConversation([ev.turn_started, ev.error_empty_reply], '测试空回复错误');
  assert.equal(emptyRun.terminal.type, 'error');
  assert.equal(emptyRun.terminal.payload.kind, ev.error_empty_reply.data.error_code);
  assert.equal(
    emptyRun.terminal.payload.error,
    `${ev.error_empty_reply.data.summary_zh}：${ev.error_empty_reply.data.action_zh}`,
  );
  assert.equal(emptyRun.terminal.payload.failedInline, true);
  assert.equal(emptyRun.assistant, undefined);

  // 2. error_stream_truncated after received line -> kept-lines guidance and assistant lines preserved.
  const truncRun = await runConversation([
    ev.turn_started, ev.line_0, ev.audio_chunk_0, ev.line_audio_ready, ev.error_stream_truncated,
  ], '测试截断错误');
  assert.equal(truncRun.terminal.type, 'error');
  assert.equal(truncRun.terminal.payload.kind, ev.error_stream_truncated.data.error_code);
  assert.equal(
    truncRun.terminal.payload.error,
    `${ev.error_stream_truncated.data.summary_zh}。已收到的台词保留在「对话记录」里。${ev.error_stream_truncated.data.action_zh}`,
  );
  assert.equal(truncRun.terminal.payload.failedInline, false);
  assert.ok(truncRun.assistant, 'received lines before truncation error must be preserved');
  assert.equal(truncRun.assistant.lines.length, 1);

  // 3. error_turn_unavailable -> dedicated turn_unavailable message and error_code.
  const unavailableRun = await runConversation([ev.turn_started, ev.error_turn_unavailable], '测试会话清空');
  assert.equal(unavailableRun.terminal.type, 'error');
  assert.equal(unavailableRun.terminal.payload.kind, ev.error_turn_unavailable.data.error_code);
  assert.equal(unavailableRun.terminal.payload.error, '对话已被删除或清空，本次回复未保存。');

  // 4. audio_chunk_error is non-fatal and preserves text/done completion with audioError.
  const chunkErrRun = await runConversation([
    ev.turn_started, ev.line_0, ev.audio_chunk_error_2, ev.line_audio_failed, ev.done_complete,
  ], '测试单句语音失败');
  assert.equal(chunkErrRun.terminal.type, 'done');
  assert.deepEqual(chunkErrRun.ofType('audio_chunk_error').map(e => e.payload), [ev.audio_chunk_error_2.data]);
  assert.match(chunkErrRun.terminal.payload.meta.audioError, /本轮角色语音暂不可用/);
});

test('SSE done.telemetry contract: voiced miss, voiced cache hit, and no-voice null breakdown through mountAdv', async t => {
  const doc = fakeDocument();
  globalThis.document = doc;
  t.after(() => { delete globalThis.document; });
  let nowMs = 1000;
  const clock = { ...fakeClock(), now: () => nowMs, setNow: ms => { nowMs = ms; } };
  const session = {
    id: 'sess_contract_1',
    title: '遥测契约',
    settings: { ...DEFAULT_SESSION_SETTINGS, advEnabled: true, advTextIntervalMs: 0 },
    messages: [],
  };
  const state = { activeId: session.id, global: { voiceMode: true, ttsPreset: 'balanced' } };
  let seq = 0;
  const queuedTurnSamples = [
    [ev.turn_started, ev.line_0, ev.audio_chunk_0, ev.line_audio_ready, ev.done_complete],
    [ev.turn_started, ev.line_0, ev.audio_chunk_0, ev.line_audio_ready, ev.done_voiced_cached],
    [
      ev.turn_started,
      { event: 'line', data: { index: 0, zh: '（轻轻挥手）', ja: '', emotion: 'gentle', act: ev.done_no_voice.data.lines[0].act } },
      { event: 'line_audio', data: { line: 0, status: 'skipped', chunks: [] } },
      ev.done_no_voice,
    ],
    [ev.turn_started, ev.line_0, { event: 'line_audio', data: { line: 0, status: 'skipped', chunks: [] } }, ev.done_with_story_and_choices],
  ];
  let fetchIndex = 0;
  const controller = createConversation({
    state,
    getActive: () => session,
    getSession: id => (id === session.id ? session : null),
    uid: prefix => `${prefix}_${++seq}`,
    saveState() {},
    addMessage(role, content) {
      const msg = { id: `u_${++seq}`, role, content, ts: Date.now() };
      session.messages.push(msg);
      return msg;
    },
    persistSession: async () => {},
    isSessionDeleting: () => false,
    audioStore: new Map(),
    putCachedAudioBlob() {},
    fetchAndCacheAudio: async () => {},
    audioPlayer: { isPlaying: false, interrupt() {}, stopLine() {} },
    getCurrentVoice: () => null,
    stopCurrentVoice() {},
    onBlocked() {},
    fetch: async () => createSseFetch(queuedTurnSamples[fetchIndex++])(),
  });
  const playStartPlan = [
    { atMs: 1410, fetchDecodeMs: 28.4 },
    { atMs: 3195, fetchDecodeMs: 9.2 },
  ];
  let playIndex = 0;
  const audio = {
    isPlaying: false,
    supportsStartNotification: true,
    playLine(_index, _chunks, opts) {
      const plan = playStartPlan[playIndex++];
      if (plan) {
        clock.setNow(plan.atMs);
        opts?.onStart?.({ fetchDecodeMs: plan.fetchDecodeMs });
      }
      return Promise.resolve('ended');
    },
    stopLine() {},
  };
  class Image extends Element {
    constructor() { super('img', doc); }
    decode() { return Promise.resolve(); }
  }
  const dom = { root: doc.createElement('div'), sidebar: doc.createElement('div'), gDashPerfSummary: doc.createElement('pre') };
  dom.gDashPerfSummary.id = 'g-dash-perf-summary';
  for (const node of Object.values(dom)) doc.body.appendChild(node);
  const app = mountAdv(dom, {
    controller,
    audio,
    clock,
    getSession: () => session,
    voiceEnabled: () => true,
    getCharacter: () => ({ id: 1, name: '契约角色' }),
    ImageClass: Image,
    loadPortrait: async () => null,
    fetchBackgrounds: async () => ({ backgrounds: [], works: [] }),
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
  });
  t.after(() => { controller.stop(); app.unmount(); });

  const runTurn = async (startMs, prompt) => {
    clock.setNow(startMs);
    const settled = new Promise(resolve => {
      const off = controller.on('done', payload => { off(); resolve(payload); });
    });
    assert.equal(controller.send(prompt), true);
    return settled;
  };

  const turn1 = await runTurn(1000, '冷合成');
  const turn2 = await runTurn(3000, '热缓存');
  const turn3 = await runTurn(5000, '无声行');
  assert.deepEqual(turn1.meta.telemetry, ev.done_complete.data.telemetry);
  assert.deepEqual(turn2.meta.telemetry, ev.done_voiced_cached.data.telemetry);
  assert.deepEqual(turn3.meta.telemetry, ev.done_no_voice.data.telemetry);

  const timelines = app.getRecentTurnTimelines();
  assert.equal(timelines.length, 3);
  assert.deepEqual(timelines[0], {
    turn_seq: 1,
    request_start_ms: 0,
    llm_first_token_ms: 145,
    first_sentence_parsed_ms: 211,
    first_tts_ready_ms: 385,
    first_tts_queue_wait_ms: 15,
    first_tts_synth_ms: 160,
    first_tts_cached: false,
    first_audio_fetch_decode_ms: 28,
    first_audio_play_ms: 410,
    total_ms: 420,
  });
  assert.deepEqual(timelines[1], {
    turn_seq: 2,
    request_start_ms: 0,
    llm_first_token_ms: 110,
    first_sentence_parsed_ms: 165,
    first_tts_ready_ms: 179,
    first_tts_queue_wait_ms: 1,
    first_tts_synth_ms: 6,
    first_tts_cached: true,
    first_audio_fetch_decode_ms: 9,
    first_audio_play_ms: 195,
    total_ms: 210,
  });
  assert.deepEqual(timelines[2], {
    turn_seq: 3,
    request_start_ms: 0,
    llm_first_token_ms: 95,
    first_sentence_parsed_ms: 140,
    first_tts_ready_ms: null,
    first_tts_queue_wait_ms: null,
    first_tts_synth_ms: null,
    first_tts_cached: null,
    first_audio_fetch_decode_ms: null,
    first_audio_play_ms: null,
    total_ms: 180,
  });
  assert.deepEqual(dom.gDashPerfSummary.textContent.split('\n'), [
    formatTurnTimelineEntry(timelines[2]),
    formatTurnTimelineEntry(timelines[1]),
    formatTurnTimelineEntry(timelines[0]),
  ]);
  assert.equal(
    formatTurnTimelineEntry(timelines[0]),
    '#1 首字: 145ms | 首句切出: 211ms | 首音就绪: 385ms | 首音播放: 410ms | 语音排队: 15ms | 语音生成: 160ms(合成) | 下载解码: 28ms',
  );
  assert.equal(
    formatTurnTimelineEntry(timelines[1]),
    '#2 首字: 110ms | 首句切出: 165ms | 首音就绪: 179ms | 首音播放: 195ms | 语音排队: 1ms | 语音生成: 6ms(缓存) | 下载解码: 9ms',
  );
  assert.equal(
    formatTurnTimelineEntry(timelines[2]),
    '#3 首字: 95ms | 首句切出: 140ms | 首音就绪: -- | 首音播放: --',
  );

  // Turn 4: done_with_story_and_choices surfaces stageNotice (level_up, milestone, easter_egg, story_event) and choiceOverlay.
  const turn4 = await runTurn(7000, '触发剧情与选项');
  assert.deepEqual(turn4.meta.affection, ev.done_with_story_and_choices.data.affection);
  assert.deepEqual(turn4.meta.storyEvent, ev.done_with_story_and_choices.data.story_event);
  assert.deepEqual(turn4.meta.choices, ev.done_with_story_and_choices.data.choices);
  assert.equal(app.stageNotice.current?.kind, 'level_up');
  app.action('advance');
  assert.equal(app.choiceOverlay.isVisible(), true);
  assert.deepEqual(app.choiceOverlay.choices, ['一起去天台', '先去买饮料']);
});

test('SSE events contract: streamChat and createConversation consume truncated turn', async () => {
  const run = await runConversation([ev.turn_started, ev.line_0, ev.audio_chunk_0, ev.line_audio_ready, ev.line_2, ev.done_truncated], '早安');
  assert.equal(run.sent, true);
  assert.equal(run.terminal.type, 'done');
  assert.equal(run.terminal.payload.meta.truncated, true);
  assert.equal(run.terminal.payload.meta.cancelled, false);
  const msg = run.assistant;
  assert.ok(msg);
  assert.equal(msg.serverUserMessageId, 101);
  assert.equal(msg.serverMessageId, 103);
  assert.equal(msg.lines.length, 2);
  assert.deepEqual(msg.lines.map(l => ({ index: l.index, status: l.audio.status })), [
    { index: 0, status: 'ready' },
    { index: 2, status: 'failed' },
  ]);
});

test('turn-reply contract: resolveTurnReplyIdentity and createLineAudioRecovery handle all statuses', async () => {
  const responses = contract.turn_reply_responses;

  let readyAttempts = 0;
  const readyResult = await resolveContractIdentity(responses.ready, () => readyAttempts++);
  assert.equal(readyAttempts, 1);
  assert.equal(readyResult.status, 'ready');
  assert.equal(readyResult.messageId, 102);

  // A full interrupted-turn recovery consuming responses.ready.
  const session = {
    id: 'sess_contract_1',
    settings: { voiceProfileId: 7 },
    messages: [{
      id: 'm_interrupted_1',
      role: 'assistant',
      content: '早安。（轻轻挥手）听得到吗？',
      japanese: 'おはよう。聞こえる？',
      serverUserMessageId: 101,
      lines: structuredClone(ev.done_complete.data.lines),
    }],
  };
  const calls = [];
  const recover = createLineAudioRecovery({
    getSession: () => session,
    getVoiceProfiles: () => [{ id: 7, name: '测试角色' }],
    saveState: () => true,
    request: async (url, options = {}) => {
      calls.push({ url, method: options.method || 'GET', body: options.body ? JSON.parse(options.body) : null });
      if ((options.method || 'GET') === 'GET') return structuredClone(responses.ready);
      return {
        session_id: 'sess_contract_1',
        message_id: 102,
        line_index: 2,
        voice_profile_id: 7,
        persisted: true,
        audio: {
          status: 'ready',
          generated_at: 1711972800000,
          voice_profile_id: 7,
          voice_name: '测试角色',
          chunks: [{ index: 0, line: 2, sentence: '聞こえる？', audio_url: '/audio/repair_contract_2.wav' }],
        },
      };
    },
  });
  const recovered = await recover({ messageId: 'm_interrupted_1', lineIndex: 2 });
  assert.equal(calls.length, 2);
  assert.equal(calls[0].method, 'GET');
  assert.equal(calls[1].method, 'POST');
  assert.equal(calls[1].body.message_id, 102);
  assert.equal(session.messages[0].serverMessageId, 102);
  assert.equal(recovered.persisted, true);
  assert.equal(session.messages[0].lines[2].audio.status, 'ready');

  // pending/unavailable retry up to maxAttempts; gone/ambiguous give up on the first attempt.
  for (const [status, error, attempts, overrides] of [
    ['pending', /中断回复尚未就绪/, 3],
    ['unavailable', /服务暂不可读/, 3],
    ['gone', /已被删除或清空/, 1, { userMessageId: 999 }],
    ['ambiguous', /多条匹配/, 1],
  ]) {
    let count = 0;
    await assert.rejects(resolveContractIdentity(responses[status], () => count++, overrides), error);
    assert.equal(count, attempts, status);
  }

  // unanswered: the reply will never be saved, so it resolves at once without a reply id
  let unansweredAttempts = 0;
  const unanswered = await resolveContractIdentity(responses.unanswered, () => unansweredAttempts++);
  assert.deepEqual(unanswered, { status: 'unanswered' });
  assert.equal(unansweredAttempts, 1);

  const persisted = contract.persisted_assistant_message;
  const mapped = mapBackendMessage(persisted);
  assert.equal(mapped.serverMessageId, 102);
  assert.equal(mapped.role, 'assistant');
  assert.equal(mapped.content, persisted.content_chinese);
  assert.equal(mapped.japanese, persisted.content_japanese);
  assert.deepEqual(mapped.audioUrls, [persisted.audio_url]);
  assert.deepEqual(mapped.lines, normalizeLines(persisted.lines));
});

test('edge_cases contract: missing_fields, id_conflict, out_of_order, duplicate, unknown_events', async () => {
  const edges = contract.edge_cases;

  // missing_fields: turn_started without user_message_id and a line without index.
  {
    const {
      turn_started_missing_id,
      line_missing_index,
      done_empty,
      text_empty_delta,
      progress_missing_stage,
      voice_job_invalid_index,
      audio_chunk_error_empty_error,
    } = edges.missing_fields;
    const run = await runConversation([
      { event: turn_started_missing_id.event, data: turn_started_missing_id.data },
      { event: line_missing_index.event, data: line_missing_index.data },
      { event: text_empty_delta.event, data: text_empty_delta.data },
      { event: progress_missing_stage.event, data: progress_missing_stage.data },
      { event: voice_job_invalid_index.event, data: voice_job_invalid_index.data },
      { event: audio_chunk_error_empty_error.event, data: audio_chunk_error_empty_error.data },
      ev.line_0,
      ev.line_audio_ready,
      edges.out_of_order.line_audio_before_line.authoritative_done,
    ], '测试缺字段');
    const lineEvents = run.ofType('line');
    assert.equal(lineEvents.length, 1, 'line without integer index must be ignored');
    assert.equal(lineEvents.some(e => e.payload.line.zh === line_missing_index.data.zh), false);
    assert.equal(lineEvents[0].payload.line.index, 0);
    assert.equal(run.ofType('text').filter(e => e.payload.delta).length, 0, 'empty text delta must not emit non-empty text chunks');
    assert.equal(run.ofType('text_complete').length, 0, 'progress missing stage must not enter voice tail');
    assert.equal(Boolean(run.terminal.payload.meta.audioError), audio_chunk_error_empty_error.expected.uses_fallback_audio_error);
    assert.match(run.terminal.payload.meta.audioError, /本轮角色语音暂不可用/);
    assert.equal(run.assistant.serverUserMessageId, undefined);
    assert.equal(run.assistant.turnConflict, undefined);

    // Non-progress malformed frames must not renew idle timeout or extend voice budget.
    for (const nonProgress of [
      text_empty_delta,
      progress_missing_stage,
      voice_job_invalid_index,
      audio_chunk_error_empty_error,
    ]) {
      await withControlledStream({ headers: contract.stream_headers, idleTimeoutMs: 100 }, async h => {
        await h.tick(50);
        await h.sendSample({ event: nonProgress.event, data: nonProgress.data });
        if (nonProgress === text_empty_delta) {
          assert.equal(h.chunks.length, 0, 'empty text delta must not invoke onChunk');
        }
        await h.tick(50);
        assert.equal(h.ends.length, 1, `${nonProgress.event} with missing/empty fields must not extend budget`);
        assert.equal(h.ends[0].meta.errorCode, 'stream_idle_timeout');
      });
    }

    // done_empty produces an empty_reply error and stores no assistant message.
    const empty = await runConversation([{ event: done_empty.event, data: done_empty.data }], '测试空回复');
    assert.equal(empty.terminal.type, done_empty.expected.terminal_event);
    assert.equal(empty.terminal.payload.kind, done_empty.expected.error_code);
    assert.equal(empty.terminal.payload.failedInline, done_empty.expected.failed_inline);
    assert.equal(empty.terminal.payload.message, null);
    assert.equal(empty.session.messages.some(m => m.role === 'assistant'), done_empty.expected.stored_assistant_message);
  }

  // id_conflict
  {
    const { first_turn_started, conflicting_turn_started, expected } = edges.id_conflict;
    const run = await runConversation([first_turn_started, conflicting_turn_started, ev.line_0, ev.done_truncated], '测试ID冲突');
    const msg = run.assistant;
    assert.equal(msg.turnConflict, expected.turn_conflict);
    delete msg.serverMessageId;
    let networkCalls = 0;
    const recover = createLineAudioRecovery({
      getSession: () => run.session,
      getVoiceProfiles: () => [{ id: 7, name: '测试角色' }],
      saveState: () => true,
      request: async () => {
        networkCalls++;
        throw new Error('should not be called');
      },
    });
    await assert.rejects(recover({ messageId: msg.id, lineIndex: 2 }), new RegExp(expected.recovery_error_substring));
    assert.equal(networkCalls, 0);
  }

  // out_of_order
  {
    const { early_audio_chunk, late_line, expected: expChunkFirst } = edges.out_of_order.audio_chunk_before_line;
    const onLine = [];
    await runConversation([early_audio_chunk, late_line, ev.line_audio_ready, ev.done_truncated], '测试乱序chunk', {
      on: { line: e => onLine.push(structuredClone(e.line)) },
    });
    assert.equal(onLine[0].audio.status, expChunkFirst.initial_line_audio_status);
    assert.equal(onLine[0].audio.chunks.length, 1);
    assert.equal(onLine[0].audio.chunks[0].audio_url, expChunkFirst.attached_audio_url);

    // line_audio before line, then reconciled by done.lines
    const { early_line_audio, late_line: lateLine2, authoritative_done, expected: expAudioFirst } = edges.out_of_order.line_audio_before_line;
    const snapshots = [];
    const run = await runConversation([early_line_audio, lateLine2, authoritative_done], '测试乱序line_audio', {
      on: { line: e => snapshots.push(structuredClone(e.line)) },
    });
    assert.equal(snapshots[0].audio.status, expAudioFirst.line_arrival_status);
    assert.equal(run.assistant.lines[0].audio.status, expAudioFirst.final_persisted_status);
    assert.equal(run.ofType('line_audio').length, expAudioFirst.total_line_audio_emissions);
  }

  // duplicate
  {
    const {
      duplicate_turn_started,
      duplicate_line_same_index,
      duplicate_line_audio_in_done,
      duplicate_voice_job_started,
      duplicate_audio_chunk_error,
    } = edges.duplicate;
    const run = await runConversation([
      duplicate_turn_started.first,
      duplicate_turn_started.second,
      duplicate_line_same_index.first_line,
      duplicate_line_same_index.updated_line,
      duplicate_audio_chunk_error.first,
      duplicate_audio_chunk_error.second,
      duplicate_line_audio_in_done.line_audio_event,
      duplicate_line_audio_in_done.done_event,
    ], '测试重复事件');
    const msg = run.assistant;
    assert.equal(msg.serverUserMessageId, duplicate_turn_started.expected.server_user_message_id);
    assert.equal(Boolean(msg.turnConflict), duplicate_turn_started.expected.turn_conflict);
    assert.equal(msg.lines.length, duplicate_line_same_index.expected.persisted_line_count);
    assert.equal(msg.lines[0].zh, duplicate_line_same_index.expected.persisted_zh);
    assert.equal(msg.lines[0].emotion, duplicate_line_same_index.expected.persisted_emotion);
    assert.equal(run.ofType('line_audio').length, duplicate_line_audio_in_done.expected.emitted_line_audio_count);
    assert.equal(run.terminal.payload.meta.audioError, duplicate_audio_chunk_error.expected.preserved_audio_error);

    // Duplicate voice_job started with same index must not re-extend its budget.
    await withControlledStream({
      headers: { ...contract.stream_headers, 'X-G2V-Voice-Job-Timeout-Ms': '250' },
      idleTimeoutMs: 100,
    }, async h => {
      await h.sendSample(duplicate_voice_job_started.first);
      await h.tick(80);
      await h.raw(': keep-alive\n\n');
      await h.tick(80);
      await h.sendSample(duplicate_voice_job_started.second);
      await h.raw(': keep-alive\n\n');
      await h.tick(80);
      await h.raw(': keep-alive\n\n');
      await h.tick(10);
      assert.equal(h.ends.length, 1);
      assert.equal(h.ends[0].meta.errorCode, 'stream_idle_timeout');
    });
  }

  // unknown_events
  {
    const { unknown_sse_event, unknown_progress_stage, unknown_turn_reply_status } = edges.unknown_events;
    const unknown = { event: unknown_sse_event.event, data: unknown_sse_event.data };
    const unknownStage = { event: unknown_progress_stage.event, data: unknown_progress_stage.data };
    const customEvents = [];
    const run = await runConversation([unknown, unknownStage, ev.line_0, ev.line_audio_ready, ev.done_complete], '测试未知SSE事件', {
      on: { [unknown_sse_event.event]: payload => customEvents.push(payload) },
    });
    assert.equal(customEvents.length, 1);
    assert.deepEqual(customEvents[0], unknown_sse_event.data);
    assert.deepEqual(run.ofType('progress').map(e => e.payload), [unknown_progress_stage.data]);
    assert.equal(run.ofType('text_complete').length, 0);
    assert.equal(run.assistant.content, ev.done_complete.data.chinese);

    await withControlledStream({ idleTimeoutMs: 100 }, async stageStream => {
      await stageStream.tick(60);
      await stageStream.sendSample(unknownStage);
      await stageStream.tick(60);
      assert.equal(stageStream.ends.length, 0, 'non-empty unknown progress stage still renews idle budget');
      await stageStream.sendSample(ev.done_complete);
      assert.equal(stageStream.ends.length, 1);
      assert.equal(stageStream.ends[0].meta.error, null);
    });

    const { events: directEvents } = await runStreamChat({
      prompt: '直接流测试',
      sessionId: 'sess_contract_1',
      fetch: createSseFetch([unknown, unknownStage, ev.done_complete]),
    });
    assert.equal(directEvents.some(e => e.type === unknown_sse_event.event), true);
    assert.equal(directEvents.some(e => e.type === 'progress' && e.payload.stage === unknown_progress_stage.data.stage), true);

    let mysteryAttempts = 0;
    await assert.rejects(
      resolveContractIdentity(unknown_turn_reply_status.response, () => mysteryAttempts++),
      new RegExp(unknown_turn_reply_status.expected.error_substring),
    );
    assert.equal(mysteryAttempts, unknown_turn_reply_status.expected.attempts);
  }
});

test('SSE parser: omits event header after named event resets to default text frame', async () => {
  const rawStandardFrames = [
    'event: audio_chunk\ndata: {"index":0,"sentence":"おはよう。","audio_url":"/audio/0.wav"}\n\n',
    'data: {"delta_chinese":"早安。"}\n\n',
    'event: done\ndata: {"chinese":"早安。","japanese":"おはよう。","session_id":"sess_m1"}\n\n',
  ].join('');
  const textChunksA = [];
  const { events: eventsA, audioCalls: audioCallsA, end: endA } = await runStreamChat({
    prompt: '早安',
    sessionId: 'sess_m1',
    fetch: createRawByteStreamFetch([encoder.encode(rawStandardFrames)]),
    onChunk: (acc, delta) => { if (delta) textChunksA.push({ acc, delta }); },
  });
  assert.equal(eventsA.filter(e => e.type === 'audio_chunk').length, 1);
  assert.equal(audioCallsA.length, 1);
  assert.equal(audioCallsA[0].sentence, 'おはよう。');
  assert.deepEqual(textChunksA, [{ acc: '早安。', delta: '早安。' }]);
  assert.equal(endA.acc, '早安。');
  assert.equal(endA.meta.error, null);

  // The event name also resets right after dispatch (no blank line) and at an empty frame boundary.
  const rawImmediateAndEmptyReset = [
    'event: audio_chunk\ndata: {"index":0,"sentence":"おはよう。","audio_url":"/audio/0.wav"}\n',
    'data: {"delta_chinese":"早安。"}\n\n',
    'event: unhandled_ping\n\n',
    'data: {"delta_chinese":"再会。"}\n\n',
    'event: done\ndata: {"chinese":"早安。再会。","japanese":"おはよう。","session_id":"sess_m1_b"}\n\n',
  ].join('');
  const { events: eventsB, textDeltas: textDeltasB, end: endB } = await runStreamChat({
    prompt: '早安',
    sessionId: 'sess_m1_b',
    fetch: createRawByteStreamFetch([encoder.encode(rawImmediateAndEmptyReset)]),
  });
  assert.equal(eventsB.filter(e => e.type === 'audio_chunk').length, 1, 'audio_chunk must fire only once');
  assert.deepEqual(textDeltasB, ['早安。', '再会。']);
  assert.equal(endB.acc, '早安。再会。');
  assert.equal(endB.meta.error, null);
});

test('SSE parser: tolerates variable colon whitespace, CRLF line endings, and split byte chunks', async () => {
  const fullBytes = encoder.encode([
    'event:audio_chunk\r\n',
    'data:{"index":0,"line":0,"sentence":"甲。","audio_url":"/audio/0.wav"}\r\n\r\n',
    'event:   line\r\n',
    'data:   {"index":0,"zh":"甲乙","ja":"甲。乙。","emotion":"happy"}\r\n\r\n',
    'data:{"delta_chinese":"甲"}\r\n\r\n',
    'data:   {"delta_chinese":"乙"}\r\n\r\n',
    'event: done\r\n',
    'data: {"chinese":"甲乙","japanese":"甲。乙。","session_id":"sess_m1_crlf"}\r\n\r\n',
  ].join(''));
  const splitChunks = [];
  for (let offset = 0; offset < fullBytes.length; offset += 7) splitChunks.push(fullBytes.subarray(offset, offset + 7));

  const { events, audioCalls, textDeltas, end } = await runStreamChat({
    prompt: '测试CRLF与分片',
    sessionId: 'sess_m1_crlf',
    fetch: createRawByteStreamFetch(splitChunks),
  });
  assert.equal(events.length, 2);
  assert.equal(events[0].type, 'audio_chunk');
  assert.equal(events[0].payload.sentence, '甲。');
  assert.equal(events[1].type, 'line');
  assert.equal(events[1].payload.zh, '甲乙');
  assert.equal(events[1].payload.emotion, 'happy');
  assert.deepEqual(audioCalls, [{ url: '/audio/0.wav', idx: 0, sentence: '甲。' }]);
  assert.deepEqual(textDeltas, ['甲', '乙']);
  assert.equal(end.acc, '甲乙');
  assert.equal(end.meta.japanese, '甲。乙。');
  assert.equal(end.meta.error, null);
  assert.equal(end.meta.cancelled, false);
});

test('error diagnostics: formats summary_zh/action_zh, kept-lines notice, HTTP diagnostics, and fallbacks', async () => {
  const cases = [
    {
      events: [{ event: 'error', data: { error: 'Empty reply from model', error_code: 'empty_reply', diagnostic_code: 'EMPTY_REPLY', summary_zh: '模型返回了空回复', action_zh: '可直接重新发送；若反复出现，请在「设置中心」更换模型或调低思考强度。' } }],
      expectedError: '模型返回了空回复：可直接重新发送；若反复出现，请在「设置中心」更换模型或调低思考强度。',
      expectedCode: 'empty_reply',
    },
    {
      events: [
        { event: 'line', data: { index: 0, zh: '先说第一句。', ja: 'まず一言目。' } },
        { event: 'error', data: { error: 'Stream truncated at max_tokens', error_code: 'stream_truncated', diagnostic_code: 'STREAM_TRUNCATED', summary_zh: '模型输出达到最大长度限制，回复未完整生成', action_zh: '建议在会话设置中调大「最大生成长度」，或在模型设置中调低「思考强度」。' } },
      ],
      expectedError: '模型输出达到最大长度限制，回复未完整生成。已收到的台词保留在「对话记录」里。建议在会话设置中调大「最大生成长度」，或在模型设置中调低「思考强度」。',
      expectedCode: 'stream_truncated',
    },
    {
      events: [{ event: 'error', data: { error: 'Server busy', error_code: 'turn_unavailable' } }],
      expectedError: '对话已被删除或清空，本次回复未保存。',
      expectedCode: 'turn_unavailable',
    },
    {
      events: [{ event: 'error', data: { error: 'Raw upstream failure' } }],
      expectedError: '对话暂时未完成，请检查「设置中心」中的模型地址、密钥与模型名称，再重新发送消息。',
      expectedCode: null,
    },
    {
      events: [{ event: 'error', data: { error: '本机磁盘空间不足，数据没能保存。请清理磁盘空间后重试。（database or disk is full）' } }],
      expectedError: '本机磁盘空间不足，数据没能保存。请清理磁盘空间后重试。',
      expectedCode: null,
    },
    {
      status: 502,
      payload: { error: 'Upstream gateway error', diagnostic_code: 'BAD_GATEWAY', summary_zh: '模型服务网关返回错误（502）', action_zh: '请稍后重试，或检查模型代理地址是否稳定。' },
      expectedError: '模型服务网关返回错误（502）：请稍后重试，或检查模型代理地址是否稳定。',
      expectedCode: 'bad_gateway',
    },
  ];
  for (const row of cases) {
    const fetch = row.status
      ? async () => new Response(JSON.stringify(row.payload), { status: row.status, headers: { 'Content-Type': 'application/json' } })
      : createSseFetch(row.events);
    const { end: { meta } } = await runStreamChat({ prompt: '诊断测试', sessionId: 'sess_diag', fetch });
    assert.equal(meta.error, row.expectedError);
    assert.equal(meta.errorCode, row.expectedCode);
  }
  const run = await runConversation(cases[0].events, '你好', { sessionId: 'sess_diag_conv' });
  assert.equal(run.terminal.type, 'error');
  assert.equal(run.terminal.payload.error, cases[0].expectedError);
  assert.equal(run.terminal.payload.kind, 'empty_reply');
});
