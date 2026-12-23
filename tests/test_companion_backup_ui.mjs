import assert from 'node:assert/strict';
import test from 'node:test';
import {
  exportCompleteChatBackup,
  extractCompanionBackup,
  mergeChatBackup,
} from '../frontend/src/chat_backup.js';
import {
  formatCompanionRestoreSuffix,
  initSessionBackup,
} from '../frontend/src/controllers/session_backup.js';
import { loadState } from '../frontend/src/store.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

const sampleCompanion = () => ({
  version: 1,
  memories: [
    {
      user_id: 'default_user',
      character_name: '澄川 栞',
      category: 'promise',
      fact_key: 'promise_beach',
      fact_value: '周末一起去看海',
      confidence: 1.0,
      fulfilled_at: null,
      updated_at: '2026-12-14 04:10:00',
    },
  ],
  affection: [
    {
      user_id: 'default_user',
      character_name: '澄川 栞',
      score: 48,
      level: 3,
      interaction_count: 14,
      custom_nickname: '昂晴',
      last_interaction: '2026-12-14 04:10:00',
    },
  ],
});

const sampleServerExport = (companion) => ({
  format: 'galgame2voice.chat',
  version: 1,
  activeId: 's_1',
  global: { voiceMode: true, ttsPreset: '' },
  sessions: [
    {
      id: 's_1',
      title: '海边约定',
      characterName: '澄川 栞',
      createdAt: 1000,
      updatedAt: 2000,
      settings: { voiceProfileId: 1 },
      messages: [
        { id: 'm_1', role: 'user', content: '周末一起去看海吧', ts: 1001 },
        { id: 'm_2', role: 'assistant', content: '好呀，一言为定。', japanese: 'うん、約束だよ。', ts: 1002 },
      ],
    },
  ],
  ...(companion !== undefined ? { companion } : {}),
});

test('mergeChatBackup and exportCompleteChatBackup preserve companion payload when present and omit when absent or invalid', async () => {
  const prevStorage = globalThis.localStorage;
  const prevFetch = globalThis.fetch;
  const mem = new Map();
  globalThis.localStorage = {
    getItem: (k) => mem.get(k) ?? null,
    setItem: (k, v) => mem.set(k, v),
    removeItem: (k) => mem.delete(k),
  };

  try {
    loadState();
    const companion = sampleCompanion();

    // Direct mergeChatBackup preserves valid companion object
    const merged = mergeChatBackup(sampleServerExport(companion), { sessions: [], activeId: null, global: {} });
    const parsedMerged = JSON.parse(merged.content);
    assert.deepEqual(parsedMerged.companion, companion);

    // Absent companion stays omitted
    const mergedLegacy = mergeChatBackup(sampleServerExport(undefined), { sessions: [], activeId: null, global: {} });
    assert.equal('companion' in JSON.parse(mergedLegacy.content), false);

    // Invalid companion shapes are ignored cleanly
    for (const invalid of [null, 'bad', 123, [], { version: 1 }]) {
      assert.equal(extractCompanionBackup({ companion: invalid }), null);
    }

    // exportCompleteChatBackup forwards /api/chat/export companion into exported JSON
    globalThis.fetch = async (url) => {
      assert.equal(String(url), '/api/chat/export');
      return { ok: true, status: 200, json: async () => sampleServerExport(companion) };
    };
    const exported = await exportCompleteChatBackup([{ id: 1, name: '澄川 栞' }]);
    assert.deepEqual(JSON.parse(exported.content).companion, companion);
  } finally {
    globalThis.localStorage = prevStorage;
    globalThis.fetch = prevFetch;
  }
});

test('formatCompanionRestoreSuffix formats memories/affection counts accurately and stays empty when zero/omitted', () => {
  assert.equal(formatCompanionRestoreSuffix(null), '');
  assert.equal(formatCompanionRestoreSuffix({}), '');
  assert.equal(formatCompanionRestoreSuffix({ restored_memories: 0, restored_affection: 0 }), '');
  assert.equal(
    formatCompanionRestoreSuffix({ restored_memories: 5, restored_affection: 2 }),
    '，并恢复了 5 条长期记忆与 2 项好感进度',
  );
  assert.equal(
    formatCompanionRestoreSuffix({ restored_memories: 3, restored_affection: 0 }),
    '，并恢复了 3 条长期记忆',
  );
  assert.equal(
    formatCompanionRestoreSuffix({ restored_memories: 0, restored_affection: 1 }),
    '，并恢复了 1 项好感进度',
  );
});

