import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createLineAudioRecovery } from '../frontend/src/controllers/line_audio_recovery.js';
import { requestJson } from '../frontend/src/request.js';
import { createBacklog } from '../frontend/src/adv/backlog.js';
import { canReplayLine } from '../frontend/src/adv/replay.js';
import { normalizeLines } from '../frontend/src/session_data.js';
import { state, loadState, saveState } from '../frontend/src/store.js';
import { tick } from './helpers/chat_stream.mjs';
import { fakeDocument } from './helpers/adv_dom.mjs';

const deferred = () => { let resolve; const promise = new Promise(done => { resolve = done; }); return { promise, resolve }; };
const failedLine = (index = 0, zh = `原中文${index}`, ja = `日本語${index}。`) => ({
  index, zh, ja, emotion: 'neutral', act: {}, audio: { status: 'failed', chunks: [] },
});
const readyAudio = (line, audioUrl, sentence, extra = {}) => ({
  status: 'ready', generated_at: Date.now(), voice_profile_id: 7, voice_name: '当前角色',
  chunks: [{ index: 0, line, audio_url: audioUrl, sentence }], ...extra,
});
const click = (button) => button.onclick({ stopPropagation() {} });

function trackConflictRequest(calls, { onHistory, conflictMessage = '这句已有其他音频修复结果，未覆盖现有音频，请重新打开「对话记录」检查。' } = {}) {
  return async (url, options = {}) => {
    calls.push({ url, options });
    if (url === '/api/voice/regenerate-line') throw Object.assign(new Error(conflictMessage), { status: 409 });
    if (onHistory && url.startsWith('/api/chat/history')) return onHistory();
    throw new Error(`Unexpected request: ${url}`);
  };
}

// A nine-day-old reply with two failed lines (or, for legacy, one old whole-message reply) and a recover()
// whose request answers with a repair of lineIndex unless `request` is given.
function fixture(request, { legacy = false, saveResult = true, fetchHistory } = {}) {
  const old = Date.now() - 9 * 86400000;
  const message = legacy
    ? { id: 'm_legacy_42', serverMessageId: 42, role: 'assistant', content: '旧版中文', japanese: '旧版日本語。', ts: old, audioUrls: ['/audio/old.wav'] }
    : { id: 'm_local', serverMessageId: 42, role: 'assistant', content: '原中文', japanese: '全文日文', ts: old, lines: [failedLine(0), failedLine(1)] };
  const session = { id: legacy ? 'session_legacy' : 'session', settings: { voiceProfileId: 7 }, messages: [message] };
  let current = session, saves = 0, deleting = false;
  const calls = [];
  const line = legacy ? 0 : 1;
  const reply = { session_id: session.id, message_id: 42, line_index: line, voice_profile_id: 7, persisted: true,
    audio: legacy ? readyAudio(0, '/audio/repair_legacy.wav', '旧版日本語。') : readyAudio(1, '/audio/repair_unique.wav', '日本語1。') };
  const recover = createLineAudioRecovery({
    getSession: () => current, getVoiceProfiles: () => [{ id: 7, name: '当前角色' }],
    saveState: () => { saves++; return saveResult; }, isSessionDeleting: () => deleting, fetchHistory,
    request: async (...args) => {
      calls.push(args); const body = JSON.parse(args[1].body);
      return request ? request(reply, body, args[1].signal) : { ...structuredClone(reply), message_id: body.message_id, persisted: body.message_id !== null };
    } });
  return { recover, session, message, calls, reply, get saves() { return saves; },
    switchSession: () => { current = { ...session }; }, deleteSession: () => { deleting = true; } };
}
const legacyFixture = (request, options = {}) => fixture(request, { ...options, legacy: true });

