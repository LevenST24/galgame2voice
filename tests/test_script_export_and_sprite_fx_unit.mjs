import assert from 'node:assert/strict';
import test from 'node:test';

import {
  buildScriptExportFilename,
  countExportableDialogueLines,
  exportDialogueScript,
  formatDialogueScriptMarkdown,
} from '../frontend/src/adv/script_export.js';
import { createFxElement, FX_TYPES } from '../frontend/src/adv/sprite_fx.js';

test('buildScriptExportFilename handles empty, forbidden chars, truncation, and fallback', () => {
  assert.equal(buildScriptExportFilename(null), 'dialogue-script.md');
  assert.equal(buildScriptExportFilename(undefined), 'dialogue-script.md');
  assert.equal(buildScriptExportFilename('   '), 'dialogue-script.md');
  assert.equal(buildScriptExportFilename('<>:"/\\|?*...---'), 'dialogue-script.md');
  assert.equal(buildScriptExportFilename('  My: "Visual/Novel"   Chapter 1?  '), 'My-Visual-Novel-Chapter-1-script.md');

  const longTitle = `${'a'.repeat(63)}.${'b'.repeat(10)}`;
  const filename = buildScriptExportFilename(longTitle);
  assert.equal(filename, `${'a'.repeat(63)}-script.md`);
});

test('countExportableDialogueLines ignores invalid entries and blank lines', () => {
  assert.equal(countExportableDialogueLines(null), 0);
  assert.equal(countExportableDialogueLines(undefined), 0);
  assert.equal(countExportableDialogueLines([]), 0);
  assert.equal(
    countExportableDialogueLines([
      null,
      'bad',
      { role: 'system', content: 'ignored' },
      { role: 'user', content: '   ' },
      { role: 'user', text: '你好' },
      { role: 'assistant', lines: [null, { zh: '  ', ja: '' }, { zh: '第一句', ja: '1' }, { ja: '二番目' }] },
      { role: 'assistant', content: '第三句' },
    ]),
    4,
  );
});

