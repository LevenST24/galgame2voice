import assert from 'node:assert/strict';
import { test } from 'node:test';
import { StreamAudioController } from '../frontend/src/audio_player.js';
import { normalizeLines, normalizeSnapshot, portableSnapshot } from '../frontend/src/session_data.js';
import { mapBackendMessage } from '../frontend/src/main.js';
import { state, loadState, saveState, DEFAULT_SESSION_SETTINGS, DEFAULT_GLOBAL } from '../frontend/src/store.js';
import { tick } from './helpers/chat_stream.mjs';
import { conversationHarness } from './helpers/js_a_cases.mjs';

async function startTurn(prompt, chunk, { on = {} } = {}) {
  const app = conversationHarness();
  for (const [event, handler] of Object.entries(on)) app.conversation.on(event, handler);
  app.conversation.send(prompt);
  const request = app.stream.requests[0];
  await request.onChunk(chunk);
  return { app, request };
}

test('Controller: failed with partial chunks', async () => {
  const lineAudioEvents = [];
  const { app, request } = await startTurn('部分失败', '回复', { on: { line_audio: event => lineAudioEvents.push(event) } });
  await request.event('line', { index: 0, zh: '回复', ja: 'へんじ', emotion: 'sad', act: {} });
  await request.event('line_audio', { line: 0, status: 'failed', error: 'TTS failed',
    chunks: [{ index: 0, line: 0, audio_url: '/audio/partial.wav', sentence: 'へん' }] });
  assert.equal(lineAudioEvents.length, 1);
  assert.equal(lineAudioEvents[0].status, 'failed');
  assert.equal(lineAudioEvents[0].chunks.length, 1);
  assert.equal(lineAudioEvents[0].chunks[0].audio_url, '/audio/partial.wav');
  await request.onEnd('回复');
  const finalMsg = app.session.messages.at(-1);
  assert.equal(finalMsg.lines[0].audio.status, 'failed');
  assert.equal(finalMsg.lines[0].audio.chunks.length, 1);
});

test('Controller: pending lines becoming failed on error and on cancel', async () => {
  const { app: appError, request: reqError } = await startTurn('错误测试', '错误');
  await reqError.event('line', { index: 0, zh: '错误', ja: 'エラー', emotion: 'sad', act: {} });
  await reqError.onEnd('', { error: 'Network Error', errorCode: 'NETWORK_ERR' });
  assert.equal(appError.session.messages.length, 2);
  assert.equal(appError.session.messages[1].lines[0].audio.status, 'failed');
  assert.equal(appError.conversation.busy, false);

  const { app: appCancel, request: reqCancel } = await startTurn('取消测试', '部分回复');
  await reqCancel.event('line', { index: 0, zh: '部分', ja: 'ぶぶん', emotion: 'gentle', act: {} });
  appCancel.conversation.stop();
  await tick();
  assert.equal(appCancel.session.messages.at(-1).lines[0].audio.status, 'failed');
});

class FakeAudioContext {
  state = 'running'; currentTime = 0; destination = {}; resumes = 0; createdGains = []; createdSources = [];
  createGain() {
    const gainNode = {
      gain: { value: 1, setValueAtTime(v) { this.value = v; }, cancelScheduledValues() {}, linearRampToValueAtTime(v) { this.value = v; } },
      connections: new Set(), disconnects: 0,
      connect(target) { this.connections.add(target); },
      disconnect() { this.connections.clear(); this.disconnects++; },
    };
    this.createdGains.push(gainNode);
    return gainNode;
  }
  createBufferSource() {
    const src = { buffer: null, connect() {}, disconnect() {}, start(t) { this.startTime = t; }, stop() { this.stopped = true; },
      finish() { this.onended?.(); } };
    this.createdSources.push(src);
    return src;
  }
  async decodeAudioData() { return { duration: 1 }; }
  async resume() { this.resumes++; this.state = 'running'; }
  async close() { this.state = 'closed'; }
}

const blob = () => new Blob([new Uint8Array([1, 2, 3])], { type: 'audio/wav' });

function setupAudioPlayer(fetchImpl) {
  globalThis.window = { AudioContext: FakeAudioContext };
  if (fetchImpl) globalThis.fetch = fetchImpl;
  return new StreamAudioController();
}