test('one explicit repair posts only the selected line and keeps original timestamps and other lines', async () => {
  const f = fixture(); const original = structuredClone(f.message);
  const result = await f.recover({ messageId: f.message.id, lineIndex: 1 });
  assert.equal(f.calls.length, 1);
  const [url, options] = f.calls[0]; const body = JSON.parse(options.body);
  assert.equal(url, '/api/voice/regenerate-line'); assert.equal(options.method, 'POST');
  assert.equal(body.text, '日本語1。'); assert.equal(body.voice_profile_id, 7); assert.equal(body.message_id, 42);
  assert.equal(f.message.content, original.content); assert.equal(f.message.ts, original.ts);
  assert.deepEqual(f.message.lines[0], original.lines[0]);
  assert.deepEqual(f.message.lines[1].audio, result.audio); assert.equal(f.saves, 1);
  assert.equal(canReplayLine(f.message.lines[1], f.message, true), true, 'fresh audio on an old message stayed expired');
  assert.deepEqual(normalizeLines(f.message.lines)[1].audio, result.audio);
});

for (const action of ['session', 'profile', 'line', 'deletion', 'abort']) {
  test(`a late repair after ${action} does not change playback history`, async () => {
    const gate = deferred(); const f = fixture(() => gate.promise); const controller = new AbortController();
    const audio = structuredClone(f.message.lines[1].audio);
    const pending = f.recover({ messageId: f.message.id, lineIndex: 1, signal: controller.signal });
    ({
      session: () => f.switchSession(), profile: () => { f.session.settings.voiceProfileId = 9; },
      line: () => { f.message.lines[1].ja = '台词已变'; }, deletion: () => f.deleteSession(), abort: () => controller.abort(),
    })[action]();
    gate.resolve(f.reply); await assert.rejects(pending, { name: 'AbortError' });
    assert.equal(f.saves, 0); assert.deepEqual(f.message.lines[1].audio, audio); assert.equal(f.calls.length, 1);
  });
}

test('an unbound session does not silently use the globally available voice', async () => {
  const f = fixture(); f.session.settings.voiceProfileId = null;
  await assert.rejects(f.recover({ messageId: f.message.id, lineIndex: 1 }), /选择当前音色/);
  assert.equal(f.calls.length, 0);
});

test('an uncertain POST is never automatically repeated', async () => {
  const f = fixture(() => { throw Object.assign(new Error('timeout'), { code: 'REQUEST_TIMEOUT' }); });
  await assert.rejects(f.recover({ messageId: f.message.id, lineIndex: 1 }), /结果尚未确认.*原音频/);
  assert.equal(f.calls.length, 1); assert.equal(f.saves, 0);
});

test('a slow repair can finish beyond the old 60 second deadline', async () => {
  const realTimer = globalThis.setTimeout, realFetch = globalThis.fetch;
  const f = fixture(); let deadline, aborted = false, posts = 0;
  globalThis.setTimeout = (fn, ms, ...args) => { deadline = ms; return realTimer(fn, ms === 60000 ? 10 : ms, ...args); };
  globalThis.fetch = (_url, options) => new Promise((resolve, reject) => {
    posts++;
    options.signal.addEventListener('abort', () => { aborted = true; reject(new DOMException('aborted', 'AbortError')); });
    realTimer(() => resolve(new Response(JSON.stringify(f.reply), { headers: { 'Content-Type': 'application/json' } })), 40);
  });
  const recover = createLineAudioRecovery({ getSession: () => f.session, getVoiceProfiles: () => [{ id: 7 }],
    saveState: () => true, request: requestJson });
  try {
    await recover({ messageId: f.message.id, lineIndex: 1 });
    assert.equal(deadline, 600000);
    assert.equal(aborted, false);
    assert.equal(posts, 1);
    assert.equal(f.message.lines[1].audio.status, 'ready');
  } finally {
    globalThis.setTimeout = realTimer; globalThis.fetch = realFetch;
  }
});

test('a mismatched repair response preserves the old reference', async () => {
  const f = fixture(reply => ({ ...reply, voice_profile_id: 9 }));
  await assert.rejects(f.recover({ messageId: f.message.id, lineIndex: 1 }), /原音频记录已保留/);
  assert.equal(f.saves, 0); assert.equal(f.message.lines[1].audio.status, 'failed');
});

