import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import { mountAdv, formatTurnTimelineEntry } from '../frontend/src/adv/adv_app.js';
import { initApp } from '../frontend/src/main.js';
import { DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { fakeDocument, fakeClock, Element } from './helpers/adv_dom.mjs';
import { fakeChatStream, tick } from './helpers/chat_stream.mjs';

const advSettings = () => ({ ...DEFAULT_SESSION_SETTINGS, advEnabled: true, advTextIntervalMs: 0 });
const marks = (llm_first_token, first_sentence_parsed, first_tts_ready) =>
  ({ llm_first_token, first_sentence_parsed, first_tts_ready });

function setupStage(t, { clockMs = 1000 } = {}) {
  const doc = fakeDocument();
  globalThis.document = doc;
  let nowMs = clockMs;
  const clock = { ...fakeClock(), now: () => nowMs, setNow: ms => { nowMs = ms; } };
  const listeners = new Map();
  const session = { id: 's_0', settings: advSettings(), messages: [] };
  class Image extends Element {
    constructor() { super('img', doc); }
    decode() { return Promise.resolve(); }
  }
  const controller = {
    busy: false,
    on(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
      return () => listeners.get(type)?.delete(fn);
    },
    send() { return true; }, canRetry() { return false; }, retry() {}, stop() {},
  };
  const audio = {
    played: [], stopped: [], supportsStartNotification: true,
    playLine(index, chunks, opts) {
      const entry = { index, chunks, opts };
      this.played.push(entry);
      return new Promise(resolve => { entry.resolve = resolve; });
    },
    stopLine(opts) { this.stopped.push(opts); },
  };
  const dom = { root: doc.createElement('div'), sidebar: doc.createElement('div'), gDashPerfSummary: doc.createElement('pre') };
  dom.gDashPerfSummary.id = 'g-dash-perf-summary';
  for (const node of Object.values(dom)) doc.body.appendChild(node);
  const fetchCalls = [];
  globalThis.fetch = async (url, opts) => { fetchCalls.push({ url, opts }); return Response.json({ backgrounds: [], works: [] }); };
  const app = mountAdv(dom, {
    controller, audio, clock, getSession: () => session, voiceEnabled: () => true,
    getCharacter: () => ({ id: 1, name: '测试角色' }), ImageClass: Image, loadPortrait: async () => null,
    fetchBackgrounds: async () => ({ backgrounds: [], works: [] }),
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
  });
  t.after(() => app.unmount());

  const emit = (type, event) => { for (const fn of [...(listeners.get(type) || [])]) fn(event); };
  let turnCounter = 0, currentTurnId = null;
  const startTurn = atMs => {
    clock.setNow(atMs);
    currentTurnId = `turn_${++turnCounter}`;
    controller.busy = true;
    const userMessage = { id: `u_${turnCounter}`, role: 'user', content: '你好' };
    session.messages.push(userMessage);
    emit('turnstart', { originId: session.id, assistantMessage: { id: currentTurnId, lines: [] }, userMessage });
  };
  // Like conversation.js, a line_audio event also stores the audio on the line record shown on stage.
  const lineRecords = new Map();
  const pushLine = (index, { zh = `台词${index}`, ja = `セリフ${index}` } = {}) => {
    const line = { index, zh, ja, emotion: 'gentle', act: {} };
    lineRecords.set(`${currentTurnId}:${index}`, line);
    emit('line', { messageId: currentTurnId, line });
  };
  const pushLineAudio = (index, status = 'ready') => {
    const chunks = status === 'ready' ? [{ index: 0, line: index, audio_url: `/audio/${currentTurnId}_${index}.wav` }] : [];
    const record = lineRecords.get(`${currentTurnId}:${index}`);
    if (record) record.audio = { status, chunks };
    emit('line_audio', { messageId: currentTurnId, line: index, status, chunks });
  };
  const finishTurn = telemetry => {
    controller.busy = false;
    emit('done', { originId: session.id, message: { id: `m_${turnCounter}`, role: 'assistant', content: '回复', lines: [] },
      meta: { telemetry } });
  };
  // One turn whose line 0 audio is ready; returns the play entry.
  const readyTurn = atMs => { startTurn(atMs); pushLine(0); pushLineAudio(0, 'ready'); return audio.played.at(-1); };
  const startAt = (entry, ms, info) => { clock.setNow(ms); entry.opts.onStart(info); };
  return { app, dom, audio, fetchCalls, startTurn, pushLine, pushLineAudio, finishTurn, readyTurn, startAt,
    summary: () => dom.gDashPerfSummary.textContent };
}

test('onStart before done records all 4 stage milestones and formats summary', t => {
  const h = setupStage(t, { clockMs: 1000 });
  assert.equal(h.summary(), '等待对话数据...');
  h.readyTurn(1000);
  assert.equal(h.audio.played.length, 1);
  h.startAt(h.audio.played[0], 1620);
  h.finishTurn({ total_ms: 850.4, marks: marks(210.2, 340.6, 580.1) });
  const timelines = h.app.getRecentTurnTimelines();
  assert.deepEqual(timelines, [{
    turn_seq: 1, request_start_ms: 0, llm_first_token_ms: 210, first_sentence_parsed_ms: 341,
    first_tts_ready_ms: 580, first_tts_queue_wait_ms: null, first_tts_synth_ms: null,
    first_tts_cached: null, first_audio_fetch_decode_ms: null, first_audio_play_ms: 620, total_ms: 850,
  }]);
  const expectedLine = '#1 首字: 210ms | 首句切出: 341ms | 首音就绪: 580ms | 首音播放: 620ms';
  assert.equal(formatTurnTimelineEntry(timelines[0]), expectedLine);
  assert.equal(h.summary(), expectedLine);
});

test('granular T07 breakdown records queue wait, synth, cache flag, and fetch+decode duration cleanly', t => {
  const h = setupStage(t, { clockMs: 2000 });
  const first = h.readyTurn(2000);
  h.startAt(first, 2510, { fetchDecodeMs: 38.4 });
  first.resolve('ended');
  h.finishTurn({
    t1_ttft_ms: 145.2,
    t2_first_sentence_ms: 230.6,
    t5_app_ttfa_ms: 460.1,
    first_tts_queue_wait_ms: 14.3,
    first_tts_synth_ms: 215.7,
    first_tts_cached: false,
    total_ms: 810,
  });

  const second = h.readyTurn(4000);
  h.startAt(second, 4210, { fetchDecodeMs: 11.2 });
  second.resolve('ended');
  h.finishTurn({
    t1_ttft_ms: 120.0,
    t2_first_sentence_ms: 185.0,
    t5_app_ttfa_ms: 192.4,
    first_tts_queue_wait_ms: 1.2,
    first_tts_synth_ms: 5.8,
    first_tts_cached: true,
    total_ms: 300,
  });

  // Silent turn: all granular fields stay strictly null and no noisy granular suffix is emitted
  h.startTurn(6000);
  h.pushLine(0, { zh: '（沉默）', ja: '' });
  h.pushLineAudio(0, 'skipped');
  h.finishTurn({
    t1_ttft_ms: 110.0,
    t2_first_sentence_ms: 160.0,
    t5_app_ttfa_ms: null,
    first_tts_queue_wait_ms: null,
    first_tts_synth_ms: null,
    first_tts_cached: null,
    total_ms: 210,
  });

  const timelines = h.app.getRecentTurnTimelines();
  assert.equal(timelines.length, 3);
  assert.equal(timelines[0].first_tts_queue_wait_ms, 14);
  assert.equal(timelines[0].first_tts_synth_ms, 216);
  assert.equal(timelines[0].first_tts_cached, false);
  assert.equal(timelines[0].first_audio_fetch_decode_ms, 38);

  assert.equal(timelines[1].first_tts_cached, true);
  assert.equal(timelines[1].first_audio_fetch_decode_ms, 11);

  assert.equal(timelines[2].first_tts_ready_ms, null);
  assert.equal(timelines[2].first_tts_queue_wait_ms, null);
  assert.equal(timelines[2].first_tts_synth_ms, null);
  assert.equal(timelines[2].first_tts_cached, null);
  assert.equal(timelines[2].first_audio_fetch_decode_ms, null);

  const lines = h.summary().split('\n');
  assert.equal(lines.length, 3);
  assert.equal(lines[0], '#3 首字: 110ms | 首句切出: 160ms | 首音就绪: -- | 首音播放: --');
  assert.equal(
    lines[1],
    '#2 首字: 120ms | 首句切出: 185ms | 首音就绪: 192ms | 首音播放: 210ms | 语音排队: 1ms | 语音生成: 6ms(缓存) | 下载解码: 11ms',
  );
  assert.equal(
    lines[2],
    '#1 首字: 145ms | 首句切出: 231ms | 首音就绪: 460ms | 首音播放: 510ms | 语音排队: 14ms | 语音生成: 216ms(合成) | 下载解码: 38ms',
  );
  assert.equal(h.fetchCalls.length, 0);
});

test('done arriving before onStart never leaks previous turn first_audio_play_ms and updates in place when onStart fires', t => {
  const h = setupStage(t, { clockMs: 1000 });
  const first = h.readyTurn(1000);
  h.startAt(first, 1620);
  first.resolve('ended');
  h.finishTurn({ total_ms: 850, marks: marks(210, 341, 580) });

  // Turn 2: done arrives before audio playback starts
  h.readyTurn(3000);
  assert.equal(h.audio.played.length, 2);
  h.finishTurn({ total_ms: 400, marks: marks(120, 180, 310) });
  let timelines = h.app.getRecentTurnTimelines();
  assert.equal(timelines.length, 2);
  assert.equal(timelines[1].turn_seq, 2);
  assert.equal(timelines[1].first_audio_play_ms, null);
  assert.equal(h.summary().split('\n')[0], '#2 首字: 120ms | 首句切出: 180ms | 首音就绪: 310ms | 首音播放: --');

  h.startAt(h.audio.played[1], 3350);
  timelines = h.app.getRecentTurnTimelines();
  assert.equal(timelines[1].first_audio_play_ms, 350);
  assert.equal(h.summary().split('\n')[0], '#2 首字: 120ms | 首句切出: 180ms | 首音就绪: 310ms | 首音播放: 350ms');
});

test('skipped line 0 still records first_audio_play_ms when line 1 starts playing', t => {
  const h = setupStage(t, { clockMs: 5000 });
  h.startTurn(5000);
  h.pushLine(0, { zh: '（轻轻点头）', ja: '' });
  h.pushLineAudio(0, 'skipped');
  h.pushLine(1, { zh: '早上好。', ja: 'おはよう。' });
  h.pushLineAudio(1, 'ready');
  assert.equal(h.audio.played.length, 0);
  h.app.action('advance');
  assert.equal(h.audio.played.length, 1);
  assert.equal(h.audio.played[0].index, 1);
  h.startAt(h.audio.played[0], 5480);
  h.finishTurn({ total_ms: 700, marks: marks(150, 260, 410) });
  const timelines = h.app.getRecentTurnTimelines();
  assert.equal(timelines.length, 1);
  assert.equal(timelines[0].first_audio_play_ms, 480);
  assert.equal(h.summary(), '#1 首字: 150ms | 首句切出: 260ms | 首音就绪: 410ms | 首音播放: 480ms');
});

test('a manual 语音 replay never counts as the turn first audio when the first line played no sound', async t => {
  const h = setupStage(t, { clockMs: 1000 });
  // The browser refuses to start audio (no gesture yet): line 0 settles without any onStart.
  const first = h.readyTurn(1000);
  first.resolve('blocked');
  await tick();
  h.finishTurn({ total_ms: 850, marks: marks(210, 341, 580) });
  assert.equal(h.app.player.state, 'waiting_advance');

  // Thirty seconds later the player taps 语音 on the same line and it is heard.
  h.app.action('replay_voice');
  assert.equal(h.audio.played.length, 2, 'the replay reaches the audio player');
  h.startAt(h.audio.played[1], 31000);
  h.audio.played[1].resolve('ended');
  await tick();
  let timelines = h.app.getRecentTurnTimelines();
  assert.equal(timelines[0].first_audio_play_ms, null, 'the replay is not the reply reaching the ear');
  assert.equal(h.summary(), '#1 首字: 210ms | 首句切出: 341ms | 首音就绪: 580ms | 首音播放: --');

  // The next turn's own first line is still measured.
  const second = h.readyTurn(40000);
  h.startAt(second, 40450);
  timelines = h.app.getRecentTurnTimelines();
  assert.equal(timelines.at(-1).turn_seq, 2);
  assert.equal(timelines.at(-1).first_audio_play_ms, 450);
});

test('ring buffer retains at most 5 recent turns and sends zero extra telemetry network requests', t => {
  const h = setupStage(t, { clockMs: 1000 });
  for (let i = 1; i <= 6; i++) {
    const entry = h.readyTurn(i * 1000);
    h.startAt(entry, i * 1000 + 300 + i);
    entry.resolve('ended');
    h.finishTurn({ total_ms: 500 + i, marks: marks(100 + i, 200 + i, 250 + i) });
  }
  const timelines = h.app.getRecentTurnTimelines();
  assert.equal(timelines.length, 5);
  assert.deepEqual(timelines.map(entry => entry.turn_seq), [2, 3, 4, 5, 6]);
  const lines = h.summary().split('\n');
  assert.equal(lines.length, 5);
  assert.match(lines[0], /^#6 /);
  assert.match(lines[4], /^#2 /);
  assert.equal(h.fetchCalls.length, 0);
});

test('main.js auto-binds #g-dash-perf-summary and updates it from SSE done telemetry', async t => {
  const indexHtml = fs.readFileSync(new URL('../frontend/index.html', import.meta.url), 'utf8');
  assert.ok(indexHtml.includes('id="g-dash-perf-summary"'));
  assert.ok(indexHtml.includes('<span class="diag-title">最近对话阶段耗时 (首字 / 首句切出 / 首音就绪 / 首音播放)</span>'));

  const doc = fakeDocument();
  globalThis.document = doc;
  globalThis.window = { innerWidth: 1280 };
  t.after(() => { delete globalThis.document; });
  globalThis.localStorage = { getItem: () => null, setItem() {} };
  const advRoot = doc.createElement('div');
  advRoot.id = 'advRoot';
  const perfNode = doc.createElement('pre');
  perfNode.id = 'g-dash-perf-summary';
  perfNode.textContent = '等待对话数据...';
  doc.body.appendChild(advRoot);
  doc.body.appendChild(perfNode);

  const sessions = [{ id: 's_0', title: 'Session 0', messages: [], settings: advSettings() }];
  const getActive = () => sessions[0];
  const stream = fakeChatStream();
  let seq = 0;
  const audio = {
    isPlaying: false, played: [], supportsStartNotification: true,
    playLine(index, chunks, opts) { this.played.push({ index, chunks, opts }); opts?.onStart?.(); return Promise.resolve('ended'); },
    stopLine() {},
  };
  const noop = () => {};
  const app = initApp({
    initialize: false, state: { sessions, activeId: 's_0', global: { voiceMode: true } }, getActive,
    getSession: id => sessions.find(s => s.id === id), isSessionDeleting: () => false,
    getCurrentActiveProvider: () => null, getVoiceProfiles: () => [], haveProvidersLoaded: () => true,
    saveState: noop, autoTitle: noop, persistSession: async () => {}, clearMicTimers: noop,
    getCurrentVoice: () => null, stopCurrentVoice: noop, uid: () => `m_${++seq}`, fetch: stream.fetch,
    showToast: noop, fetchAndCacheAudio: async () => {}, streamAudioController: audio,
    addMessage(role, content) { const msg = { id: `m_${++seq}`, role, content }; getActive().messages.push(msg); return msg; },
    fetchSessionHistoryPage: async () => ({ messages: [], has_more: false }),
  });
  app.fullRender();
  t.after(() => { app.conversation.stop(); app.adv?.unmount(); });

  // Each turn sends, gets one voiced line, then ends with the given meta.
  const turn = async (n, text, zh, ja, meta) => {
    app.sendMessage(text);
    await tick();
    const req = stream.requests[n];
    await req.event('line', { index: 0, zh, ja, emotion: 'gentle', act: {} });
    await req.event('line_audio', { line: 0, status: 'ready', chunks: [{ index: 0, line: 0, audio_url: `/audio/cache/${n}.wav` }] });
    await req.onEnd(zh, meta);
  };
  await turn(0, '测试端到端耗时', '你好。', 'こんにちは。', { telemetry: { total_ms: 610, marks: marks(140, 220, 390) } });
  assert.match(perfNode.textContent, /^#1 首字: 140ms \| 首句切出: 220ms \| 首音就绪: 390ms \| 首音播放: \d+ms$/);

  // Turn 2: real backend ChatTurnProfiler.to_dict() payload shape + latency_ms
  await turn(1, '第二轮', '第二句。', '二番目。',
    { latency_ms: 720, telemetry: { t1_ttft_ms: 160.4, t2_first_sentence_ms: 280.2, t5_app_ttfa_ms: 450.8 } });
  const lines = perfNode.textContent.split('\n');
  assert.equal(lines.length, 2);
  assert.match(lines[0], /^#2 首字: 160ms \| 首句切出: 280ms \| 首音就绪: 451ms \| 首音播放: \d+ms$/);
  assert.equal(app.adv.getRecentTurnTimelines()[1].total_ms, 720);
});
