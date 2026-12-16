import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { createQuickMenu } from '../frontend/src/adv/quick_menu.js';
import { createChoiceOverlay } from '../frontend/src/adv/choice_overlay.js';
import { decide } from '../frontend/src/adv/shortcuts.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '..');

function hasRawPlaceholder(text) {
  return /\{\{.*?\}\}|\$\{.*?\}|\bundefined\b|\bnull\b|\[object Object\]/.test(String(text || ''));
}

function makeFakeElement(tagName = 'div') {
  const attrs = new Map();
  const children = [];
  const listeners = new Map();
  const el = {
    tagName: tagName.toUpperCase(),
    className: '',
    textContent: '',
    innerHTML: '',
    title: '',
    hidden: false,
    disabled: false,
    type: '',
    dataset: {},
    classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
    children,
    ownerDocument: null,
    setAttribute(k, v) {
      attrs.set(k, String(v));
    },
    getAttribute(k) {
      return attrs.has(k) ? attrs.get(k) : null;
    },
    appendChild(child) {
      children.push(child);
      child.parentNode = el;
      return child;
    },
    removeChild(child) {
      const idx = children.indexOf(child);
      if (idx >= 0) children.splice(idx, 1);
      child.parentNode = null;
      return child;
    },
    replaceChildren(...next) {
      children.length = 0;
      for (const c of next) el.appendChild(c);
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const list = listeners.get(type);
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx >= 0) list.splice(idx, 1);
    },
    closest() {
      return null;
    },
    remove() {},
    focus() {},
  };
  return el;
}

function makeFakeDocument() {
  const doc = {
    activeElement: null,
    createElement(tag) {
      const el = makeFakeElement(tag);
      el.ownerDocument = doc;
      return el;
    },
  };
  return doc;
}

test('frontend/index.html declares zh-CN document language', () => {
  const html = fs.readFileSync(path.join(repoRoot, 'frontend/index.html'), 'utf8');
  assert.match(html, /<html[^>]*\blang=["']zh-CN["']/i);
});

test('voice.js configures zh-CN speech recognition locale', () => {
  const voiceSrc = fs.readFileSync(path.join(repoRoot, 'frontend/src/voice.js'), 'utf8');
  assert.match(voiceSrc, /\.lang\s*=\s*['"]zh-CN['"]/);
});

test('quick_menu.js renders complete localized labels and titles without raw placeholders', () => {
  const prevDoc = globalThis.document;
  const doc = makeFakeDocument();
  globalThis.document = doc;
  try {
    const container = doc.createElement('div');
    const qm = createQuickMenu(container);
    const nav = qm.element;
    assert.equal(nav.tagName, 'NAV');
    const navLabel = nav.getAttribute('aria-label');
    assert.ok(navLabel && navLabel.trim().length > 0);
    assert.equal(hasRawPlaceholder(navLabel), false);

    const track = nav.children[0];
    assert.ok(track && track.children.length >= 6);
    for (const btn of track.children) {
      assert.equal(btn.tagName, 'BUTTON');
      assert.ok(btn.title && btn.title.trim().length > 0, `button ${btn.dataset?.action} missing title`);
      assert.equal(hasRawPlaceholder(btn.title), false);
      const textSpan = btn.children[1];
      assert.ok(textSpan && textSpan.textContent.trim().length > 0, `button ${btn.dataset?.action} missing label`);
      assert.equal(hasRawPlaceholder(textSpan.textContent), false);
    }

    qm.setModelStatus('ok', '已就绪');
    const statusBtn = track.children.find((b) => b.dataset?.action === 'model_status');
    assert.ok(statusBtn);
    assert.match(statusBtn.getAttribute('aria-label') || '', /就绪/);
    assert.equal(hasRawPlaceholder(statusBtn.getAttribute('aria-label')), false);

    qm.destroy();
  } finally {
    globalThis.document = prevDoc;
  }
});

test('choice_overlay.js renders localized group label and numbered choices without raw placeholders', () => {
  const doc = makeFakeDocument();
  const stage = doc.createElement('div');
  const overlay = createChoiceOverlay(stage);
  const shown = overlay.show(['继续前进', '调查房间']);
  assert.equal(shown, true);

  const el = overlay.element;
  assert.ok(el);
  const groupLabel = el.getAttribute('aria-label');
  assert.ok(groupLabel && groupLabel.trim().length > 0);
  assert.equal(hasRawPlaceholder(groupLabel), false);

  assert.equal(el.children.length, 2);
  assert.equal(el.children[0].textContent, '1. 继续前进');
  assert.equal(el.children[1].textContent, '2. 调查房间');
  for (const btn of el.children) {
    assert.equal(hasRawPlaceholder(btn.textContent), false);
  }
  overlay.dispose();
});

test('shortcuts.js swap_languages shortcut respects subtitleNone, inInput, and composing', () => {
  assert.equal(decide({ type: 'keydown', key: 'x' }, { inInput: false, subtitleNone: false }), 'swap_languages');
  assert.equal(decide({ type: 'keydown', key: 'X' }, { inInput: false, subtitleNone: false }), 'swap_languages');
  assert.equal(decide({ type: 'keydown', key: 'x' }, { inInput: false, subtitleNone: true }), null);
  assert.equal(decide({ type: 'keydown', key: 'x' }, { inInput: true, subtitleNone: false }), null);
  assert.equal(decide({ type: 'keydown', key: 'x', isComposing: true }, { inInput: false, subtitleNone: false }), null);
  assert.equal(decide({ type: 'keydown', key: 'x', ctrlKey: true }, { inInput: false, subtitleNone: false }), null);
});