function openBacklog(root, getSession, recover, { character = { id: 7, name: '当前角色' }, onChooseVoice, playLine = async () => 'ended' } = {}) {
  return createBacklog(root, {
    getSession, getSettings: () => getSession().settings, getCharacter: () => character,
    getRecoveryVoice: () => getSession().settings.voiceProfileId ? character : null,
    regenerateLineAudio: recover, onChooseVoice, voiceEnabled: () => true, audio: { stopLine() {}, playLine },
  });
}

function backlogFixture(t, recover) {
  const f = fixture(), doc = fakeDocument(), root = doc.createElement('div'); doc.body.appendChild(root);
  const played = []; let chosen = 0;
  const log = openBacklog(root, () => f.session, recover || f.recover, {
    onChooseVoice: () => { chosen++; },
    playLine: async (_index, chunks) => { played.push(chunks); return 'ended'; },
  });
  t.after(() => log.destroy());
  return { ...f, log, root, doc, played, get chosen() { return chosen; } };
}

test('an unbound LOG line offers voice selection instead of guessing a voice', async t => {
  const f = backlogFixture(t); f.session.settings.voiceProfileId = null; f.log.renderAll();
  const button = f.log.element.querySelector('.adv-log-regenerate-btn');
  assert.ok(button); assert.equal(button.textContent, '选择音色');
  await click(button); assert.equal(f.chosen, 1);
});

test('a browser-only imported ID is not mistaken for a server message number', async () => {
  const f = fixture(); delete f.message.serverMessageId; f.message.id = 'm_42';
  await f.recover({ messageId: f.message.id, lineIndex: 1 });
  assert.equal(JSON.parse(f.calls[0][1].body).message_id, null);
});

test('a server-persisted LOG repair does not suggest exporting a chat backup when local save fails', async (t) => {
  const storage = new Map();
  const previousStorage = globalThis.localStorage;
  globalThis.localStorage = {
    getItem: key => (storage.has(key) ? storage.get(key) : null),
    setItem: (key, value) => { storage.set(key, String(value)); },
    removeItem: key => { storage.delete(key); },
  };
  const doc = fakeDocument();
  const root = doc.createElement('div');
  doc.body.appendChild(root);
  const logs = [];
  t.after(() => { for (const log of logs) log.destroy(); globalThis.localStorage = previousStorage; });

  const oneFailedLine = (zh, ja) => [{ index: 0, zh, ja, emotion: 'gentle', act: {}, audio: { status: 'failed', chunks: [] } }];
  const session = { id: 's_sync', title: '持久会话', createdAt: 1000, updatedAt: 1000, settings: { voiceProfileId: 1 },
    messages: [{ id: 'm_1', serverMessageId: 42, role: 'assistant', content: '你好', japanese: 'こんにちは', ts: Date.now(), lines: oneFailedLine('你好', 'こんにちは') }] };
  storage.set('gal2voice.chat.v1', JSON.stringify({ sessions: [session], activeId: session.id, global: { voiceMode: true } }));
  loadState();
  const loaded = state.sessions.find(item => item.id === session.id);
  // Another tab changed the stored record, so this tab can no longer save.
  const diverged = JSON.parse(storage.get('gal2voice.chat.v1'));
  diverged.global.voiceMode = false;
  storage.set('gal2voice.chat.v1', JSON.stringify(diverged));
  assert.equal(saveState(), false);

  const calls = [];
  const repairAndRead = async (target, saveFn) => {
    const recover = createLineAudioRecovery({
      getSession: () => target, getVoiceProfiles: () => [{ id: 1, name: '角色A' }], saveState: saveFn,
      request: async (url, options) => {
        const body = JSON.parse(options.body);
        calls.push({ url, body });
        return { session_id: body.session_id, message_id: body.message_id, line_index: body.line_index, voice_profile_id: body.voice_profile_id,
          persisted: body.message_id !== null,
          audio: { ...readyAudio(body.line_index, '/audio/repair_persisted01.wav', body.text), voice_profile_id: body.voice_profile_id, voice_name: '角色A' } };
      },
    });
    const log = openBacklog(root, () => target, recover, { character: { id: 1, name: '角色A' } });
    logs.push(log);
    await click(log.element.querySelector('.adv-log-regenerate-btn'));
    return log.element.querySelector('.adv-log-audio-status').textContent;
  };

  const persistedStatus = await repairAndRead(loaded, saveState);
  assert.equal(calls[0].url, '/api/voice/regenerate-line');
  assert.equal(calls[0].body.message_id, 42);
  assert.equal(loaded.messages[0].lines[0].audio.chunks[0].audio_url, '/audio/repair_persisted01.wav');
  assert.equal(storage.get('gal2voice.chat.v1').includes('/audio/repair_persisted01.wav'), false);
  assert.equal(persistedStatus, '语音已生成；浏览器记录未更新，点语音播放。');
  assert.doesNotMatch(persistedStatus, /备份|导出/);

  const browserOnly = { id: 's_browser', settings: { voiceProfileId: 1 },
    messages: [{ id: 'm_local', role: 'assistant', content: '仅浏览器', ts: Date.now(), lines: oneFailedLine('仅浏览器', 'ブラウザだけ') }] };
  const browserStatus = await repairAndRead(browserOnly, () => false);
  assert.equal(calls.at(-1).body.message_id, null);
  assert.equal(browserStatus, '语音已生成，但保存失败。请到「设置中心 → 备份与更新」导出聊天备份。');
});

