import test from 'node:test';
import assert from 'node:assert/strict';

import {
  formatDialogueScriptMarkdown,
  buildScriptExportFilename,
  countExportableDialogueLines,
  exportDialogueScript,
} from '../frontend/src/adv/script_export.js';
import { makeLineFavoriteKey } from '../frontend/src/adv/line_favorites.js';

test('formatDialogueScriptMarkdown escapes HTML, strips control chars, and formats bilingual/legacy turns', () => {
  const favKey = makeLineFavoriteKey({
    sessionId: 'sess-1',
    serverId: 'srv-1',
    messageId: 'm-2',
    lineIndex: 0,
    zh: '你好',
    ja: 'こんにちは',
  });

  const md = formatDialogueScriptMarkdown({
    sessionId: 'sess-1',
    sessionTitle: '  <script>alert(1)</script>  ',
    characterName: 'Alice\u0007',
    userName: 'Bob',
    exportedAt: '2026-01-02T03:04:05.000Z',
    favorites: new Set([favKey]),
    messages: [
      { role: 'system', content: 'ignored' },
      { role: 'user', text: '<b>Hi</b>\u0000' },
      {
        role: 'assistant',
        id: 'm-2',
        serverMessageId: 'srv-1',
        lines: [{ index: 0, zh: '你好', ja: 'こんにちは' }],
      },
      {
        role: 'assistant',
        id: 'm-3',
        zh: '旧版回复',
        japanese: 'レガシー',
      },
    ],
  });

  assert.ok(md.startsWith('# &lt;script&gt;alert(1)&lt;/script&gt;\n\n'));
  assert.ok(md.includes('> 角色：Alice · 导出时间：2026-01-02 03:04:05 UTC · 共 3 句'));
  assert.ok(md.includes('**Bob**: &lt;b&gt;Hi&lt;/b&gt;'));
  assert.ok(md.includes('**Alice** ★: 你好\n> こんにちは'));
  assert.ok(md.includes('**Alice**: 旧版回复\n> レガシー'));
});

test('formatDialogueScriptMarkdown handles empty and invalid inputs gracefully', () => {
  const md = formatDialogueScriptMarkdown({
    messages: [null, {}, { role: 'user', content: '   ' }, { role: 'assistant', lines: [null, { zh: '', ja: '' }] }],
    exportedAt: 0,
  });

  assert.ok(md.startsWith('# 对话剧本\n\n'));
  assert.ok(md.includes('> 角色：角色 · 导出时间：1970-01-01 00:00:00 UTC · 共 0 句'));
  assert.equal(countExportableDialogueLines(null), 0);
  assert.equal(countExportableDialogueLines([{ role: 'user', content: 'hi' }, { role: 'assistant', zh: 'yo' }]), 2);
});

test('buildScriptExportFilename sanitizes unsafe characters and falls back cleanly', () => {
  assert.equal(buildScriptExportFilename(''), 'dialogue-script.md');
  assert.equal(buildScriptExportFilename('   ***///   '), 'dialogue-script.md');
  assert.equal(buildScriptExportFilename('Chapter 1: <Start>?'), 'Chapter-1-Start-script.md');

  const longTitle = 'a'.repeat(80);
  const filename = buildScriptExportFilename(longTitle);
  assert.equal(filename, `${'a'.repeat(64)}-script.md`);
});

test('exportDialogueScript handles empty sessions and downloads non-empty sessions cleanly', () => {
  const toasts = [];
  const emptyResult = exportDialogueScript({
    session: { id: 's0', messages: [] },
    onToast: (msg, type) => toasts.push({ msg, type }),
  });
  assert.deepEqual(emptyResult, { exported: false, reason: 'empty', filename: '', markdown: '' });
  assert.deepEqual(toasts, [{ msg: '当前会话暂无可导出的对话', type: 'info' }]);

  const revoked = [];
  let clicked = false;
  let removed = false;
  const fakeLink = {
    href: '',
    download: '',
    click() { clicked = true; },
    remove() { removed = true; },
  };
  const fakeDoc = {
    createElement(tag) {
      assert.equal(tag, 'a');
      return fakeLink;
    },
    body: {
      appendChild(node) { assert.equal(node, fakeLink); },
    },
  };
  class FakeBlob {
    constructor(parts, opts) {
      this.parts = parts;
      this.opts = opts;
    }
  }
  const urlApi = {
    createObjectURL(blob) {
      assert.equal(blob.opts.type, 'text/markdown;charset=utf-8');
      return 'blob:test-url';
    },
    revokeObjectURL(url) {
      revoked.push(url);
    },
  };

  toasts.length = 0;
  const result = exportDialogueScript({
    doc: fakeDoc,
    urlApi,
    BlobClass: FakeBlob,
    session: {
      id: 's1',
      title: 'My Story',
      hasMoreHistory: true,
      messages: [{ id: 'm1', role: 'user', content: 'Hello' }],
    },
    liveMessage: { id: 'm2', role: 'assistant', zh: 'World' },
    character: { name: 'Heroine' },
    settings: { advPlayerName: 'Player1' },
    exportedAt: '2026-01-01T00:00:00Z',
    revokeDelayMs: 0,
    onToast: (msg, type) => toasts.push({ msg, type }),
  });

  assert.equal(result.exported, true);
  assert.equal(result.filename, 'My-Story-script.md');
  assert.ok(result.markdown.includes('**Player1**: Hello'));
  assert.ok(result.markdown.includes('**Heroine**: World'));
  assert.equal(clicked, true);
  assert.equal(removed, true);
  assert.deepEqual(revoked, ['blob:test-url']);
  assert.deepEqual(toasts, [{ msg: '已导出对话剧本（仅含当前已加载记录）', type: 'success' }]);
});
