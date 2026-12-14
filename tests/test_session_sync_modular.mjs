import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import { mapBackendMessage as mapFromMain } from '../frontend/src/main.js';
import {
  mapBackendMessage,
  extractServerId,
  isLocalStarterGreeting,
  hasServerChatMessages,
  isManagedEngineUrl,
  retainLocalOnlyMessages,
  isUnpersistedLocalReply,
  hasPersistedServerState,
  isImportableHistoryMessage,
  markInterruptedPrompt,
  countPersistedLocalMessages,
  mergeServerHistory,
  olderMessagesToKeep,
  adoptImportedIds,
  sessionFromBackend,
} from '../frontend/src/session_sync.js';
import { GREETING } from '../frontend/src/store.js';

test('main.js re-exports mapBackendMessage identically and stays modular under 1250 LOC', () => {
  assert.equal(mapFromMain, mapBackendMessage, 'main.js must re-export mapBackendMessage for backwards compatibility');
  const mainSource = fs.readFileSync(new URL('../frontend/src/main.js', import.meta.url), 'utf8');
  const totalLines = mainSource.replace(/\r?\n$/, '').split(/\r?\n/).length;
  const nonEmptyLines = mainSource.split(/\r?\n/).filter((line) => line.trim() !== '').length;
  assert.ok(totalLines < 1250, `expected frontend/src/main.js < 1250 total lines, got ${totalLines}`);
  assert.ok(nonEmptyLines < 1250, `expected frontend/src/main.js < 1250 non-empty lines, got ${nonEmptyLines}`);
});

test('session_sync pure helpers preserve message mapping, ID extraction, and URL detection', () => {
  const mapped = mapBackendMessage({
    id: 42,
    role: 'assistant',
    content_chinese: '你好',
    content_japanese: 'こんにちは',
    audio_url: '/audio/42.wav',
    created_at: '2026-12-14T10:00:00Z',
    lines: [{ index: 0, zh: '你好', ja: 'こんにちは', emotion: 'gentle' }],
  });
  assert.equal(mapped.id, 'm_42');
  assert.equal(mapped.serverMessageId, 42);
  assert.deepEqual(mapped.audioUrls, ['/audio/42.wav']);
  assert.equal(mapped.lines.length, 1);
  assert.equal(extractServerId(mapped), 42);
  assert.equal(extractServerId({ id: 'm_99' }), 99);
  assert.equal(extractServerId({ id: 'local_1' }), null);

  const starter = { id: 'local_g', role: 'assistant', content: GREETING, noVoice: true };
  assert.equal(isLocalStarterGreeting(starter), true);
  assert.equal(isImportableHistoryMessage(starter), false);
  assert.equal(hasServerChatMessages({ message_count: 1, last_message: GREETING }), false);
  assert.equal(hasServerChatMessages({ message_count: 1, last_message: '普通消息' }), true);

  assert.equal(isManagedEngineUrl('http://127.0.0.1:9880'), true);
  assert.equal(isManagedEngineUrl('http://localhost:9880/'), true);
  assert.equal(isManagedEngineUrl('http://[::1]:9880'), true);
  assert.equal(isManagedEngineUrl('https://127.0.0.1:9880'), false);
  assert.equal(isManagedEngineUrl('http://127.0.0.1:9880/proxy'), false);
  assert.equal(isManagedEngineUrl('http://192.168.1.5:9880'), false);
  assert.equal(isManagedEngineUrl('not a url'), false);
});

test('session_sync history reconciliation retains local failed prompts, recordings, and older pages', () => {
  const starter = { id: 'local_0', role: 'assistant', content: GREETING, noVoice: true };
  const failedUser = { id: 'local_f', role: 'user', content: '失败消息', failed: { error: 'timeout' } };
  const unpersistedReply = { id: 'local_r', role: 'assistant', content: '未落库回复', serverUserMessageId: 10 };
  const savedUser = { id: 'm_10', serverMessageId: 10, role: 'user', content: '问题', voiceKey: 'vk_10', dur: 2 };
  const list = [starter, failedUser, savedUser, unpersistedReply];

  assert.deepEqual(retainLocalOnlyMessages(list), [starter, failedUser]);
  assert.equal(isUnpersistedLocalReply(unpersistedReply), true);
  assert.equal(hasPersistedServerState({ messages: [unpersistedReply] }), true);
  assert.equal(isImportableHistoryMessage(failedUser), false);
  assert.equal(isImportableHistoryMessage(savedUser), true);
  assert.equal(countPersistedLocalMessages(list), 1);

  const audioStore = new Map([['m_10', 'blob://10']]);
  const incoming = [mapBackendMessage({ id: 10, role: 'user', content_chinese: '问题', created_at: '2026-12-14T10:00:00Z' })];
  const merged = mergeServerHistory(list, incoming, { audioStore, uid: (p) => `${p}_gen` });
  // Earlier failed prompt stays before server message 10; unpersisted reply attaches right after user 10; recording carried over.
  assert.equal(merged.length, 3);
  assert.equal(merged[0], failedUser);
  assert.equal(merged[1].voiceKey, 'vk_10');
  assert.equal(merged[1].dur, 2);
  assert.equal(merged[2], unpersistedReply);

  const session = {
    oldestMessageId: 5,
    messages: [
      { id: 'm_5', serverMessageId: 5, role: 'user', content: '更早' },
      { id: 'm_10', serverMessageId: 10, role: 'user', content: '重重叠' },
    ],
  };
  assert.deepEqual(olderMessagesToKeep(session, 10, true).map((m) => m.id), ['m_5']);
  assert.deepEqual(olderMessagesToKeep(session, 10, false), []);

  const interruptedSession = { messages: [{ id: 'local_u', role: 'user', content: '中断了' }] };
  markInterruptedPrompt(interruptedSession, 0);
  assert.equal(interruptedSession.messages[0].failed?.code, 'cancelled');

  const toAdopt = [{ id: 'm_1', role: 'user', serverUserMessageId: 1, turnConflict: true }];
  adoptImportedIds(toAdopt, [77]);
  assert.equal(toAdopt[0].id, 'm_77');
  assert.equal(toAdopt[0].serverMessageId, 77);
  assert.equal(toAdopt[0].serverUserMessageId, undefined);
  assert.equal(toAdopt[0].turnConflict, undefined);

  const fresh = sessionFromBackend({ id: 's_be', title: '远端对话', voice_profile_id: 5, message_count: 2, last_message: '你好' });
  assert.equal(fresh.id, 's_be');
  assert.equal(fresh.settings.voiceProfileId, 5);
  assert.equal(fresh.hasServerMessages, true);
});