function makeValidRemoteSnapshot(sessionId, lineIndex, text, { audioUrl = '/audio/repair_valid.wav', ...extra } = {}) {
  const message = { id: 42, role: 'assistant',
    lines: [failedLine(0), { index: lineIndex, zh: '原中文1', ja: text, emotion: 'neutral', act: {}, audio: readyAudio(lineIndex, audioUrl, text) }] };
  return { session_id: sessionId, messages: [message], ...extra };
}

function conflictBacklogFixture(t, { audioUrl, saveState, historyExtra = {} }) {
  const calls = [];
  const recover = createLineAudioRecovery({
    getSession: () => f.session, getVoiceProfiles: () => [{ id: 7, name: '当前角色' }], saveState: () => saveState(f),
    request: trackConflictRequest(calls, {
      onHistory: () => makeValidRemoteSnapshot(f.session.id, 1, '日本語1。', { audioUrl, count: 1, ...historyExtra }),
    }),
  });
  const f = backlogFixture(t, recover);
  f.savesCount = 0;
  const entry = f.log.element.querySelectorAll('.adv-log-entry')[1];
  return { f, calls, recover, regenBtn: entry.querySelector('.adv-log-regenerate-btn'),
    replayBtn: entry.querySelector('.adv-log-replay-btn'), statusSpan: entry.querySelector('.adv-log-audio-status') };
}

// After a 409 the line shows the other tab's audio, playable at once.
async function assertRemoteRepair({ f, regenBtn, replayBtn, statusSpan }, status, audioUrl) {
  await click(regenBtn);
  assert.equal(f.message.lines[1].audio.status, 'ready');
  assert.equal(f.message.lines[1].audio.chunks[0].audio_url, audioUrl);
  assert.equal(statusSpan.textContent, status);
  assert.equal(replayBtn.disabled, false);
  assert.equal(regenBtn.textContent, '重念');
  await click(replayBtn);
  assert.equal(f.played.length, 1);
  assert.equal(f.played[0][0].audio_url, audioUrl);
}

test('when another tab already repaired a line, receiving 409 fetches the latest audio and updates LOG without asking to reopen', async (t) => {
  const ctx = conflictBacklogFixture(t, {
    audioUrl: '/audio/repair_tab1.wav', saveState: target => { target.savesCount++; return true; },
    historyExtra: { has_more: false, oldest_id: 42 },
  });
  const { f, calls, recover } = ctx;
  assert.equal(ctx.replayBtn.disabled, true);
  await assertRemoteRepair(ctx, '这一句已在另一网页修好，已更新', '/audio/repair_tab1.wav');
  assert.deepEqual(calls.map(c => c.url), ['/api/voice/regenerate-line', '/api/chat/history?session_id=session&limit=1&before_id=43']);

  // Reopening LOG does not ask for the repair again.
  f.log.destroy();
  const log2 = openBacklog(f.root, () => f.session, recover, { playLine: async (_index, chunks) => { f.played.push(chunks); return 'ended'; } });
  t.after(() => log2.destroy());
  const entry2 = log2.element.querySelectorAll('.adv-log-entry')[1];
  assert.equal(entry2.querySelector('.adv-log-replay-btn').disabled, false);
  assert.equal(entry2.querySelector('.adv-log-regenerate-btn').textContent, '重念');
  assert.equal(calls.length, 2, 'no extra synthesis requests after reopening');
});

