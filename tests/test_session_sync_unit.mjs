import assert from 'node:assert/strict';
import test from 'node:test';
import {
  adoptImportedIds,
  countPersistedLocalMessages,
  extractServerId,
  hasPersistedServerState,
  hasServerChatMessages,
  isImportableHistoryMessage,
  isLocalStarterGreeting,
  isManagedEngineUrl,
  isUnpersistedLocalReply,
  mapBackendMessage,
  markInterruptedPrompt,
  mergeServerHistory,
  olderMessagesToKeep,
  retainLocalOnlyMessages,
  sessionFromBackend,
} from '../frontend/src/session_sync.js';
import { GREETING, LEGACY_GREETINGS } from '../frontend/src/store.js';

test('mapBackendMessage maps fields, optional lines, and serverMessageId boundaries', () => {
  const withAudioAndLines = mapBackendMessage({
    id: 42,
    role: 'assistant',
    content_chinese: '你好',
    content_japanese: 'こんにちは',
    audio_url: '/audio/42.wav',
    created_at: 1700000000,
    lines: [{ chinese: '你好', japanese: 'こんにちは' }],
  });
  assert.equal(withAudioAndLines.id, 'm_42');
  assert.equal(withAudioAndLines.serverMessageId, 42);
  assert.equal(withAudioAndLines.role, 'assistant');
  assert.equal(withAudioAndLines.content, '你好');
  assert.equal(withAudioAndLines.japanese, 'こんにちは');
  assert.deepEqual(withAudioAndLines.audioUrls, ['/audio/42.wav']);
  assert.equal(Array.isArray(withAudioAndLines.lines), true);

  const nonPositiveId = mapBackendMessage({
    id: 0,
    role: 'user',
    content_chinese: 'hi',
  });
  assert.equal(nonPositiveId.id, 'm_0');
  assert.equal('serverMessageId' in nonPositiveId, false);
  assert.equal(nonPositiveId.japanese, '');
  assert.deepEqual(nonPositiveId.audioUrls, []);
  assert.equal('lines' in nonPositiveId, false);
});

test('extractServerId handles serverMessageId, m_<id>, and invalid inputs', () => {
  assert.equal(extractServerId(null), null);
  assert.equal(extractServerId(undefined), null);
  assert.equal(extractServerId({ serverMessageId: 12 }), 12);
  assert.equal(extractServerId({ serverMessageId: 0, id: 'm_9' }), 9);
  assert.equal(extractServerId({ serverMessageId: -1, id: 'm_0' }), null);
  assert.equal(extractServerId({ id: 'm_abc' }), null);
  assert.equal(extractServerId({ id: 'local_123' }), null);
  assert.equal(extractServerId({ id: 123 }), null);
});

test('isLocalStarterGreeting and hasServerChatMessages handle greeting and counts', () => {
  const starter = { noVoice: true, role: 'assistant', content: GREETING, id: 'local_1' };
  assert.equal(isLocalStarterGreeting(starter), true);
  assert.equal(isLocalStarterGreeting({ ...starter, serverMessageId: 5 }), false);
  assert.equal(isLocalStarterGreeting({ ...starter, noVoice: false }), false);
  assert.equal(isLocalStarterGreeting({ ...starter, role: 'user' }), false);

  if (LEGACY_GREETINGS.length > 0) {
    assert.equal(
      isLocalStarterGreeting({ noVoice: true, role: 'assistant', content: LEGACY_GREETINGS[0], id: 'local_2' }),
      true,
    );
  }

  assert.equal(hasServerChatMessages(null), false);
  assert.equal(hasServerChatMessages({ message_count: 0 }), false);
  assert.equal(hasServerChatMessages({ message_count: 1, last_message: GREETING }), false);
  assert.equal(hasServerChatMessages({ message_count: 1, last_message: 'hello' }), true);
  assert.equal(hasServerChatMessages({ message_count: 2, last_message: GREETING }), true);
});

