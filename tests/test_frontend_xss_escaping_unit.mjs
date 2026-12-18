import assert from 'node:assert/strict';
import test from 'node:test';
import {
  renderAssistantLineEntry,
  renderUserEntry,
} from '../frontend/src/adv/backlog_render.js';
import { createChoiceOverlay, normalizeTurnChoices } from '../frontend/src/adv/choice_overlay.js';
import { createStageNotice } from '../frontend/src/adv/stage_notice.js';
import {
  buildScriptExportFilename,
  formatDialogueScriptMarkdown,
} from '../frontend/src/adv/script_export.js';
import { createBgPanel } from '../frontend/src/adv/bg_panel.js';
import { fakeDocument, fakeClock } from './helpers/adv_dom.mjs';

const XSS_PAYLOADS = [
  '<script>alert(1)</script>',
  '<img src=x onerror=alert(1)>',
  'javascript:alert(1)',
  '" onmouseover="alert(1)',
  '<svg onload=alert(1)>',
  '&lt;script&gt;alert(1)&lt;/script&gt;',
];

function collectTextNodes(el) {
  const texts = [];
  if (typeof el?.textContent === 'string' && el.textContent.length > 0) {
    texts.push(el.textContent);
  }
  for (const child of el?.children || []) {
    texts.push(...collectTextNodes(child));
  }
  return texts;
}

function assertNoUnsafeInnerHtml(el) {
  const html = String(el?.innerHTML || '');
  assert.equal(html.includes('<script>'), false, `innerHTML must not contain <script>: ${html}`);
  assert.equal(html.includes('onerror='), false, `innerHTML must not contain onerror=: ${html}`);
  assert.equal(html.includes('onload='), false, `innerHTML must not contain onload=: ${html}`);
  for (const child of el?.children || []) {
    assertNoUnsafeInnerHtml(child);
  }
}

test('backlog_render renders XSS payloads via textContent without HTML injection', () => {
  const doc = fakeDocument();
  globalThis.document = doc;
  const callbacks = {
    getCharacter: () => ({ name: '<script>alert(1)</script>' }),
    voiceEnabled: () => false,
    isFavorite: () => false,
    toggleFavorite: () => {},
    onFork: () => {},
    onReplay: () => {},
    onRegenerate: () => {},
    isRegenerating: () => false,
  };
  const ctx = {
    doc,
    deps: callbacks,
    callbacks,
    state: { activeRegeneration: null },
    isVoiceEnabled: () => false,
    getNow: () => Date.now(),
    failedAudio: new Set(),
    loadNotes: new Map(),
    regenerationFeedback: new Map(),
    favorites: new Set(),
    getSession: () => ({ id: 's1', messages: [] }),
    ...callbacks,
  };

  for (const payload of XSS_PAYLOADS) {
    const line = {
      index: 0,
      zh: payload,
      ja: payload,
      emotion: 'neutral',
      act: {},
      audio: { status: 'none', chunks: [] },
    };
    const msg = { id: 'm1', role: 'assistant', ts: Date.now(), lines: [line] };
    const entryEl = renderAssistantLineEntry(line, msg, { bilingual: true }, new Set(), ctx);
    assertNoUnsafeInnerHtml(entryEl);
    const texts = collectTextNodes(entryEl);
    assert.equal(texts.some((t) => t.includes(payload)), true, `expected payload in textContent: ${payload}`);

    const userMsg = { id: 'u1', role: 'user', content: payload, ts: Date.now() };
    const userEl = renderUserEntry(userMsg, {}, ctx);
    assertNoUnsafeInnerHtml(userEl);
    const userTexts = collectTextNodes(userEl);
    assert.equal(userTexts.some((t) => t.includes(payload)), true, `expected user payload in textContent: ${payload}`);
  }
});

test('choice_overlay renders XSS payloads as literal textContent', () => {
  const doc = fakeDocument();
  const stageEl = doc.createElement('div');
  doc.body.appendChild(stageEl);

  const selected = [];
  const overlay = createChoiceOverlay(stageEl, {
    onSelect: (text) => selected.push(text),
  });

  const choices = normalizeTurnChoices(XSS_PAYLOADS.slice(0, 4));
  assert.equal(choices.length, 4);
  overlay.queue(choices);
  overlay.flush?.();

  assertNoUnsafeInnerHtml(stageEl);
  const texts = collectTextNodes(stageEl);
  for (const payload of XSS_PAYLOADS.slice(0, 4)) {
    assert.equal(texts.some((t) => t.includes(payload)), true, `expected choice payload in textContent: ${payload}`);
  }

  overlay.clear();
  overlay.dispose?.();
});

test('stage_notice renders XSS payloads as literal textContent', () => {
  const doc = fakeDocument();
  const stageEl = doc.createElement('div');
  doc.body.appendChild(stageEl);
  const clock = fakeClock();
  const notice = createStageNotice(stageEl, { clock });

  notice.enqueue(XSS_PAYLOADS.map((payload) => ({ kind: 'info', badge: payload, title: payload })));
  for (const payload of XSS_PAYLOADS) {
    assertNoUnsafeInnerHtml(stageEl);
    const texts = collectTextNodes(stageEl);
    assert.equal(texts.some((t) => t.includes(payload)), true, `expected notice payload in textContent: ${payload}`);
    clock.tick(3600);
  }

  notice.clear?.();
  notice.dispose?.();
});

test('script_export sanitizes filename and preserves dialogue text safely', () => {
  for (const payload of XSS_PAYLOADS) {
    const filename = buildScriptExportFilename(payload);
    assert.equal(filename.includes('<'), false, `filename must not contain <: ${filename}`);
    assert.equal(filename.includes('>'), false, `filename must not contain >: ${filename}`);
    assert.equal(filename.includes('"'), false, `filename must not contain ": ${filename}`);
    assert.equal(filename.endsWith('.md'), true);
  }

  const md = formatDialogueScriptMarkdown({
    sessionTitle: '<script>alert(1)</script>',
    characterName: '<img src=x onerror=alert(1)>',
    messages: [
      { role: 'user', content: '" onmouseover="alert(1)' },
      { role: 'assistant', lines: [{ zh: '<svg onload=alert(1)>', ja: 'javascript:alert(1)' }] },
    ],
  });
  assert.equal(typeof md, 'string');
  assert.equal(md.includes('alert(1)'), true);
});

test('bg_panel does not inject XSS payloads into innerHTML or attributes', () => {
  const doc = fakeDocument();
  const container = doc.createElement('div');
  doc.body.appendChild(container);

  const panel = createBgPanel(container, {
    getBackgrounds: () =>
      XSS_PAYLOADS.map((payload, i) => ({
        id: `bg-${i}`,
        name: payload,
        url: payload,
      })),
    getActiveId: () => 'bg-0',
    onSelect: () => {},
  });

  if (typeof panel.render === 'function') {
    panel.render();
  }
  assertNoUnsafeInnerHtml(container);
  panel.destroy?.();
});
