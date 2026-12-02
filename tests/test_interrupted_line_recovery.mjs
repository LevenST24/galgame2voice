import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createLineAudioRecovery } from '../frontend/src/controllers/line_audio_recovery.js';
import { tick } from './helpers/chat_stream.mjs';
import { conversationHarness } from './helpers/js_a_cases.mjs';
import { portableSnapshot } from '../frontend/src/session_data.js';

function setupInterruptedTurn() {
  const harness = conversationHarness();
  harness.session.settings.voiceProfileId = 7;
  return harness;
}

const makeRepairReply = (body, audioUrl, { persisted = body.message_id !== null } = {}) => ({
  session_id: body.session_id, message_id: body.message_id, line_index: body.line_index,
  voice_profile_id: body.voice_profile_id, persisted,
  audio: { status: 'ready', generated_at: Date.now(), voice_profile_id: 7, voice_name: '当前角色',
    chunks: [{ index: 0, line: 0, audio_url: audioUrl, sentence: body.text }] },
});

const setupRecovery = (session, request) => createLineAudioRecovery({
  getSession: () => session, getVoiceProfiles: () => [{ id: 7, name: '当前角色' }], saveState: () => true, request,
});

// Sends a prompt, lets the server announce the turn and one line, then stops; optionally ends the stream first.
async function runTurn({ conversation, stream, session }, { prompt, userMessageId, zh, ja, reqIndex = 0, end }) {
  conversation.send(prompt);
  await tick();
  const req = stream.requests[reqIndex];
  await req.event('turn_started', { session_id: session.id, user_message_id: userMessageId });
  await req.event('line', { index: 0, zh, ja, emotion: 'neutral' });
  if (end) await req.onEnd(zh, end); else conversation.stop();
  for (let i = 0; i < 10 && conversation.busy; i++) await tick();
}

const makeFailedLineSession = (id, messageId, zh, ja, extraMessage = {}) => ({
  id, settings: { voiceProfileId: 7 },
  messages: [{ id: messageId, role: 'assistant', content: zh, japanese: ja, ...extraMessage,
    lines: [{ index: 0, zh, ja, emotion: 'neutral', audio: { status: 'failed', chunks: [] } }] }],
});

// A request that records every call and answers each POST with a repair reply.
function recordingPost(calls, audioUrl, options) {
  return async (url, init) => { calls.push({ url, options: init }); return makeRepairReply(JSON.parse(init.body), audioUrl, options); };
}

test('two consecutive turns with identical lines distinguish IDs by serverUserMessageId without text guessing', async () => {
  const h = setupInterruptedTurn();
  const assistants = () => h.session.messages.filter(m => m.role === 'assistant');
  const turn = { prompt: '相同的用户输入', zh: '相同台词', ja: '同じセリフ。' };
  await runTurn(h, { ...turn, userMessageId: 111, reqIndex: 0 });
  const msg1 = assistants()[0];
  assert.equal(msg1.serverUserMessageId, 111);
  await runTurn(h, { ...turn, userMessageId: 222, reqIndex: 1 });
  const msg2 = assistants()[1];
  assert.equal(msg2.serverUserMessageId, 222);

  const getQueries = [];
  const recover = setupRecovery(h.session, async (url, options) => {
    if (options.method === 'GET') {
      const uid = Number(new URL(url, 'http://127.0.0.1').searchParams.get('user_message_id'));
      getQueries.push(uid);
      return { status: 'ready', session_id: h.session.id, user_message_id: uid, message_id: uid === 111 ? 333 : 444 };
    }
    const body = JSON.parse(options.body);
    return makeRepairReply(body, `/audio/repair_${body.message_id}.wav`);
  });
  await recover({ messageId: msg1.id, lineIndex: 0 });
  await recover({ messageId: msg2.id, lineIndex: 0 });
  assert.deepEqual(getQueries, [111, 222]);
  assert.equal(msg1.serverMessageId, 333);
  assert.equal(msg2.serverMessageId, 444);
});

