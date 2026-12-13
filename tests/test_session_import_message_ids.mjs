// Importing a complete chat backup made on another computer: the file names each message by the
// other database's row id (m_101 ...). The local service saves the rows again under its own ids
// and answers them in message_ids, in order. The browser must use those ids, as it does when it
// puts back a chat from another install by itself, or a voice line regenerated in the imported
// chat is never saved to this computer's database.
import assert from 'node:assert/strict';
import test from 'node:test';
import { state, loadState, DEFAULT_GLOBAL } from '../frontend/src/store.js';
import { initSessionBackup } from '../frontend/src/controllers/session_backup.js';

const KEY = 'gal2voice.chat.v1';

class Storage {
  values = new Map();
  getItem(key) { return this.values.get(key) ?? null; }
  removeItem(key) { this.values.delete(key); }
  setItem(key, value) { this.values.set(key, value); }
}

// What 导出完整聊天备份 writes on the other computer: ids come from that database.
const otherComputerBackup = JSON.stringify({
  format: 'galgame2voice.chat', version: 1, exportedAt: '2026-12-01T00:00:00Z',
  activeId: 's_1a2b_c3d4', global: {},
  sessions: [{
    id: 's_1a2b_c3d4', title: '和芳乃的约定', createdAt: 1764547200000, updatedAt: 1764547260000,
    characterName: '芳乃', settings: { voiceProfileId: 3 },
    messages: [
      { id: 'm_101', role: 'user', content: '明天一起去神社吧', japanese: '', ts: 1764547200000, lines: null },
      { id: 'm_102', role: 'assistant', content: '好的，我等你。', japanese: 'はい、待っています。', ts: 1764547260000,
        lines: [{ index: 0, zh: '好的，我等你。', ja: 'はい、待っています。', emotion: 'happy', act: {}, audio: { status: 'skipped', chunks: [] } }] },
    ],
  }],
});

test('a chat imported from another computer uses the ids this database saved its messages under', async () => {
  globalThis.localStorage = new Storage();
  localStorage.setItem(KEY, JSON.stringify({ sessions: [{ id: 's_here', title: '本机对话', createdAt: 1, updatedAt: 2,
    settings: {}, messages: [{ id: 'm_1', role: 'user', content: '你好', ts: 1 }] }], activeId: 's_here', global: { ...DEFAULT_GLOBAL } }));
  loadState();

  const elements = new Map();
  for (const id of ['gImportChats', 'gImportChatFile', 'gChatStorageStatus']) {
    elements.set(id, { value: '', disabled: false, handlers: {}, addEventListener(event, handler) { this.handlers[event] = handler; } });
  }
  globalThis.document = { getElementById: id => elements.get(id) ?? null };
  let imported = 0;
  initSessionBackup({ onImport: () => imported++ });

  const posted = [];
  globalThis.fetch = async (url, options = {}) => {
    if (String(url) === '/api/chat/import' && options.method === 'POST') {
      const body = JSON.parse(options.body);
      posted.push(body);
      // This database already holds rows 1-6, so the two imported messages become rows 7 and 8.
      const messageIds = Object.fromEntries(body.sessions.map(s => [s.id, s.messages.map((_, i) => 7 + i)]));
      return { ok: true, status: 200, json: async () => ({ status: 'ok', count: body.sessions.length, restored_sessions: [], message_ids: messageIds }) };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };

  const input = elements.get('gImportChatFile');
  input.files = [{ name: 'galgame2voice-chat-2026-12-01T08-00-00.json', size: otherComputerBackup.length, text: async () => otherComputerBackup }];
  await input.handlers.change();

  // Setup: the import went through and the chat is in this browser.
  assert.equal(posted.length, 1);
  assert.equal(imported, 1);
  const session = state.sessions.find(s => s.id === posted[0].sessions[0].id);
  assert.ok(session, 'the imported chat should be in the list');
  assert.deepEqual(session.messages.map(m => m.content), ['明天一起去神社吧', '好的，我等你。']);

  // The bug: the browser keeps the other computer's ids and no server id for any message.
  assert.deepEqual(session.messages.map(m => m.serverMessageId ?? null), [7, 8],
    `imported messages keep ids ${JSON.stringify(session.messages.map(m => m.id))} from the other database`);
});