test('AudioPlayer: every terminal path disconnects its line gain exactly once', async () => {
  const player = setupAudioPlayer(null);
  for (const outcome of ['ended', 'stop', 'fade', 'decode', 'fetch']) {
    globalThis.fetch = async () => { if (outcome === 'fetch') throw new Error('fetch failure'); return new Response(blob()); };
    player.ensureContext().decodeAudioData = async () => { if (outcome === 'decode') throw new Error('decode failure'); return { duration: 1 }; };
    const promise = player.playLine(0, [{ audio_url: `/audio/cleanup-${outcome}.wav` }]);
    const gain = player.ctx.createdGains.at(-1); await tick(10);
    if (outcome === 'ended') player.ctx.createdSources.at(-1).finish();
    if (outcome === 'stop' || outcome === 'fade') player.stopLine({ fadeMs: outcome === 'fade' ? 1 : 0 });
    assert.equal(await promise, ['stop', 'fade'].includes(outcome) ? 'interrupted' : ['decode', 'fetch'].includes(outcome) ? 'network' : 'ended');
    if (outcome === 'fade') await new Promise(resolve => setTimeout(resolve, 30));
    player.stopLine({ fadeMs: 0 });
    assert.equal(gain.connections.size, 0, outcome); assert.equal(gain.disconnects, 1, outcome);
  }
  await player.close();
});

test('AudioPlayer: playLine failed if no chunk can play', async () => {
  const player = setupAudioPlayer(null);
  assert.equal(await player.playLine(0, []), 'failed');
  // Network failure for all chunks. The file is not confirmed gone, so the attempt is retryable.
  globalThis.fetch = async () => { throw new TypeError('Network error'); };
  const pFailed = player.playLine(0, [{ audio_url: '/audio/fail.wav', index: 0 }]);
  await tick(10);
  assert.equal(await pFailed, 'network');
  await player.close();
});

test('AudioPlayer: playLine partial-failure plays remaining chunks and ends', async () => {
  let calls = 0;
  const player = setupAudioPlayer(async () => {
    calls++;
    if (calls === 1) throw new Error('Chunk 0 failed');
    return new Response(blob());
  });
  const playPromise = player.playLine(0, [{ audio_url: '/audio/bad.wav', index: 0 }, { audio_url: '/audio/good.wav', index: 1 }]);
  await tick(10);
  assert.equal(player.ctx.createdSources.length, 1);
  player.ctx.createdSources[0].finish();
  assert.equal(await playPromise, 'ended');
  await player.close();
});

const snapshotSession = (id, title, messages, extra = {}) =>
  ({ id, title, createdAt: 100, updatedAt: 200, settings: {}, messages, ...extra });
const readyLine = ({ index = 0, zh, ja, emotion = 'gentle', act = {}, audioUrl, sentence = ja }) => ({ index, zh, ja, emotion, act,
  audio: { status: 'ready', chunks: audioUrl ? [{ index: 0, line: index, audio_url: audioUrl, sentence }] : [] } });

test('Persistence: round trip through localStorage keeps lines', () => {
  const saved = new Map();
  globalThis.localStorage = { getItem: key => saved.get(key) ?? null, setItem: (key, val) => saved.set(key, val),
    removeItem: key => saved.delete(key) };
  loadState();
  const session = state.sessions[0];
  session.messages.push({ id: 'm_test', role: 'assistant', content: '你好', ts: Date.now(),
    lines: [readyLine({ zh: '你好', ja: 'こんにちは', act: { face: 'smile' }, audioUrl: '/a.wav' })] });
  saveState();
  loadState();
  const reloadedMsg = state.sessions.find(s => s.id === session.id).messages.find(m => m.id === 'm_test');
  assert.ok(reloadedMsg.lines);
  assert.equal(reloadedMsg.lines.length, 1);
  assert.equal(reloadedMsg.lines[0].zh, '你好');
  assert.equal(reloadedMsg.lines[0].audio.status, 'ready');
  assert.equal(reloadedMsg.lines[0].audio.chunks[0].audio_url, '/a.wav');
});

test('Persistence: stored pending audio becomes failed', () => {
  const [line] = normalizeLines([{ index: 0, zh: '你好', ja: 'こんにちは', emotion: 'gentle', act: {},
    audio: { status: 'pending', chunks: [] } }]);
  assert.equal(line.audio.status, 'failed');
});

test('Persistence: normalizeLines defaults missing or non-object act to empty object instead of dropping line', () => {
  const lines = normalizeLines([
    { index: 0, zh: '无act字段', ja: 'ja', emotion: 'gentle' },
    { index: 1, zh: 'act为字符串', ja: 'ja', emotion: 'gentle', act: 'bad' },
    { index: 2, zh: 'act为null', ja: 'ja', emotion: 'gentle', act: null },
    { index: 3, zh: '正常act', ja: 'ja', emotion: 'gentle', act: { face: 'smile' } },
  ]);
  assert.deepEqual(lines.map(line => line.act), [{}, {}, {}, { face: 'smile' }]);
});