test('when remote repair succeeds but saveState returns false, surfaces local cache failure while allowing playback', async (t) => {
  const ctx = conflictBacklogFixture(t, { audioUrl: '/audio/repair_tab_unsaved.wav', saveState: () => false });
  await assertRemoteRepair(ctx, '这一句已在另一网页修好；本地缓存未更新', '/audio/repair_tab_unsaved.wav');
});

function setupConflictCase({ sessionId, message, voiceProfiles = [{ id: 7, name: '当前角色' }], saveState = () => true, isSessionDeleting, conflictMessage, onHistory }) {
  const calls = [];
  const session = { id: sessionId, settings: { voiceProfileId: 7 }, messages: [message] };
  let currentSession = session;
  const recover = createLineAudioRecovery({
    getSession: () => currentSession, getVoiceProfiles: () => voiceProfiles, saveState, isSessionDeleting,
    request: trackConflictRequest(calls, { conflictMessage, onHistory: onHistory ? () => onHistory(session) : undefined }),
  });
  return { session, calls, recover, switchSession: next => { currentSession = next; } };
}

const remoteLine = base => base.messages[0].lines[1];
const invalidRemoteCases = [
  ['history fetch network error', () => { throw new Error('网络连接中断'); }],
  ['missing session echo', base => { delete base.session_id; }],
  ['mismatched session_id', base => { base.session_id = 'other_session'; }],
  ['history returns no messages', base => { base.messages = []; }],
  ['wrong message id', base => { base.messages[0].id = 99; }],
  ['conflicting id and serverMessageId', base => { base.messages[0].id = 99; base.messages[0].serverMessageId = 42; }],
  ['wrong message role', base => { base.messages[0].role = 'user'; }],
  ['requested line missing', base => { base.messages[0].lines = [base.messages[0].lines[0]]; }],
  ['remote line text changed', base => { remoteLine(base).ja = '台词已变化。'; }],
  ['remote audio status not ready', base => { remoteLine(base).audio.status = 'failed'; }],
  ['remote voice profile id mismatch', base => { remoteLine(base).audio.voice_profile_id = 999; }],
  ['remote audio chunks empty', base => { remoteLine(base).audio.chunks = []; }],
  ['duplicate repair chunk', base => { remoteLine(base).audio.chunks.push({ ...remoteLine(base).audio.chunks[0], index: 1 }); }],
  ['remote chunk audio_url does not start with repair prefix', base => { remoteLine(base).audio.chunks[0].audio_url = '/audio/stream_0.wav'; }],
  ['missing generated_at timestamp', base => { delete remoteLine(base).audio.generated_at; }],
];

for (const [name, mutate] of invalidRemoteCases) {
  test(`409 when ${name} preserves original error and keeps old audio`, async () => {
    let saves = 0;
    const message = { id: 'm_local_inv', serverMessageId: 42, role: 'assistant', content: '原中文', japanese: '全文日文',
      ts: Date.now() - 3600000, lines: [failedLine(0), failedLine(1)] };
    const { calls, recover } = setupConflictCase({
      sessionId: 'session_inv', message, saveState: () => { saves++; return true; },
      onHistory: session => { const base = makeValidRemoteSnapshot(session.id, 1, '日本語1。'); mutate(base); return base; },
    });
    await assert.rejects(recover({ messageId: message.id, lineIndex: 1 }), /这句已有其他音频修复结果/);
    assert.equal(message.lines[1].audio.status, 'failed');
    assert.equal(saves, 0);
    assert.equal(calls.filter(c => c.url === '/api/voice/regenerate-line').length, 1, 'never retry synthesis');
  });
}