for (const [name, makeSession, expectedId] of [
  ['normal done reply with assistant ID does not perform GET lookup', async () => {
    const h = setupInterruptedTurn();
    await runTurn(h, { prompt: '正常对话', userMessageId: 801, zh: '正文', ja: '本文。',
      end: { message_id: 999, japanese: '本文。', lines: [{ index: 0, zh: '正文', ja: '本文。', emotion: 'neutral' }] } });
    const assistantMsg = h.session.messages.find(m => m.role === 'assistant');
    assert.equal(assistantMsg.serverMessageId, 999);
    return [h.session, assistantMsg.id, '/audio/repair_done.wav', {}];
  }, 999],
  ['browser-only imported message without server IDs preserves null POST without GET', async () => [
    makeFailedLineSession('s_browser_only', 'm_imported_1', '导入消息', 'インポート。'), 'm_imported_1',
    '/audio/repair_local.wav', { persisted: false }], null],
]) {
  test(name, async () => {
    const [session, messageId, audioUrl, replyOptions] = await makeSession();
    const calls = [];
    await setupRecovery(session, recordingPost(calls, audioUrl, replyOptions))({ messageId, lineIndex: 0 });
    assert.equal(calls.length, 1);
    assert.equal(calls[0].options.method, 'POST');
    assert.equal(JSON.parse(calls[0].options.body).message_id, expectedId);
  });
}

test('portableSnapshot strictly strips serverUserMessageId and serverMessageId', () => {
  const portable = portableSnapshot({
    sessions: [{ id: 's_test', title: '测试备份', createdAt: 1000, updatedAt: 1000, settings: {},
      messages: [{ id: 'm_1', role: 'assistant', content: '内容', japanese: '内容。', serverMessageId: 12345,
        serverUserMessageId: 67890, turnConflict: true, lines: [{ index: 0, zh: '内容', ja: '内容。', emotion: 'neutral' }] }] }],
    activeId: 's_test', global: {},
  });
  const exportedMsg = portable.sessions[0].messages[0];
  assert.equal(exportedMsg.serverMessageId, undefined);
  assert.equal(exportedMsg.serverUserMessageId, undefined);
  assert.equal(exportedMsg.turnConflict, undefined);
});

test('GET timeout does not produce a null POST and rejects with actionable error', async () => {
  const session = makeFailedLineSession('s_timeout_test', 'm_timeout', '超时测试', 'タイムアウト。', { serverUserMessageId: 999 });
  const postCalls = [];
  const recover = setupRecovery(session, async (url, options) => {
    if (options.method === 'GET') throw Object.assign(new Error('request timeout'), { code: 'REQUEST_TIMEOUT' });
    postCalls.push({ url, options });
    throw new Error('POST should never be called when GET times out');
  });
  await assert.rejects(recover({ messageId: 'm_timeout', lineIndex: 0 }), /超时.*重试/);
  assert.equal(postCalls.length, 0);
});

test('modifying serverUserMessageId during in-flight GET aborts recovery without ID writeback or POST', async () => {
  const session = makeFailedLineSession('s_mutate_test', 'm_mutate', '变更测试', '変更。', { serverUserMessageId: 101 });
  const message = session.messages[0];
  let resolveGet;
  const getPromise = new Promise(resolve => { resolveGet = resolve; });
  const networkCalls = [];
  const recover = setupRecovery(session, async (url, options) => {
    networkCalls.push({ url, options });
    return options.method === 'GET' ? getPromise : { session_id: session.id, message_id: 202, persisted: true };
  });
  const recoveryPromise = recover({ messageId: message.id, lineIndex: 0 });
  await tick();
  assert.equal(networkCalls.length, 1);
  assert.equal(networkCalls[0].options.method, 'GET');
  // While the GET waits the turn key changes from 101 to 102; the late ready answer still echoes 101.
  message.serverUserMessageId = 102;
  resolveGet({ status: 'ready', session_id: session.id, user_message_id: 101, message_id: 202 });
  await assert.rejects(recoveryPromise, { name: 'AbortError' });
  assert.equal(message.serverMessageId, undefined);
  assert.equal(networkCalls.length, 1);
});