test('sessionFromBackend applies defaults and clears systemPrompt', () => {
  const s = sessionFromBackend({
    id: 's1',
    title: '',
    created_at: 1000,
    updated_at: 2000,
    message_count: 1,
    last_message: GREETING,
    voice_profile_id: 'vp_1',
    settings: { systemPrompt: 'secret', temperature: 0.7 },
  });
  assert.equal(s.id, 's1');
  assert.equal(s.title, '新对话');
  assert.equal(s.hasServerMessages, false);
  assert.equal(s.settings.systemPrompt, '');
});

test('isManagedEngineUrl validates loopback plain http without subpath', () => {
  assert.equal(isManagedEngineUrl('http://localhost:9880'), true);
  assert.equal(isManagedEngineUrl('http://127.0.0.1:9880/'), true);
  assert.equal(isManagedEngineUrl('http://[::1]:9880'), true);
  assert.equal(isManagedEngineUrl('https://localhost:9880'), false);
  assert.equal(isManagedEngineUrl('http://localhost:9880/api'), false);
  assert.equal(isManagedEngineUrl('http://192.168.1.10:9880'), false);
  assert.equal(isManagedEngineUrl('not a url'), false);
  assert.equal(isManagedEngineUrl(null), false);
});

test('retainLocalOnlyMessages, isUnpersistedLocalReply, hasPersistedServerState, isImportableHistoryMessage', () => {
  const starter = { noVoice: true, role: 'assistant', content: GREETING, id: 'g1' };
  const failedLocal = { role: 'user', failed: { error: 'err' }, id: 'u1' };
  const failedServer = { role: 'user', failed: { error: 'err' }, id: 'm_3', serverMessageId: 3 };
  const unpersistedReply = { role: 'assistant', id: 'a1', serverUserMessageId: 10 };
  const conflictedReply = { role: 'assistant', id: 'a2', serverUserMessageId: 10, turnConflict: true };

  assert.deepEqual(retainLocalOnlyMessages([starter, failedLocal, failedServer, unpersistedReply]), [starter, failedLocal]);
  assert.equal(isUnpersistedLocalReply(unpersistedReply), true);
  assert.equal(isUnpersistedLocalReply(conflictedReply), false);
  assert.equal(isUnpersistedLocalReply(null), false);

  assert.equal(hasPersistedServerState({ hasServerMessages: false, messages: [starter, failedLocal] }), false);
  assert.equal(hasPersistedServerState({ hasServerMessages: false, messages: [unpersistedReply] }), true);
  assert.equal(hasPersistedServerState({ hasServerMessages: true, messages: [] }), true);

  assert.equal(isImportableHistoryMessage(starter), false);
  assert.equal(isImportableHistoryMessage(failedLocal), false);
  assert.equal(isImportableHistoryMessage(failedServer), true);
  assert.equal(isImportableHistoryMessage(null), false);
});

test('markInterruptedPrompt and countPersistedLocalMessages handle tail prompts', () => {
  const session = {
    messages: [
      { role: 'user', id: 'm_1', serverMessageId: 1, content: 'hi' },
      { role: 'user', id: 'u_tail', content: 'cut off' },
    ],
  };
  assert.equal(countPersistedLocalMessages(session.messages), 1);

  markInterruptedPrompt(session, 2);
  assert.equal(session.messages[1].failed, undefined);

  markInterruptedPrompt(session, '1');
  assert.equal(session.messages[1].failed, undefined);

  markInterruptedPrompt(session, 1);
  assert.equal(session.messages[1].failed?.code, 'cancelled');
  assert.equal(countPersistedLocalMessages(session.messages), 1);
});