test('409 on an unpersisted local line does not make a history GET and surfaces original 409 error', async () => {
  const message = { id: 'm_local_unpersisted', role: 'assistant', content: '本地未保存', ts: Date.now(), lines: [failedLine(0, '本地', 'ローカル')] };
  const { calls, recover } = setupConflictCase({ sessionId: 'session_unpersisted', message, conflictMessage: '单句冲突' });
  await assert.rejects(recover({ messageId: message.id, lineIndex: 0 }), /单句冲突/);
  assert.deepEqual(calls.map(c => c.url), ['/api/voice/regenerate-line']);
});

for (const change of ['abort', 'session', 'profile', 'line', 'deletion', 'turnConflict', 'serverMessageId', 'serverUserMessageId']) {
  test(`409 when ${change} occurs during history GET throws AbortError and discards remote repair`, async () => {
    let saves = 0;
    let deleting = false;
    const controller = new AbortController();
    const gate = deferred();
    const message = { id: 'm_local_late', serverMessageId: 42, serverUserMessageId: 10, role: 'assistant', content: '原中文',
      japanese: '全文日文', ts: Date.now() - 3600000, lines: [failedLine(0, '原中文', '日本語。')] };
    const { session, recover, switchSession } = setupConflictCase({
      sessionId: 'session_late', message, voiceProfiles: [{ id: 7, name: '当前角色' }, { id: 9, name: '新角色' }],
      saveState: () => { saves++; return true; }, isSessionDeleting: () => deleting, onHistory: () => gate.promise,
    });
    const pending = recover({ messageId: message.id, lineIndex: 0, signal: controller.signal });
    await tick();
    ({
      abort: () => controller.abort(), session: () => switchSession({ ...session, id: 'session_switched' }),
      profile: () => { session.settings.voiceProfileId = 9; }, line: () => { message.lines[0].ja = '台词已变化'; },
      deletion: () => { deleting = true; }, turnConflict: () => { message.turnConflict = true; },
      serverMessageId: () => { message.serverMessageId = 99; }, serverUserMessageId: () => { message.serverUserMessageId = 88; },
    })[change]();
    const { voice_name: _unused, ...audio } = readyAudio(0, '/audio/repair_late.wav', '日本語。');
    gate.resolve({ session_id: 'session_late', count: 1, messages: [{ id: 42, role: 'assistant', lines: [{ index: 0, ja: '日本語。', audio }] }] });
    await assert.rejects(pending, { name: 'AbortError' });
    assert.equal(saves, 0);
    assert.equal(message.lines[0].audio.status, 'failed');
  });
}

test('legacy reply explicit repair installs canonical line 0, flattens audio, saves state and keeps original timestamps', async () => {
  const f = legacyFixture();
  const originalTs = f.message.ts;
  const result = await f.recover({ messageId: f.message.id, lineIndex: 0 });
  assert.equal(f.calls.length, 1);
  const [url, options] = f.calls[0];
  const body = JSON.parse(options.body);
  assert.equal(url, '/api/voice/regenerate-line');
  assert.equal(body.line_index, 0);
  assert.equal(body.text, '旧版日本語。');
  assert.equal(body.message_id, 42);
  assert.equal(body.voice_profile_id, 7);
  assert.equal(f.message.ts, originalTs);
  assert.equal(f.message.content, '旧版中文');
  assert.equal(f.message.japanese, '旧版日本語。');
  assert.equal(Array.isArray(f.message.lines), true);
  assert.equal(f.message.lines.length, 1);
  assert.equal(f.message.lines[0].index, 0);
  assert.equal(f.message.lines[0].zh, '旧版中文');
  assert.equal(f.message.lines[0].ja, '旧版日本語。');
  assert.deepEqual(f.message.lines[0].audio, result.audio);
  assert.equal(f.message.audioUrls[0], '/audio/repair_legacy.wav');
  assert.equal(canReplayLine(f.message.lines[0], f.message, true), true);
  assert.equal(f.saves, 1);
});

