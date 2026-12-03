// A long history of line-split replies is well inside every server limit, but written with
// 2-space indentation the complete backup used to pass 20 MB and be refused. The file is
// now compact JSON, so the same history exports and imports again.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { mergeChatBackup } from '../frontend/src/chat_backup.js';
import { prepareSessionImport } from '../frontend/src/store.js';

const LIMIT = 20 * 1024 * 1024;
const zh = '今天的天气真好呢，要不要一起去公园散步？';
const ja = '今日はいい天気だね、一緒に公園へ散歩に行かない？';

function serverExport(turns, perSession = 2000) {
  const sessions = [];
  let id = 1;
  for (let t = 0; t < turns; t++) {
    if (t % perSession === 0) {
      sessions.push({ id: `s_${sessions.length}`, title: '和宁宁', createdAt: 1, updatedAt: 1, settings: {}, messages: [] });
    }
    const messages = sessions.at(-1).messages;
    messages.push({ id: `m_${id++}`, role: 'user', content: '嗯，我们走吧。', japanese: '', ts: 1, lines: null });
    const lines = [0, 1, 2, 3].map(index => ({
      index, zh, ja, emotion: 'happy', act: { face: 'smile', motion: 'nod' }, audio: { status: 'skipped', chunks: [] },
    }));
    messages.push({ id: `m_${id++}`, role: 'assistant', content: zh.repeat(4), japanese: ja.repeat(4), ts: 1, lines });
  }
  return { format: 'galgame2voice.chat', version: 1, sessions, activeId: 's_0', global: {} };
}

test('a long history under 20 MB as compact JSON exports and imports', () => {
  const server = serverExport(8000);
  assert.ok(new Blob([JSON.stringify(server)]).size < LIMIT);
  assert.ok(new Blob([JSON.stringify(server, null, 2)]).size > LIMIT);

  const result = mergeChatBackup(server, { sessions: [], activeId: null, global: {} });
  assert.ok(new Blob([result.content]).size <= LIMIT);
  assert.equal(result.count, server.sessions.length);

  const incoming = prepareSessionImport(result.content);
  assert.equal(incoming.sessions.length, server.sessions.length);
  assert.equal(incoming.sessions.reduce((sum, session) => sum + session.messages.length, 0), 16000);
});
