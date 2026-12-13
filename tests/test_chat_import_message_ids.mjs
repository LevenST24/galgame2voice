// Import a backup made on another install, then regenerate a line's voice in the backlog.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { state, loadState, getActive } from '../frontend/src/store.js';
import { initSessionBackup } from '../frontend/src/controllers/session_backup.js';
import { createLineAudioRecovery } from '../frontend/src/controllers/line_audio_recovery.js';

class Storage { values = new Map(); getItem(k) { return this.values.get(k) ?? null; } setItem(k, v) { this.values.set(k, v); } removeItem(k) { this.values.delete(k); } }

test('an imported reply is linked to the row the import created', async () => {
  globalThis.localStorage = new Storage();
  loadState();
  // Full backup exported on machine A: its rows were m_500 / m_501 in A's database.
  const backup = JSON.stringify({ format: 'galgame2voice.chat', version: 1, activeId: 's1', global: {}, sessions: [{
    id: 's1', title: '聊天', createdAt: 1, updatedAt: 2, characterName: '芳乃', settings: {},
    messages: [
      { id: 'm_500', role: 'user', content: '你好', japanese: '', ts: 1 },
      { id: 'm_501', role: 'assistant', content: '你好呀', japanese: 'こんにちは', ts: 2,
        lines: [{ index: 0, zh: '你好呀', ja: 'こんにちは', emotion: 'happy', act: {}, audio: { status: 'skipped', chunks: [] } }] },
    ] }] });
  const els = new Map();
  for (const id of ['gImportChats', 'gImportChatFile', 'gChatStorageStatus']) {
    els.set(id, { value: '', disabled: false, handlers: {}, addEventListener(e, h) { this.handlers[e] = h; } });
  }
  globalThis.document = { getElementById: id => els.get(id) ?? null };
  initSessionBackup({ getVoiceProfiles: () => [] });
  const input = els.get('gImportChatFile');
  input.files = [{ name: 'b.json', size: backup.length, text: async () => backup }];
  // Machine B's server stores the two messages as rows 7 and 8 and restores the voice by name.
  globalThis.fetch = async (url, options = {}) => {
    const body = JSON.parse(options.body);
    const id = body.sessions[0].id;
    return { ok: true, status: 200, json: async () => ({ status: 'ok', count: 1,
      restored_sessions: [{ id, voice_profile_id: 3 }], message_ids: { [id]: [7, 8] } }) };
  };
  await input.handlers.change();
  const session = getActive();
  assert.equal(session.messages.length, 2);
  assert.deepEqual(session.messages.map(m => [m.id, m.serverMessageId]), [['m_7', 7], ['m_8', 8]]);
  assert.equal(session.oldestMessageId, 7);

  // Player presses 用当前音色重新生成 on the imported reply.
  let sent;
  const regenerate = createLineAudioRecovery({
    getSession: () => getActive(), getVoiceProfiles: () => [{ id: 3, name: '芳乃' }], saveState: () => true,
    request: async (url, opts) => {
      sent = JSON.parse(opts.body);
      return { session_id: sent.session_id, message_id: sent.message_id, line_index: 0, voice_profile_id: 3,
        persisted: sent.message_id !== null,
        audio: { status: 'ready', generated_at: 1, voice_profile_id: 3,
          chunks: [{ index: 0, line: 0, sentence: 'こんにちは', audio_url: '/audio/repair_x.wav' }] } };
    },
  });
  const reply = session.messages[1];
  const result = await regenerate({ messageId: reply.id, lineIndex: 0 });
  // The server row is 8; without it the repair is written to this browser only.
  assert.equal(sent.message_id, 8, `regenerate-line sent message_id=${sent.message_id}; browser message id is ${reply.id}`);
  assert.equal(result.persisted, true);
});