for (const change of ['session', 'profile', 'late_lines', 'content', 'japanese', 'audio', 'deletion', 'abort', 'turnConflict', 'serverMessageId', 'serverUserMessageId']) {
  test(`legacy repair after ${change} discards late result and leaves lines undefined`, async () => {
    const gate = deferred();
    const controller = new AbortController();
    const f = legacyFixture(() => gate.promise);
    const pending = f.recover({ messageId: f.message.id, lineIndex: 0, signal: controller.signal });
    await tick();
    const m = f.message;
    ({
      abort: () => controller.abort(), session: () => f.switchSession(), profile: () => { f.session.settings.voiceProfileId = 99; },
      late_lines: () => { m.lines = [{ index: 0, zh: '并发写入', ja: '遅い。', emotion: 'neutral', act: {}, audio: { status: 'ready', chunks: [] } }]; },
      content: () => { m.content = '新中文内容'; }, japanese: () => { m.japanese = '新日本語台詞。'; },
      audio: () => { m.audioUrls = ['/audio/concurrent.wav']; }, deletion: () => f.deleteSession(),
      turnConflict: () => { m.turnConflict = true; }, serverMessageId: () => { m.serverMessageId = 999; },
      serverUserMessageId: () => { m.serverUserMessageId = 888; },
    })[change]();
    gate.resolve(f.reply);
    await assert.rejects(pending, { name: 'AbortError' });
    assert.equal(f.saves, 0);
    if (change !== 'late_lines') assert.equal(f.message.lines, undefined);
  });
}

test('legacy repair validates preconditions: wrong index, empty japanese, overlong japanese, explicit empty lines', async () => {
  const f = legacyFixture();
  // A legacy reply only has line 0; an explicit empty lines array is not treated as legacy.
  for (const [japanese, lines, lineIndex, error] of [
    ['旧版日本語。', undefined, 1, /这句缺少日文台词/],
    ['   ', undefined, 0, /这句缺少日文台词/],
    ['あ'.repeat(2001), undefined, 0, /这句台词过长/],
    ['日本語。', [], 0, /这句缺少日文台词/],
  ]) {
    f.message.japanese = japanese;
    if (lines) f.message.lines = lines;
    await assert.rejects(f.recover({ messageId: f.message.id, lineIndex }), error);
  }
});

const throwHttp409 = () => { throw Object.assign(new Error('HTTP 409'), { status: 409 }); };

test('when another tab already repaired legacy line, receiving 409 fetches remote line 0 and updates local message', async () => {
  const remoteAudio = readyAudio(0, '/audio/repair_remote_legacy.wav', '旧版日本語。');
  const historyResponse = { session_id: 'session_legacy', count: 1, messages: [{ id: 42, role: 'assistant', content: '旧版中文', japanese: '旧版日本語。',
    lines: [{ index: 0, zh: '旧版中文', ja: '旧版日本語。', emotion: 'neutral', act: {}, audio: remoteAudio }] }] };
  const f = legacyFixture(throwHttp409, { fetchHistory: async () => historyResponse });
  const result = await f.recover({ messageId: f.message.id, lineIndex: 0 });
  assert.equal(result.remoteUpdated, true);
  assert.equal(result.persisted, true);
  assert.equal(f.message.lines.length, 1);
  assert.equal(f.message.lines[0].audio.chunks[0].audio_url, '/audio/repair_remote_legacy.wav');
  assert.equal(f.message.audioUrls[0], '/audio/repair_remote_legacy.wav');
  assert.equal(f.saves, 1);
});

test('legacy repair 409 history fetch abort or failure preserves original error and keeps lines undefined', async () => {
  const f = legacyFixture(throwHttp409, { fetchHistory: async () => { throw new Error('网络异常'); } });
  await assert.rejects(f.recover({ messageId: f.message.id, lineIndex: 0 }), /HTTP 409/);
  assert.equal(f.message.lines, undefined);
  assert.equal(f.saves, 0);
});