test('formatDialogueScriptMarkdown sanitizes HTML, formats timestamps, and marks favorites', () => {
  let favCalls = 0;
  const md = formatDialogueScriptMarkdown({
    sessionId: 's1',
    sessionTitle: '  <script>alert(1)</script>\nTitle  ',
    characterName: '  Alice\t\nBob ',
    userName: '',
    exportedAt: '2026-01-02T03:04:05Z',
    favorites: { has: (key) => Boolean(key) && ++favCalls === 1 },
    messages: [
      { role: 'user', content: 'Hello\r\n<b>world</b>\u0007' },
      {
        role: 'assistant',
        serverMessageId: 10,
        lines: [
          { index: 0, zh: '早上好', ja: 'おはようございます\nお元気ですか' },
          { index: 1, zh: '同文', ja: '同文' },
        ],
      },
    ],
  });

  assert.match(md, /^# &lt;script&gt;alert\(1\)&lt;\/script&gt; Title\n/);
  assert.match(md, /> 角色：Alice Bob · 导出时间：2026-01-02 03:04:05 UTC · 共 3 句/);
  assert.match(md, /\*\*玩家\*\*: Hello\n&lt;b&gt;world&lt;\/b&gt;/);
  assert.match(md, /\*\*Alice Bob\*\* ★: 早上好\n> おはようございます\n> お元気ですか/);
  assert.match(md, /\*\*Alice Bob\*\*: 同文\n$/);
});

test('formatDialogueScriptMarkdown handles Date, numeric, non-ISO, and invalid exportedAt', () => {
  const fromDate = formatDialogueScriptMarkdown({ exportedAt: new Date('2026-05-06T07:08:09.000Z') });
  assert.match(fromDate, /导出时间：2026-05-06 07:08:09 UTC/);

  const fromNum = formatDialogueScriptMarkdown({ exportedAt: Date.UTC(2026, 0, 1, 0, 0, 0) });
  assert.match(fromNum, /导出时间：2026-01-01 00:00:00 UTC/);

  const fromCustom = formatDialogueScriptMarkdown({ exportedAt: 'custom <label>' });
  assert.match(fromCustom, /导出时间：custom &lt;label&gt;/);

  const fromInvalid = formatDialogueScriptMarkdown({ exportedAt: new Date('invalid') });
  assert.equal(fromInvalid.includes('导出时间：'), false);
});

test('exportDialogueScript handles empty sessions, liveMessage dedupe, and cleanup on click error', () => {
  const toasts = [];
  const emptyRes = exportDialogueScript({
    session: { id: 's1', messages: [] },
    onToast: (msg, type) => toasts.push({ msg, type }),
  });
  assert.deepEqual(emptyRes, { exported: false, reason: 'empty', filename: '', markdown: '' });
  assert.deepEqual(toasts, [{ msg: '当前会话暂无可导出的对话', type: 'info' }]);

  const events = [];
  const fakeLink = {
    href: '',
    download: '',
    click() {
      events.push('click');
      throw new Error('click blocked');
    },
    remove() {
      events.push('remove');
    },
  };
  const fakeDoc = {
    body: {
      appendChild(el) {
        events.push(`append:${el === fakeLink}`);
      },
    },
    createElement(tag) {
      assert.equal(tag, 'a');
      return fakeLink;
    },
  };
  const fakeUrlApi = {
    createObjectURL(blob) {
      events.push(`createObjectURL:${blob.type}`);
      return 'blob:fake-1';
    },
    revokeObjectURL(url) {
      events.push(`revoke:${url}`);
      throw new Error('ignore revoke error');
    },
  };
  class FakeBlob {
    constructor(parts, opts) {
      this.parts = parts;
      this.type = opts.type;
    }
  }

  assert.throws(
    () =>
      exportDialogueScript({
        doc: fakeDoc,
        urlApi: fakeUrlApi,
        BlobClass: FakeBlob,
        session: {
          id: 's1',
          title: 'Episode 1',
          hasMoreHistory: true,
          messages: [{ id: 'm1', role: 'user', content: 'Hi' }],
        },
        liveMessage: { id: 'm1', role: 'user', content: 'Duplicate' },
        revokeDelayMs: 0,
      }),
    /click blocked/,
  );

  assert.deepEqual(events, [
    'createObjectURL:text/markdown;charset=utf-8',
    'append:true',
    'click',
    'remove',
    'revoke:blob:fake-1',
  ]);
});

test('exportDialogueScript appends unique liveMessage and emits success toast', () => {
  const toasts = [];
  const revoked = [];
  const fakeLink = { href: '', download: '', click() {}, remove() {} };
  const res = exportDialogueScript({
    doc: { body: { appendChild() {} }, createElement: () => fakeLink },
    urlApi: { createObjectURL: () => 'blob:ok', revokeObjectURL: (u) => revoked.push(u) },
    BlobClass: class { constructor(parts) { this.parts = parts; } },
    session: { id: 's2', title: 'Test', messages: [{ id: 'm1', role: 'user', content: 'One' }] },
    liveMessage: { id: 'm2', role: 'assistant', content: 'Two' },
    exportedAt: '2026-01-01T00:00:00Z',
    revokeDelayMs: 0,
    onToast: (msg, type) => toasts.push({ msg, type }),
  });

  assert.equal(res.exported, true);
  assert.equal(res.filename, 'Test-script.md');
  assert.match(res.markdown, /共 2 句/);
  assert.deepEqual(revoked, ['blob:ok']);
  assert.deepEqual(toasts, [{ msg: '已导出对话剧本', type: 'success' }]);
});

test('sprite_fx createFxElement returns null for invalid types and builds SVG element for valid types', () => {
  let created = 0;
  const mockDoc = {
    createElement(tag) {
      created += 1;
      return { tagName: tag.toUpperCase(), className: '', innerHTML: '' };
    },
  };

  assert.equal(createFxElement('unknown', mockDoc), null);
  assert.equal(createFxElement('', mockDoc), null);
  assert.equal(createFxElement(null, mockDoc), null);
  assert.equal(created, 0);

  assert.deepEqual(
    [...FX_TYPES],
    ['sweat', 'anger', 'heart', 'sparkle', 'question', 'exclamation'],
  );

  for (const type of FX_TYPES) {
    const el = createFxElement(type, mockDoc);
    assert.ok(el);
    assert.equal(el.className, `adv-fx-mark adv-fx-${type}`);
    assert.match(el.innerHTML, /<svg\b/);
    assert.match(el.innerHTML, /adv-fx-svg/);
  }
});
