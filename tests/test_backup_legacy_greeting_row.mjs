// A chat whose database holds the old how-to greeting as a real row (imported from an old browser backup).
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { loadState, buildLocalBackupSnapshot, LEGACY_GREETINGS, GREETING, state } from '../frontend/src/store.js';
import { mergeChatBackup } from '../frontend/src/chat_backup.js';
class Storage { values = new Map(); getItem(k) { return this.values.get(k) ?? null; } setItem(k, v) { this.values.set(k, v); } removeItem(k) { this.values.delete(k); } }
test('a legacy greeting row stored in the database does not make a browser copy', () => {
  const rows = [
    { id: 'm_1', role: 'assistant', content: LEGACY_GREETINGS[0], japanese: '', ts: 1 },
    { id: 'm_2', role: 'user', content: '你好', japanese: '', ts: 2 },
    { id: 'm_3', role: 'assistant', content: '你好呀', japanese: 'こんにちは', ts: 3 },
  ];
  globalThis.localStorage = new Storage();
  // Browser copy as loaded from /api/chat/history (no noVoice: it is a database row).
  localStorage.setItem('gal2voice.chat.v1', JSON.stringify({ activeId: 's1', global: {}, sessions: [
    { id: 's1', title: '你好', createdAt: 1, updatedAt: 3, settings: {}, messages: rows.map(m => ({ ...m, serverMessageId: Number(m.id.slice(2)) })) }] }));
  loadState();
  const server = { format: 'galgame2voice.chat', version: 1, global: {}, sessions: [
    { id: 's1', title: '你好', createdAt: 1, updatedAt: 3, settings: {}, messages: rows }] };
  const result = mergeChatBackup(server, buildLocalBackupSnapshot([]));
  assert.equal(result.browserCopies, 0, JSON.parse(result.content).sessions.map(s => s.title).join(','));
});

test('the browser starter greeting is still updated to the current wording', () => {
  globalThis.localStorage = new Storage();
  localStorage.setItem('gal2voice.chat.v1', JSON.stringify({ activeId: 's1', global: {}, sessions: [
    { id: 's1', title: '新对话', createdAt: 1, updatedAt: 1, settings: {}, messages: [
      { id: 'msg_local_1', role: 'assistant', content: LEGACY_GREETINGS[0], noVoice: true, ts: 1 }] }] }));
  loadState();
  assert.equal(state.sessions[0].id, 's1');
  assert.equal(state.sessions[0].messages[0].content, GREETING);
});
