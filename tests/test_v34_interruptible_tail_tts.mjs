import assert from 'node:assert/strict';
import test from 'node:test';
import { mountAdv } from '../frontend/src/adv/adv_app.js';
import { createConversation } from '../frontend/src/conversation.js';
import { StreamAudioController } from '../frontend/src/audio_player.js';
import { clearMemAudioCache } from '../frontend/src/cache.js';
import { DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { fakeDocument, fakeClock, Element } from './helpers/adv_dom.mjs';
import { fakeChatStream, tick } from './helpers/chat_stream.mjs';

const advSettings = () => ({ ...DEFAULT_SESSION_SETTINGS, advEnabled: true, advTextIntervalMs: 0 });

function mountFullStage(t, { voiceMode = true, clockMs = 1000, audioOverride = null, extraSessions = [] } = {}) {
  const doc = fakeDocument();
  globalThis.document = doc;
  let nowMs = clockMs;
  const clock = { ...fakeClock(), now: () => nowMs, setNow: ms => { nowMs = ms; } };
  const stream = fakeChatStream();
  const session = { id: 's_v34', title: 'v3.4', settings: advSettings(), messages: [] };
  const sessions = [session, ...extraSessions.map(s => ({ settings: advSettings(), messages: [], ...s }))];
  const state = { activeId: session.id, global: { voiceMode, ttsPreset: '' } };
  const getActive = () => sessions.find(s => s.id === state.activeId) || null;
  let seq = 0;
  let stopOtherVoiceCalls = 0;

  const audio = audioOverride || {
    isPlaying: false,
    played: [],
    stopped: [],
    supportsStartNotification: true,
    playLine(index, chunks, opts) {
      this.isPlaying = true;
      const entry = { index, chunks, opts, resolved: false };
      entry.promise = new Promise(resolve => {
        entry.resolve = outcome => {
          if (entry.resolved) return;
          entry.resolved = true;
          this.isPlaying = false;
          resolve(outcome);
        };
      });
      this.played.push(entry);
      return entry.promise;
    },
    stopLine(opts) {
      this.stopped.push(opts || {});
      this.isPlaying = false;
      for (const entry of this.played) {
        if (!entry.resolved) entry.resolve('interrupted');
      }
    },
  };

  const controller = createConversation({
    state,
    getActive,
    getSession: id => sessions.find(s => s.id === id) || null,
    addMessage(role, content) {
      const msg = { id: `m_${++seq}`, role, content, ts: Date.now() };
      getActive()?.messages.push(msg);
      return msg;
    },
    uid: (prefix = 'm') => `${prefix}_${++seq}`,
    saveState() {},
    persistSession: async () => {},
    isSessionDeleting: () => false,
    audioStore: new Map(),
    putCachedAudioBlob() {},
    fetchAndCacheAudio: async () => null,
    audioPlayer: audio,
    getCurrentVoice: () => null,
    stopCurrentVoice() {
      stopOtherVoiceCalls += 1;
      audio.stopLine?.({ fadeMs: 0 });
    },
    fetch: stream.fetch,
  });

  class Image extends Element {
    constructor() { super('img', doc); }
    decode() { return Promise.resolve(); }
  }
  const dom = {
    root: doc.createElement('div'),
    sidebar: doc.createElement('div'),
    gDashPerfSummary: doc.createElement('pre'),
  };
  dom.gDashPerfSummary.id = 'g-dash-perf-summary';
  for (const node of Object.values(dom)) doc.body.appendChild(node);

  const app = mountAdv(dom, {
    controller,
    audio,
    clock,
    getSession: getActive,
    voiceEnabled: () => state.global.voiceMode,
    getCharacter: () => ({ id: 1, name: '澄川 栞' }),
    stopOtherVoice: () => { stopOtherVoiceCalls += 1; },
    ImageClass: Image,
    loadPortrait: async () => null,
    fetchBackgrounds: async () => ({ backgrounds: [], works: [] }),
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
  });

  t.after(() => {
    controller.stop();
    app.unmount();
  });

  return {
    app, controller, session, sessions, state, stream, audio, dom, clock,
    get stopOtherVoiceCalls() { return stopOtherVoiceCalls; },
  };
}

test('tail voice send-to-interrupt stops Web Audio immediately, preserves Turn 1 lines, flags interrupt_voice_tail, and isolates stale events', async t => {
  const h = mountFullStage(t);
  assert.equal(h.controller.send('你好'), true);
  await tick();
  const req1 = h.stream.requests[0];
  assert.equal(h.controller.inVoiceTail, false);
  assert.equal(h.controller.canSend, false);

  await req1.event('turn_started', { session_id: 's_v34', user_message_id: 101 });
  await req1.event('text', { delta_chinese: '第一句。第二句。' });
  await req1.event('line', { index: 0, zh: '第一句。', ja: '一つ目。', emotion: 'happy', act: {} });
  await req1.event('line', { index: 1, zh: '第二句。', ja: '二つ目。', emotion: 'gentle', act: {} });
  await req1.event('audio_chunk', { index: 0, line: 0, audio_url: '/audio/t1_l0.wav', sentence: '一つ目。', emotion: 'happy' });
  await req1.event('line_audio', { line: 0, status: 'ready', chunks: [{ index: 0, line: 0, audio_url: '/audio/t1_l0.wav', sentence: '一つ目。' }] });
  assert.equal(h.audio.played.length, 1);
  assert.equal(h.audio.isPlaying, true, 'Line 0 audio is actively playing');

  // LLM finished text; line 1 voice is still pending on backend.
  await req1.event('progress', { stage: 'voice' });
  assert.equal(h.controller.busy, true);
  assert.equal(h.controller.inVoiceTail, true);
  assert.equal(h.controller.canSend, true);

  // Player opens input while line 0 is still playing and sends Turn 2 directly.
  h.app.action('input');
  const input = h.app.textbox.inputElement;
  const sendBtn = h.app.stage.stage.querySelector('.adv-player-send-btn');
  assert.equal(sendBtn.disabled, false);
  assert.equal(sendBtn.title, '发送并跳过剩余语音 (Enter)');
  input.value = '立刻接下一句';
  input.dispatchEvent({ type: 'keydown', key: 'Enter' });
  await tick();

  // 1. Old Web Audio stopped immediately (zero cross-talk)
  assert.equal(h.audio.isPlaying, false);
  assert.ok(h.audio.stopped.length >= 1, 'playing audio must be stopped on send-to-interrupt');
  assert.equal(h.audio.played[0].resolved, true);

  // 2. Old SSE stream aborted via AbortController
  assert.equal(req1.options.signal.aborted, true, 'Turn 1 SSE request must be aborted');

  // 3. Turn 1's complete reply preserved in history before Turn 2's user message
  assert.equal(h.session.messages.length, 3);
  assert.equal(h.session.messages[0].role, 'user');
  assert.equal(h.session.messages[1].role, 'assistant');
  assert.equal(h.session.messages[1].content, '第一句。第二句。');
  assert.equal(h.session.messages[1].japanese, '一つ目。二つ目。');
  assert.equal(h.session.messages[1].serverUserMessageId, 101);
  assert.deepEqual(h.session.messages[1].lines.map(l => l.audio.status), ['ready', 'failed']);
  assert.equal(h.session.messages[2].role, 'user');
  assert.equal(h.session.messages[2].content, '立刻接下一句');

  // 4. Turn 2 request sent with interrupt_voice_tail: true
  assert.equal(h.stream.requests.length, 2);
  const req2 = h.stream.requests[1];
  assert.equal(req2.prompt, '立刻接下一句');
  assert.equal(req2.interrupt_voice_tail, true);
  assert.equal(h.controller.inVoiceTail, false);
  assert.equal(h.controller.canSend, false);

  // 5. Rapid double-click / extra send during Turn 2's active LLM generation is blocked!
  assert.equal(h.controller.send('误触连发'), false);
  assert.equal(h.stream.requests.length, 2);

  // 6. Stale events from Turn 1 never leak into Turn 2's stage or audio queue
  try {
    await req1.event('line_audio', { line: 1, status: 'ready', chunks: [{ index: 1, line: 1, audio_url: '/audio/stale.wav' }] });
  } catch { /* stream already aborted */ }
  assert.equal(h.audio.played.length, 1, 'stale Turn 1 audio must never play on Turn 2 stage');

  // 7. Turn 2 plays cleanly on stage
  await req2.event('line', { index: 0, zh: '第二轮的新台词。', ja: '新しいセリフ。', emotion: 'gentle', act: {} });
  await req2.event('line_audio', { line: 0, status: 'ready', chunks: [{ index: 0, line: 0, audio_url: '/audio/t2_l0.wav', sentence: '新しいセリフ。' }] });
  assert.equal(h.audio.played.length, 2);
  assert.equal(h.audio.played[1].chunks[0].audio_url, '/audio/t2_l0.wav');
  h.audio.played[1].opts.onStart({ fetchDecodeMs: 25 });
  assert.equal(h.app.textbox.currentPrimaryText, '第二轮的新台词。');
  await req2.onEnd('第二轮的新台词。', {
    japanese: '新しいセリフ。',
    lines: [{
      index: 0, zh: '第二轮的新台词。', ja: '新しいセリフ。', emotion: 'gentle', act: {},
      audio: { status: 'ready', chunks: [{ index: 0, line: 0, audio_url: '/audio/t2_l0.wav', sentence: '新しいセリフ。' }] },
    }],
  });
});

test('sending during post-done audio playback stops current Web Audio without setting interrupt_voice_tail', async t => {
  const h = mountFullStage(t);
  assert.equal(h.controller.send('第一句'), true);
  await tick();
  const req1 = h.stream.requests[0];
  await req1.event('line', { index: 0, zh: '正在播放尾句。', ja: '再生中です。', emotion: 'gentle', act: {} });
  await req1.event('line_audio', { line: 0, status: 'ready', chunks: [{ index: 0, line: 0, audio_url: '/audio/tail.wav' }] });
  await req1.onEnd('正在播放尾句。', {
    japanese: '再生中です。',
    lines: [{
      index: 0, zh: '正在播放尾句。', ja: '再生中です。', emotion: 'gentle', act: {},
      audio: { status: 'ready', chunks: [{ index: 0, line: 0, audio_url: '/audio/tail.wav' }] },
    }],
  });
  for (let i = 0; i < 10 && h.controller.busy; i++) await tick();
  assert.equal(h.controller.busy, false);
  assert.equal(h.audio.isPlaying, true, 'SSE done arrived while Web Audio is still playing');

  h.app.action('input');
  const input = h.app.textbox.inputElement;
  input.value = '播到一半我就发下一句';
  input.dispatchEvent({ type: 'keydown', key: 'Enter' });
  await tick();

  assert.equal(h.audio.isPlaying, false, 'Web Audio must stop immediately before Turn 2');
  assert.equal(h.stream.requests.length, 2);
  assert.equal(h.stream.requests[1].interrupt_voice_tail, undefined);
});

test('loadingOlder blocks voice-tail send without cancelling Turn 1', async t => {
  const h = mountFullStage(t);
  assert.equal(h.controller.send('第一句'), true);
  await tick();
  const req1 = h.stream.requests[0];
  await req1.event('line', { index: 0, zh: '一句。', ja: '一つ。', emotion: 'gentle', act: {} });
  await req1.event('progress', { stage: 'voice' });
  assert.equal(h.controller.inVoiceTail, true);

  h.session.loadingOlder = true;
  assert.equal(h.controller.canSend, false);
  assert.equal(h.controller.inVoiceTail, false);
  assert.equal(h.controller.send('不应发出去'), false);
  assert.equal(req1.options.signal.aborted, false, 'blocked send must not abort Turn 1');
  assert.equal(h.stream.requests.length, 1);
});

test('StreamAudioController measures first_audio_fetch_decode_ms and feeds #g-dash-perf-summary with zero text leakage', async t => {
  clearMemAudioCache();
  const prevWindow = globalThis.window;
  const prevFetch = globalThis.fetch;
  let nowMs = 5000;

  class FakeGain {
    constructor() {
      this.gain = {
        value: 1,
        setValueAtTime() {},
        linearRampToValueAtTime() {},
        cancelScheduledValues() {},
      };
    }
    connect() {}
    disconnect() {}
  }
  class FakeSource {
    constructor() { this.buffer = null; this.onended = null; }
    connect() {}
    disconnect() {}
    start() { setTimeout(() => this.onended?.(), 80); }
    stop() {}
  }
  class FakeAudioContext {
    constructor() {
      this.state = 'running';
      this._origin = Date.now();
      this.destination = {};
    }
    get currentTime() { return 1.0 + (Date.now() - this._origin) / 1000; }
    createGain() { return new FakeGain(); }
    createBufferSource() { return new FakeSource(); }
    decodeAudioData() {
      nowMs += 27; // deterministic 27ms decode time
      return Promise.resolve({ duration: 0.4 });
    }
    close() { return Promise.resolve(); }
  }

  globalThis.window = { AudioContext: FakeAudioContext };
  globalThis.fetch = async () => {
    nowMs += 18; // deterministic 18ms fetch time -> total 45ms fetch+decode
    return new Response(new Blob(['RIFFfakewav'], { type: 'audio/wav' }), { status: 200 });
  };

  const realAudio = new StreamAudioController({ now: () => nowMs });
  t.after(async () => {
    await realAudio.close();
    clearMemAudioCache();
    globalThis.window = prevWindow;
    globalThis.fetch = prevFetch;
  });

  const h = mountFullStage(t, { clockMs: 5000, audioOverride: realAudio });
  assert.equal(h.controller.send('秘密测试内容_sk_secret_123'), true);
  await tick();
  const req = h.stream.requests[0];
  await req.event('line', { index: 0, zh: '台词绝不出现在性能日志里。', ja: 'テスト。', emotion: 'happy', act: {} });
  await req.event('line_audio', {
    line: 0, status: 'ready', chunks: [{ index: 0, line: 0, audio_url: '/audio/v34_decode_test.wav' }],
  });

  // Wait for fetch + decode + scheduled start notification
  for (let i = 0; i < 40; i++) {
    const list = h.app.getRecentTurnTimelines();
    if (list.length > 0 && list[0].first_audio_fetch_decode_ms !== null) break;
    await new Promise(resolve => setTimeout(resolve, 10));
  }

  await req.onEnd('台词绝不出现在性能日志里。', {
    japanese: 'テスト。',
    latency_ms: 480,
    telemetry: {
      t1_ttft_ms: 130.2,
      t2_first_sentence_ms: 205.8,
      t5_app_ttfa_ms: 390.4,
      first_tts_queue_wait_ms: 9.6,
      first_tts_synth_ms: 175.1,
      first_tts_cached: false,
    },
    lines: [{
      index: 0, zh: '台词绝不出现在性能日志里。', ja: 'テスト。', emotion: 'happy', act: {},
      audio: { status: 'ready', chunks: [{ index: 0, line: 0, audio_url: '/audio/v34_decode_test.wav' }] },
    }],
  });
  for (let i = 0; i < 10 && h.controller.busy; i++) await tick();

  const timelines = h.app.getRecentTurnTimelines();
  assert.equal(timelines.length, 1);
  assert.equal(timelines[0].first_audio_fetch_decode_ms, 45);
  assert.equal(timelines[0].first_tts_queue_wait_ms, 10);
  assert.equal(timelines[0].first_tts_synth_ms, 175);
  assert.equal(timelines[0].first_tts_cached, false);

  const summary = h.dom.gDashPerfSummary.textContent;
  assert.match(summary, /语音排队: 10ms \| 语音生成: 175ms\(合成\) \| 下载解码: 45ms/);
  assert.equal(summary.includes('秘密测试内容'), false);
  assert.equal(summary.includes('sk_secret_123'), false);
  assert.equal(summary.includes('台词绝不出现在性能日志里'), false);
});

test('double-clicking send button during voice tail fires strictly one follow-up turn', async t => {
  const h = mountFullStage(t);
  assert.equal(h.controller.send('先说一句'), true);
  await tick();
  const req1 = h.stream.requests[0];
  await req1.event('line', { index: 0, zh: '一句。', ja: '一つ。', emotion: 'gentle', act: {} });
  await req1.event('line_audio', { line: 0, status: 'failed', chunks: [] });
  h.app.action('advance');
  await req1.event('progress', { stage: 'voice' });

  const input = h.app.textbox.inputElement;
  const sendBtn = h.app.stage.stage.querySelector('.adv-player-send-btn');
  input.value = '只发一次';
  sendBtn.click();
  // Immediate second click before network responds must be ignored.
  input.value = '不该重复发';
  sendBtn.click();
  await tick();

  assert.equal(h.stream.requests.length, 2);
  assert.equal(h.stream.requests[1].prompt, '只发一次');
  assert.equal(h.stream.requests[1].interrupt_voice_tail, true);
  assert.equal(sendBtn.disabled, true);
});

test('switching to another session while Session A is in voice tail shows normal input chrome and still allows immediate send', async t => {
  const h = mountFullStage(t, { extraSessions: [{ id: 's_other', title: 'Other' }] });
  assert.equal(h.controller.send('会话A第一句'), true);
  await tick();
  const reqA = h.stream.requests[0];
  await reqA.event('line', { index: 0, zh: '会话A回复。', ja: 'テストA。', emotion: 'gentle', act: {} });
  await reqA.event('line_audio', { line: 0, status: 'failed', chunks: [] });
  h.app.action('advance');
  await reqA.event('progress', { stage: 'voice' });

  const input = h.app.textbox.inputElement;
  const sendBtn = h.app.stage.stage.querySelector('.adv-player-send-btn');
  assert.equal(sendBtn.disabled, false);
  assert.equal(sendBtn.title, '发送并跳过剩余语音 (Enter)');
  assert.equal(input.placeholder, '语音还在准备，可直接发送下一句（发送将跳过剩余语音）');

  // Switch active session to Session B while Session A's voice tail is still active.
  h.state.activeId = 's_other';
  h.app.update();

  assert.equal(sendBtn.disabled, false, 'Session B remains ready to send immediately');
  assert.equal(sendBtn.title, '发送 (Enter)', 'Session B must not display Session A voice-tail title');
  assert.equal(
    input.placeholder,
    '请输入你的回答（Enter 发送，Shift+Enter 换行）',
    'Session B must not display Session A voice-tail placeholder',
  );

  // Sending from Session B cleanly stops Session A's tail without sending interrupt_voice_tail for Session B.
  input.value = '会话B的新消息';
  input.dispatchEvent({ type: 'keydown', key: 'Enter' });
  await tick();
  assert.equal(reqA.options.signal.aborted, true);
  assert.equal(h.stream.requests.length, 2);
  assert.equal(h.stream.requests[1].session_id, 's_other');
  assert.equal(h.stream.requests[1].prompt, '会话B的新消息');
  assert.equal(h.stream.requests[1].interrupt_voice_tail, undefined);
});
