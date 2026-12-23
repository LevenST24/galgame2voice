import assert from 'node:assert/strict';
import test from 'node:test';

import { extractCompanionBackup, extractStarredLines, mergeChatBackup } from '../frontend/src/chat_backup.js';
import { backupFileStamp, formatCompanionRestoreSuffix } from '../frontend/src/controllers/session_backup.js';
import { GREETING, LEGACY_GREETINGS } from '../frontend/src/store.js';

function makeServerBackup(sessions = [], overrides = {}) {
  return {
    format: 'galgame2voice.chat',
    version: 1,
    activeId: sessions[0]?.id || '',
    global: {},
    sessions,
    ...overrides,
  };
}

function makeSession(id, messages = [], overrides = {}) {
  return {
    id,
    title: '测试会话',
    characterName: '角色A',
    createdAt: 1000,
    updatedAt: 2000,
    settings: { voiceProfileId: 1 },
    messages,
    ...overrides,
  };
}

test('extractCompanionBackup handles valid objects, JSON strings, and malformed inputs', () => {
  const valid = { companion: { memories: [{ id: 1 }], affection: [] } };
  assert.deepEqual(extractCompanionBackup(valid), valid.companion);
  assert.deepEqual(extractCompanionBackup(JSON.stringify({ companion: { affection: [{ id: 2 }] } })), {
    affection: [{ id: 2 }],
  });

  assert.equal(extractCompanionBackup(null), null);
  assert.equal(extractCompanionBackup(undefined), null);
  assert.equal(extractCompanionBackup('{bad json'), null);
  assert.equal(extractCompanionBackup({}), null);
  assert.equal(extractCompanionBackup({ companion: [] }), null);
  assert.equal(extractCompanionBackup({ companion: {} }), null);
  assert.equal(extractCompanionBackup({ companion: { memories: 'nope' } }), null);
});

test('mergeChatBackup rejects unrecognized format or version', () => {
  assert.throws(() => mergeChatBackup({ format: 'other', version: 1 }, {}), /备份格式无法识别/);
  assert.throws(() => mergeChatBackup({ format: 'galgame2voice.chat', version: 2 }, {}), /备份格式无法识别/);
});

test('mergeChatBackup adds new local sessions and preserves companion payload', () => {
  const server = makeServerBackup([makeSession('s_1', [{ id: 'm1', role: 'user', content: 'hi' }])], {
    companion: { memories: [{ text: 'm' }] },
  });
  const local = {
    activeId: 's_2',
    global: { theme: 'dark' },
    sessions: [makeSession('s_2', [{ id: 'm2', role: 'user', content: 'hello' }])],
  };

  const result = mergeChatBackup(server, local);
  assert.equal(result.count, 2);
  assert.equal(result.browserCopies, 0);

  const parsed = JSON.parse(result.content);
  assert.equal(parsed.activeId, 's_2');
  assert.deepEqual(parsed.companion, { memories: [{ text: 'm' }] });
  assert.equal(parsed.sessions.length, 2);
});

test('mergeChatBackup updates settings/title for matching session and ignores failed questions and starter greetings', () => {
  const serverSession = makeSession(
    's_1',
    [{ id: 'm1', role: 'user', content: '你好', japanese: '' }],
    { updatedAt: 1000, title: '新对话', settings: { voiceProfileId: 1 }, characterName: '旧角色' },
  );
  const localSession = makeSession(
    's_1',
    [
      { id: 'm0', role: 'assistant', content: GREETING, noVoice: true },
      { id: 'm0b', role: 'assistant', content: LEGACY_GREETINGS[0], noVoice: true },
      { id: 'm1', role: 'user', content: '你好', japanese: '' },
      { id: 'm_fail', role: 'user', content: '失败的问题', failed: true },
    ],
    { updatedAt: 2000, title: '更新后的标题', settings: { voiceProfileId: 2 }, characterName: '' },
  );

  const result = mergeChatBackup(makeServerBackup([serverSession]), { sessions: [localSession] });
  assert.equal(result.count, 1);
  assert.equal(result.browserCopies, 0);

  const parsed = JSON.parse(result.content);
  assert.equal(parsed.sessions[0].title, '更新后的标题');
  assert.equal(parsed.sessions[0].settings.voiceProfileId, 2);
  assert.equal(parsed.sessions[0].characterName, undefined);
});

test('mergeChatBackup creates browser copy when local messages diverge and trims long titles', () => {
  const serverSession = makeSession('s_1', [{ id: 'm1', role: 'assistant', content: 'A', japanese: 'あ' }]);
  const longTitle = 'あ'.repeat(200);
  const localSession = makeSession(
    's_1',
    [{ id: 'm1', role: 'assistant', content: 'A', japanese: 'い' }],
    { title: longTitle },
  );

  const result = mergeChatBackup(makeServerBackup([serverSession]), { sessions: [localSession] });
  assert.equal(result.count, 2);
  assert.equal(result.browserCopies, 1);

  const parsed = JSON.parse(result.content);
  const copy = parsed.sessions[1];
  assert.ok(copy.id.startsWith('s_browser_backup'));
  assert.equal(copy.title, `${'あ'.repeat(180)}（浏览器副本）`);
});

test('mergeChatBackup enforces session count limit', () => {
  const tooMany = Array.from({ length: 10001 }, (_, i) => makeSession(`s_${i}`, []));
  assert.throws(() => mergeChatBackup(makeServerBackup(tooMany), { sessions: [] }), /导入上限/);
});

test('backupFileStamp formats local date and time with zero padding', () => {
  const date = new Date(2026, 0, 5, 7, 8, 9);
  assert.equal(backupFileStamp(date), '2026-01-05T07-08-09');
});

test('formatCompanionRestoreSuffix formats memories and affection counts', () => {
  assert.equal(
    formatCompanionRestoreSuffix({ restored_memories: 3, restored_affection: 2 }),
    '，并恢复了 3 条长期记忆与 2 项好感进度',
  );
  assert.equal(formatCompanionRestoreSuffix({ restored_memories: 1, restored_affection: 0 }), '，并恢复了 1 条长期记忆');
  assert.equal(formatCompanionRestoreSuffix({ restored_memories: 0, restored_affection: 4 }), '，并恢复了 4 项好感进度');
  assert.equal(formatCompanionRestoreSuffix({ restored_memories: -1, restored_affection: 1.5 }), '');
  assert.equal(formatCompanionRestoreSuffix(null), '');
});

test('starred lines stay in the backup file and are read back by message', () => {
  const merged = mergeChatBackup({ format: 'galgame2voice.chat', version: 1, sessions: [], global: {},
    savedLines: [{ id: 'm_5', line: 1 }, { id: 'm_5', line: 0 }, { id: 'm_6', line: -1 }, { id: 7, line: 0 }, { id: 'm_8', line: 'x' }] },
  { sessions: [], activeId: null, global: {} });
  assert.deepEqual([...extractStarredLines(merged.content)], [['m_5', [1, 0]], ['m_6', [-1]]]);
  assert.equal(extractStarredLines('{}').size, 0);
  assert.equal(formatCompanionRestoreSuffix({ restored_diary: 4 }), '，并恢复了 4 篇日记');
  assert.equal(formatCompanionRestoreSuffix({ restored_memories: 1, restored_affection: 2, restored_stars: 3 }),
    '，并恢复了 1 条长期记忆、2 项好感进度与 3 句收藏的台词');
});