test('Persistence: normalizeSnapshot validates lines and drops invalid entries', () => {
  const normalized = normalizeSnapshot({ sessions: [snapshotSession('s_test', '测试', [
    { id: 'm_valid', role: 'assistant', content: '有效', ts: 100, lines: [
      readyLine({ zh: '正确', ja: 'せいかい', act: { face: 'smile' } }),
      { index: -1, zh: '负索引' },
      { index: 1, zh: 123 },
      { index: 2, zh: '无act', ja: 'ja', emotion: 'gentle', act: 'not-an-object' },
      { index: 3, zh: '未知状态', ja: 'ja', emotion: 'gentle', act: {}, audio: { status: 'weird' } },
    ] },
    { id: 'm_no_lines', role: 'user', content: '无lines', ts: 101 },
  ])] }, DEFAULT_SESSION_SETTINGS, DEFAULT_GLOBAL);
  const [validMsg, noLinesMsg] = normalized.sessions[0].messages;
  assert.equal(validMsg.lines.length, 3);
  assert.equal(validMsg.lines[0].index, 0);
  assert.equal(validMsg.lines[0].audio.status, 'ready');
  assert.equal(validMsg.lines[1].index, 2);
  assert.deepEqual(validMsg.lines[1].act, {});
  assert.equal(validMsg.lines[2].index, 3);
  assert.equal(validMsg.lines[2].audio.status, 'skipped');
  assert.equal(noLinesMsg.lines, undefined);
});

test('Persistence: portableSnapshot removes cache URLs and sets audio to skipped', () => {
  const portable = portableSnapshot({ sessions: [snapshotSession('s_port', '导出', [{ id: 'm_port', role: 'assistant',
    content: '导出内容', ts: 100,
    lines: [readyLine({ zh: '导出行', ja: 'エクスポート', emotion: 'happy', act: { motion: 'nod' }, audioUrl: '/cached/file.wav' })] }])] });
  const [line] = portable.sessions[0].messages[0].lines;
  assert.equal(line.index, 0);
  assert.equal(line.zh, '导出行');
  assert.deepEqual(line.act, { motion: 'nod' });
  assert.deepEqual(line.audio, { status: 'skipped', chunks: [] });
  assert.ok(!JSON.stringify(portable).includes('/cached/file.wav'));
});

test('Persistence: mapBackendMessage with and without lines', () => {
  const msgWith = mapBackendMessage({ id: 42, role: 'assistant', content_chinese: '后端中文', content_japanese: '日本語',
    audio_url: '/audio/total.wav', created_at: '2026-10-19 12:00:00',
    lines: [{ index: 0, zh: '第一句', ja: 'ひとつめ', emotion: 'gentle', act: {} }] });
  assert.equal(msgWith.id, 'm_42');
  assert.ok(Array.isArray(msgWith.lines));
  assert.equal(msgWith.lines.length, 1);
  assert.equal(msgWith.lines[0].zh, '第一句');
  assert.equal(msgWith.lines[0].audio.status, 'skipped');
  const msgWithout = mapBackendMessage({ id: 43, role: 'assistant', content_chinese: '旧消息', created_at: '2026-10-19 12:00:00', lines: null });
  assert.equal(msgWithout.id, 'm_43');
  assert.equal(msgWithout.lines, undefined);
});

test('Persistence: normalizeSnapshot preserves unconfirmedSettingsVersion and portableSnapshot strips it', () => {
  const times = { createdAt: 1000, updatedAt: 2000 };
  const normalized = normalizeSnapshot({
    sessions: [
      snapshotSession('s_unconfirmed', '未确认设置会话', [{ id: 'm_1', role: 'user', content: '测试', ts: 1000 }],
        { ...times, unconfirmedSettingsVersion: 3 }),
      snapshotSession('s_confirmed', '已确认设置会话', [{ id: 'm_2', role: 'user', content: '测试', ts: 1000 }], times),
    ],
    activeId: 's_unconfirmed', global: {},
  }, {}, {});
  assert.equal(normalized.sessions[0].unconfirmedSettingsVersion, 3);
  assert.equal(normalized.sessions[1].unconfirmedSettingsVersion, undefined);
  const portable = portableSnapshot(normalized);
  assert.equal(portable.sessions[0].unconfirmedSettingsVersion, undefined);
  assert.equal(portable.sessions[1].unconfirmedSettingsVersion, undefined);
});
