import assert from 'node:assert/strict';
import test from 'node:test';
import { GREETING } from '../frontend/src/store.js';
import {
  formatDialogueScriptMarkdown,
  buildScriptExportFilename,
  exportDialogueScript,
} from '../frontend/src/adv/script_export.js';
import { createBacklog } from '../frontend/src/adv/backlog.js';
import { createLineFavoritesStore, makeLineFavoriteKey } from '../frontend/src/adv/line_favorites.js';
import { DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

test('formatDialogueScriptMarkdown formats bilingual zh/ja lines, user turns, favorites ★, and skips blanks', () => {
  const sessionId = 's_export_1';
  const favKey = makeLineFavoriteKey({
    sessionId,
    serverId: 42,
    messageId: 'm2',
    lineIndex: 1,
    zh: '今晚的月色真美。',
    ja: '今夜の月が綺麗ですね。',
  });
  const favorites = new Set([favKey]);

  const md = formatDialogueScriptMarkdown({
    sessionId,
    sessionTitle: '月下漫步',
    characterName: '星野',
    userName: '旅人',
    exportedAt: '2026-12-15T01:02:03Z',
    favorites,
    messages: [
      { id: 'm1', role: 'user', content: '晚上好！' },
      { id: 'm_blank', role: 'user', content: '   ' },
      {
        id: 'm2',
        serverMessageId: 42,
        role: 'assistant',
        apiKey: 'sk-secret-should-never-appear',
        lines: [
          { index: 0, zh: '晚上好，欢迎回来。', ja: 'こんばんは、おかえりなさい。' },
          { index: 1, zh: '今晚的月色真美。', ja: '今夜の月が綺麗ですね。' },
          { index: 2, zh: '   ', ja: '' },
          { index: 3, zh: '同じ言葉', ja: '同じ言葉' },
        ],
      },
      {
        id: 'm3',
        role: 'assistant',
        content: '旧格式回复',
        japanese: '旧形式の返答',
      },
    ],
  });

  assert.match(md, /^# 月下漫步\n\n> 角色：星野 · 导出时间：2026-12-15 01:02:03 UTC · 共 5 句\n\n/);
  assert.ok(md.includes('**旅人**: 晚上好！'));
  assert.ok(md.includes('**星野**: 晚上好，欢迎回来。\n> こんばんは、おかえりなさい。'));
  assert.ok(md.includes('**星野** ★: 今晚的月色真美。\n> 今夜の月が綺麗ですね。'));
  // Duplicate zh/ja should not emit a redundant quote line.
  assert.ok(md.includes('**星野**: 同じ言葉'));
  assert.ok(!md.includes('> 同じ言葉'));
  // Legacy assistant format works too.
  assert.ok(md.includes('**星野**: 旧格式回复\n> 旧形式の返答'));
  // Secrets / API metadata are never included.
  assert.ok(!md.includes('sk-secret-should-never-appear'));
});

test('formatDialogueScriptMarkdown defaults userName to 玩家 and neutralizes raw HTML tags', () => {
  const md = formatDialogueScriptMarkdown({
    sessionTitle: '<script>alert(1)</script>',
    characterName: '<b>角色</b>',
    exportedAt: '2026-12-15 10:00',
    messages: [
      { id: 'u1', role: 'user', content: '<img src=x onerror=alert(1)>' },
    ],
  });

  assert.ok(md.includes('# &lt;script&gt;alert(1)&lt;/script&gt;'));
  assert.ok(md.includes('角色：&lt;b&gt;角色&lt;/b&gt;'));
  assert.ok(md.includes('**玩家**: &lt;img src=x onerror=alert(1)&gt;'));
  assert.ok(!md.includes('<script>'));
  assert.ok(!md.includes('<img '));
});

test('formatDialogueScriptMarkdown handles empty sessions cleanly', () => {
  const md = formatDialogueScriptMarkdown({
    sessionTitle: '',
    characterName: '',
    messages: [],
    exportedAt: '2026-12-15 10:00',
  });
  assert.equal(md, '# 对话剧本\n\n> 角色：角色 · 导出时间：2026-12-15 10:00 · 共 0 句\n');
});

test('buildScriptExportFilename sanitizes unsafe characters and falls back cleanly', () => {
  assert.equal(buildScriptExportFilename('月下漫步'), '月下漫步-script.md');
  assert.equal(buildScriptExportFilename('  Chapter 1: A/B*C? <Test>  '), 'Chapter-1-A-B-C-Test-script.md');
  assert.equal(buildScriptExportFilename(''), 'dialogue-script.md');
  assert.equal(buildScriptExportFilename('   ///...***   '), 'dialogue-script.md');
  assert.equal(buildScriptExportFilename(null), 'dialogue-script.md');
  const longName = buildScriptExportFilename('a'.repeat(100));
  assert.ok(longName.endsWith('-script.md'));
  assert.ok(longName.length <= 64 + '-script.md'.length);
});

test('LOG 导出剧本 button triggers UTF-8 Markdown Blob download, defers object URL revocation, and shows toast', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const doc = fakeDocument();
  const root = doc.createElement('div');
  doc.body.appendChild(root);

  const createdBlobs = [];
  const revokedUrls = [];
  const origCreateObjectURL = URL.createObjectURL;
  const origRevokeObjectURL = URL.revokeObjectURL;
  URL.createObjectURL = (blob) => {
    createdBlobs.push(blob);
    return `blob:mock-script-${createdBlobs.length}`;
  };
  URL.revokeObjectURL = (url) => {
    revokedUrls.push(url);
  };

  let clickedAnchor = null;
  const origCreateElement = doc.createElement.bind(doc);
  doc.createElement = (tag) => {
    const el = origCreateElement(tag);
    if (String(tag).toLowerCase() === 'a') {
      el.click = () => {
        clickedAnchor = { href: el.href, download: el.download };
      };
    }
    return el;
  };

  const toasts = [];
  const favoritesStore = createLineFavoritesStore(null);
  const session = {
    id: 's_log_export',
    title: '放学后的教室',
    messages: [
      { id: 'u1', role: 'user', content: '一起回去吧。' },
      {
        id: 'a1',
        role: 'assistant',
        lines: [
          { index: 0, zh: '好呀，走吧！', ja: 'うん、帰ろう！' },
        ],
      },
    ],
  };
  favoritesStore.toggle(makeLineFavoriteKey({
    sessionId: session.id,
    messageId: 'a1',
    lineIndex: 0,
    zh: '好呀，走吧！',
    ja: 'うん、帰ろう！',
  }));

  const log = createBacklog(root, {
    getSession: () => session,
    getSettings: () => ({ ...DEFAULT_SESSION_SETTINGS, advPlayerName: '主角' }),
    getCharacter: () => ({ name: '小樱' }),
    favoritesStore,
    wallNow: () => Date.UTC(2026, 11, 15, 2, 3, 4),
    onToast: (msg, type) => toasts.push({ msg, type }),
  });
  t.after(() => {
    log.destroy();
    URL.createObjectURL = origCreateObjectURL;
    URL.revokeObjectURL = origRevokeObjectURL;
  });

  const btn = log.element.querySelector('[data-log-action="export-script"]');
  assert.ok(btn, 'LOG action bar should contain export-script button');
  assert.equal(btn.textContent, '导出剧本');
  assert.ok(btn.classList.contains('log-chip'), 'export button should reuse .log-chip');

  btn.click();

  assert.equal(createdBlobs.length, 1);
  assert.equal(createdBlobs[0].type, 'text/markdown;charset=utf-8');
  assert.deepEqual(clickedAnchor, {
    href: 'blob:mock-script-1',
    download: '放学后的教室-script.md',
  });
  assert.deepEqual(revokedUrls, []);
  t.mock.timers.tick(1000);
  assert.deepEqual(revokedUrls, ['blob:mock-script-1']);
  assert.deepEqual(toasts, [{ msg: '已导出对话剧本', type: 'success' }]);

  const text = await createdBlobs[0].text();
  assert.ok(text.includes('# 放学后的教室'));
  assert.ok(text.includes('**主角**: 一起回去吧。'));
  assert.ok(text.includes('**小樱** ★: 好呀，走吧！\n> うん、帰ろう！'));
});

test('exportDialogueScript warns when session hasMoreHistory is true', () => {
  const doc = fakeDocument();
  const toasts = [];
  const res = exportDialogueScript({
    doc,
    urlApi: { createObjectURL: () => 'blob:partial', revokeObjectURL: () => {} },
    revokeDelayMs: 0,
    session: {
      id: 's_partial',
      title: '长对话',
      hasMoreHistory: true,
      messages: [{ id: 'u1', role: 'user', content: '你好' }],
    },
    onToast: (msg, type) => toasts.push({ msg, type }),
  });
  assert.equal(res.exported, true);
  assert.deepEqual(toasts, [{ msg: '已导出对话剧本（仅含当前已加载记录）', type: 'success' }]);
});

test('LOG 导出剧本 shows empty-session toast without creating a Blob download', (t) => {
  const doc = fakeDocument();
  const root = doc.createElement('div');
  doc.body.appendChild(root);

  const toasts = [];
  let created = 0;
  const result = exportDialogueScript({
    doc,
    urlApi: {
      createObjectURL: () => { created += 1; return 'blob:never'; },
      revokeObjectURL: () => {},
    },
    session: { id: 'empty', title: '空会话', messages: [{ id: 'u1', role: 'user', content: '   ' }] },
    onToast: (msg, type) => toasts.push({ msg, type }),
  });

  assert.equal(result.exported, false);
  assert.equal(result.reason, 'empty');
  assert.equal(created, 0);
  assert.deepEqual(toasts, [{ msg: '当前会话暂无可导出的对话', type: 'info' }]);
});

test('the how-to line of a new chat is left out of the script', () => {
  const greet = { id: 'g', role: 'assistant', content: GREETING, noVoice: true };
  const options = { doc: { createElement: () => ({ click() {} }) }, urlApi: { createObjectURL: () => 'blob:', revokeObjectURL() {} } };
  assert.equal(exportDialogueScript({ ...options, session: { id: 's', messages: [greet] } }).reason, 'empty');
  const { markdown } = exportDialogueScript({ ...options, session: { id: 's', messages: [greet, { id: 'u', role: 'user', content: '早' }] } });
  assert.ok(markdown.includes('早') && !markdown.includes(GREETING));
});