test('legacy repair saveState failure surfaces saved: false while installing canonical line', async () => {
  const f = legacyFixture(null, { saveResult: false });
  const result = await f.recover({ messageId: f.message.id, lineIndex: 0 });
  assert.equal(result.saved, false);
  assert.equal(result.persisted, true);
  assert.equal(f.message.lines.length, 1);
  assert.equal(f.message.lines[0].audio.status, 'ready');
});

test('line recovery omits options in adaptive voice mode and transmits fixed sliders in manual mode', async () => {
  const f = fixture();
  const settings = f.session.settings;
  // Adaptive (explicit or by default) sends no fixed options; manual mode sends the sliders.
  for (const [apply, adaptive, options] of [
    [() => { settings.aiAdaptiveVoice = true; }, true, undefined],
    [() => { delete settings.aiAdaptiveVoice; }, true, undefined],
    [() => Object.assign(settings, { aiAdaptiveVoice: false, ttsSpeed: 1.25, ttsTemperature: 0.85, ttsTopK: 22, ttsTopP: 0.92 }), false,
      { speed_factor: 1.25, temperature: 0.85, top_k: 22, top_p: 0.92 }],
  ]) {
    apply();
    f.calls.length = 0;
    await f.recover({ messageId: f.message.id, lineIndex: 1 });
    assert.equal(f.calls.length, 1);
    const [url, req] = f.calls[0];
    const body = JSON.parse(req.body);
    assert.equal(url, '/api/voice/regenerate-line');
    assert.equal(body.ai_adaptive_voice, adaptive);
    if (options) assert.deepEqual(body.options, options);
    else assert.equal('options' in body, false);
  }
});


test('a reply the server never saved (app closed mid-voice) is repaired in this browser from the LOG', async t => {
  const doc = fakeDocument(), root = doc.createElement('div'); doc.body.appendChild(root);
  const message = { id: 'm_kept', role: 'assistant', content: '你好呀', japanese: 'こんにちは。', ts: Date.now(),
    serverUserMessageId: 5,
    lines: [{ index: 0, zh: '你好呀', ja: 'こんにちは。', emotion: 'neutral', act: {}, audio: { status: 'failed', chunks: [] } }] };
  const session = { id: 's_killed', settings: { voiceProfileId: 7 }, messages: [message] };
  const calls = [];
  const request = async (url, options = {}) => {
    calls.push({ url, body: options.body ? JSON.parse(options.body) : null });
    // The restarted server holds the question and no reply, and runs no turn for the session.
    if (url.startsWith('/api/chat/turn-reply')) return { session_id: 's_killed', user_message_id: 5, status: 'unanswered' };
    const body = calls.at(-1).body;
    return { session_id: body.session_id, message_id: body.message_id, line_index: body.line_index, voice_profile_id: 7,
      persisted: body.message_id !== null,
      audio: { status: 'ready', generated_at: Date.now(), voice_profile_id: 7, voice_name: '当前角色',
        chunks: [{ index: 0, line: 0, audio_url: '/audio/repair_kept.wav', sentence: body.text }] } };
  };
  const recover = createLineAudioRecovery({ getSession: () => session, getVoiceProfiles: () => [{ id: 7, name: '当前角色' }],
    saveState: () => true, request });
  let result;
  const log = openBacklog(root, () => session, async args => (result = await recover(args)));
  t.after(() => log.destroy());
  await log.element.querySelector('.adv-log-regenerate-btn').onclick({ stopPropagation() {} });
  assert.deepEqual(calls.map(call => call.url.split('?')[0]), ['/api/chat/turn-reply', '/api/voice/regenerate-line']);
  assert.equal(calls[1].body.message_id, null);
  assert.equal(result?.persisted, false);
  assert.equal(message.serverMessageId, undefined);
  assert.equal(message.lines[0].audio.chunks[0].audio_url, '/audio/repair_kept.wav');
  assert.equal(log.element.querySelector('.adv-log-audio-status').textContent, '语音已生成，修复记录保存在本浏览器；点语音播放。');
});