test('session_backup import forwards companion object to POST /api/chat/import, displays toast counts, and keeps legacy backups compatible', async (t) => {
  const prevDoc = globalThis.document;
  const prevStorage = globalThis.localStorage;
  const prevFetch = globalThis.fetch;

  const mem = new Map();
  globalThis.localStorage = {
    getItem: (k) => mem.get(k) ?? null,
    setItem: (k, v) => mem.set(k, v),
    removeItem: (k) => mem.delete(k),
  };

  const doc = fakeDocument();
  const toastRoot = doc.createElement('div');
  toastRoot.id = 'toastRoot';
  const input = doc.createElement('input');
  input.id = 'gImportChatFile';
  const button = doc.createElement('button');
  button.id = 'gImportChats';
  doc.body.append(toastRoot, input, button);
  globalThis.document = doc;

  t.after(() => {
    for (const toast of toastRoot.querySelectorAll('.toast')) clearTimeout(toast._timer);
    globalThis.document = prevDoc;
    globalThis.localStorage = prevStorage;
    globalThis.fetch = prevFetch;
  });

  loadState();
  let importCount = 0;
  initSessionBackup({ onImport: () => { importCount += 1; }, isBusy: () => false });

  const postedBodies = [];
  let nextResponse = { status: 'ok', count: 1, restored_sessions: [], restored_memories: 4, restored_affection: 2 };
  globalThis.fetch = async (url, options = {}) => {
    assert.equal(String(url), '/api/chat/import');
    assert.equal(options.method, 'POST');
    const body = JSON.parse(options.body);
    postedBodies.push(body);
    const restored_sessions = nextResponse.matchFirst
      ? [{ id: body.sessions[0].id, voice_profile_id: 1 }]
      : [];
    return {
      ok: true,
      status: 200,
      json: async () => ({ ...nextResponse, restored_sessions }),
    };
  };

  const runImport = async (backupObj, resp) => {
    for (const toast of toastRoot.querySelectorAll('.toast')) { clearTimeout(toast._timer); toast.remove(); }
    nextResponse = resp;
    const raw = JSON.stringify(backupObj);
    input.files = [{ name: 'backup.json', size: raw.length, text: async () => raw }];
    const listeners = [...(input.listeners.get('change') || [])];
    await Promise.all(listeners.map((fn) => fn({ type: 'change' })));
    return toastRoot.querySelectorAll('.toast').map((el) => el.dataset.msg || el.textContent);
  };

  // 1) Backup WITH companion + both restored_memories & restored_affection
  const companion = sampleCompanion();
  const toasts1 = await runImport(sampleServerExport(companion), {
    status: 'ok',
    count: 1,
    matchFirst: true,
    restored_memories: 4,
    restored_affection: 2,
  });
  assert.deepEqual(postedBodies[0].companion, companion);
  assert.ok(
    toasts1.includes('已导入 1 个会话，原有会话保留。角色已按名字自动选好，并恢复了 4 条长期记忆与 2 项好感进度。'),
    toasts1.join(' | '),
  );

  // 2) Legacy backup WITHOUT companion -> companion omitted from POST body and legacy toast exact match
  const legacyExport = sampleServerExport(undefined);
  legacyExport.sessions[0].id = 's_legacy_only';
  delete legacyExport.sessions[0].characterName;
  const toasts2 = await runImport(legacyExport, {
    status: 'ok',
    count: 1,
    matchFirst: false,
  });
  assert.equal('companion' in postedBodies[1], false);
  assert.ok(
    toasts2.includes('已导入 1 个会话，原有会话保留。请在「角色与会话」中重新选择音色。'),
    toasts2.join(' | '),
  );
  assert.equal(importCount, 2);

  // 3) Starred lines go with the message they belong to, and not a second time with a browser copy of the chat.
  const starred = sampleServerExport(undefined);
  const [first] = starred.sessions;
  first.messages.forEach((message, i) => { message.id = `m_${i + 1}`; });
  starred.sessions.push({ ...first, id: 's_copy' });
  starred.savedLines = [{ id: `m_${first.messages.length}`, line: 0 }];
  await runImport(starred, { status: 'ok', count: 2 });
  assert.deepEqual(postedBodies[2].sessions.map(session => session.messages.at(-1).starred), [[0], undefined]);
});