test('mergeServerHistory pairs by id and content, preserves failed prompts, unpersisted replies, and server tail', () => {
  const audioStore = new Map([
    ['m_1', 'blob-1'],
    ['m_20', 'blob-tail'],
  ]);
  const local = [
    { id: 'm_1', serverMessageId: 1, role: 'user', content: 'q1', voiceKey: 'vk1', dur: 1.2 },
    { id: 'u_fail_early', role: 'user', content: 'early fail', failed: { error: 'net' } },
    { id: 'u_local', role: 'user', content: 'q2', voiceKey: 'vk2' },
    { id: 'a_local', role: 'assistant', content: 'unpersisted reply', serverUserMessageId: 10 },
    { id: 'u_tail', role: 'user', content: 'unsent tail' },
  ];
  const incoming = [
    { id: 'm_1', serverMessageId: 1, role: 'user', content: 'q1' },
    { id: 'm_10', serverMessageId: 10, role: 'user', content: 'q2' },
    { id: 'm_20', serverMessageId: 20, role: 'user', content: 'server tail' },
  ];

  let uidSeq = 0;
  const merged = mergeServerHistory(local, incoming, {
    audioStore,
    uid: (prefix) => `${prefix}_${++uidSeq}`,
  });

  // m_1 carried recording
  assert.equal(merged[0].voiceKey, 'vk1');
  assert.equal(merged[0].dur, 1.2);
  assert.equal(audioStore.get('m_1'), 'blob-1');

  // early failed prompt spliced before m_10
  assert.equal(merged[1].id, 'u_fail_early');

  // m_10 paired with u_local, followed by unpersisted assistant reply
  assert.equal(merged[2].id, 'm_10');
  assert.equal(merged[2].voiceKey, 'vk2');
  assert.equal(merged[3].id, 'a_local');

  // m_20 remains in merged[4] because local unsent tail u_tail was appended after it
  assert.equal(merged[4].id, 'm_20');
  assert.equal(merged[4].serverMessageId, 20);

  // local unsent tail appended at end and marked failed
  const tail = merged[5];
  assert.equal(tail.id, 'u_tail');
  assert.equal(tail.failed?.code, 'cancelled');

  // When incoming ends with a server user message and there is no newer local prompt,
  // mergeServerHistory strips serverMessageId and marks it failed.
  const tailOnlyStore = new Map([['m_30', 'blob-30']]);
  const tailOnly = mergeServerHistory([], [{ id: 'm_30', serverMessageId: 30, role: 'user', content: 'orphan' }], {
    audioStore: tailOnlyStore,
    uid: (prefix) => `${prefix}_99`,
  });
  assert.equal('serverMessageId' in tailOnly[0], false);
  assert.equal(tailOnly[0].serverQuestionId, 30);
  assert.equal(tailOnly[0].id, 'm_99');
  assert.equal(tailOnly[0].failed?.code, 'cancelled');
  assert.equal(tailOnlyStore.get('m_99'), 'blob-30');
});

test('olderMessagesToKeep and adoptImportedIds handle pagination and id migration', () => {
  const msgs = [
    { id: 'm_5', serverMessageId: 5 },
    { id: 'm_10', serverMessageId: 10 },
    { id: 'm_15', serverMessageId: 15 },
  ];
  assert.deepEqual(olderMessagesToKeep({ messages: msgs, oldestMessageId: 5 }, 10, false), []);
  assert.deepEqual(olderMessagesToKeep({ messages: msgs, oldestMessageId: 10 }, 10, true), []);
  assert.deepEqual(olderMessagesToKeep({ messages: msgs, oldestMessageId: 5 }, 12, true), []);
  assert.deepEqual(olderMessagesToKeep({ messages: msgs, oldestMessageId: 5 }, 10, true), [msgs[0]]);

  const saved = [
    { id: 'm_1', serverMessageId: 1, serverUserMessageId: 99, turnConflict: true },
    { id: 'local_2', serverMessageId: 2 },
  ];
  adoptImportedIds(saved, [101, 102]);
  assert.equal(saved[0].id, 'm_101');
  assert.equal(saved[0].serverMessageId, 101);
  assert.equal('serverUserMessageId' in saved[0], false);
  assert.equal('turnConflict' in saved[0], false);
  assert.equal(saved[1].id, 'local_2');
  assert.equal(saved[1].serverMessageId, 102);
});
