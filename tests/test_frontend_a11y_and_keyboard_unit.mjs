import test from 'node:test';
import assert from 'node:assert/strict';

import { decide } from '../frontend/src/adv/shortcuts.js';
import { createQuickMenu } from '../frontend/src/adv/quick_menu.js';
import { createChoiceOverlay } from '../frontend/src/adv/choice_overlay.js';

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
    dispatchEvent(event) {
      const list = listeners.get(event.type) || [];
      for (const fn of [...list]) fn(event);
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

test('shortcuts.js Escape precedence and repeat suppression', () => {
  assert.equal(decide({ type: 'keydown', key: 'Escape' }, { overlayOpen: true, hidden: true }), 'close_overlay');
  assert.equal(decide({ type: 'keydown', key: 'Escape' }, { overlayOpen: false, hidden: true }), 'unhide');
  assert.equal(decide({ type: 'keydown', key: 'Escape' }, { overlayOpen: false, hidden: false }), 'stop');

  let prevented = false;
  const repeatRes = decide(
    { type: 'keydown', key: 'Escape', repeat: true, preventDefault() { prevented = true; } },
    { overlayOpen: true },
  );
  assert.equal(repeatRes, null);
  assert.equal(prevented, true);
});

test('shortcuts.js F5, Enter/Space, and input/IME suppression invariants', () => {
  assert.equal(decide({ type: 'keydown', key: 'F5' }, { stageFocused: true, inInput: false }), 'log');
  assert.equal(decide({ type: 'keydown', key: 'F5' }, { stageFocused: false, inInput: false }), null);

  assert.equal(decide({ type: 'keydown', key: 'Enter' }, { inInput: false, overlayOpen: false }), 'advance');
  assert.equal(decide({ type: 'keydown', key: ' ' }, { inInput: false, overlayOpen: false, hidden: true }), 'unhide');
  assert.equal(decide({ type: 'keydown', key: 'Enter' }, { inInput: true }), null);
  assert.equal(decide({ type: 'keydown', key: ' ' }, { overlayOpen: true }), null);

  for (const key of ['a', 'f', 'r', 'h', 'F6', 'F7', 'F9']) {
    assert.equal(decide({ type: 'keydown', key }, { inInput: true }), null, `${key} should be suppressed in input`);
    assert.equal(decide({ type: 'keydown', key, isComposing: true }, { inInput: false }), null, `${key} should be suppressed during IME`);
  }
});

test('shortcuts.js Control hold-skip and blur release invariants', () => {
  assert.equal(decide({ type: 'keydown', key: 'Control' }, { overlayOpen: false, inInput: false }), 'skip-hold-start');
  assert.equal(decide({ type: 'keydown', key: 'Control', repeat: true }, { overlayOpen: false, inInput: false }), null);
  assert.equal(decide({ type: 'keydown', key: 'Control' }, { overlayOpen: true, inInput: false }), null);
  assert.equal(decide({ type: 'keyup', key: 'Control' }, { inInput: false }), 'skip-hold-end');
  assert.equal(decide({ type: 'blur' }, {}), 'skip-hold-end');
});

test('quick_menu.js ARIA attributes, toggle state, and pointer focus return', () => {
  const prevDoc = globalThis.document;
  const doc = makeFakeDocument();
  globalThis.document = doc;
  try {
    const stage = doc.createElement('div');
    let stageFocused = 0;
    stage.focus = () => { stageFocused += 1; };

    const qm = createQuickMenu(stage);
    const nav = qm.element;
    assert.equal(nav.getAttribute('aria-label'), '快捷操作菜单');

    const track = nav.children[0];
    const autoBtn = track.children.find((b) => b.dataset?.action === 'auto');
    const skipBtn = track.children.find((b) => b.dataset?.action === 'skip');
    assert.ok(autoBtn && skipBtn);
    assert.equal(autoBtn.getAttribute('aria-pressed'), 'false');
    assert.equal(skipBtn.getAttribute('aria-pressed'), 'false');

    // Decorative SVG icon is hidden from screen readers
    assert.equal(autoBtn.children[0].getAttribute('aria-hidden'), 'true');

    qm.setToggle('auto', true);
    assert.equal(autoBtn.getAttribute('aria-pressed'), 'true');
    qm.setToggle('auto', false);
    assert.equal(autoBtn.getAttribute('aria-pressed'), 'false');

    // Pointer click (detail > 0) returns focus to .adv-stage
    autoBtn.closest = (sel) => (sel === '.adv-stage' ? stage : null);
    doc.activeElement = autoBtn;
    autoBtn.dispatchEvent({ type: 'click', detail: 1, stopPropagation() {} });
    assert.equal(stageFocused, 1);

    // Keyboard click (detail === 0) keeps focus on the button
    autoBtn.dispatchEvent({ type: 'click', detail: 0, stopPropagation() {} });
    assert.equal(stageFocused, 1);

    qm.destroy();
  } finally {
    globalThis.document = prevDoc;
  }
});

test('choice_overlay.js ARIA role/hidden state and 1..4 keyboard selection invariants', () => {
  const doc = makeFakeDocument();
  const stage = doc.createElement('div');
  const selected = [];
  const overlay = createChoiceOverlay(stage, { onSelect: (txt) => selected.push(txt) });

  assert.equal(overlay.show(['选项一', '选项二']), true);
  assert.equal(overlay.element.getAttribute('role'), 'group');
  assert.equal(overlay.element.hidden, false);

  // Typing in an input suppresses 1..4 shortcut
  const inputEl = doc.createElement('input');
  assert.equal(overlay.handleKey({ key: '1', target: inputEl }), false);
  assert.equal(selected.length, 0);

  // Modifier keys and IME composition suppress 1..4 shortcut
  assert.equal(overlay.handleKey({ key: '1', ctrlKey: true }), false);
  assert.equal(overlay.handleKey({ key: '1', isComposing: true }), false);

  // Valid digit selects choice and hides overlay
  let prevented = false;
  let stopped = false;
  assert.equal(
    overlay.handleKey({
      key: '2',
      preventDefault() { prevented = true; },
      stopPropagation() { stopped = true; },
    }),
    true,
  );
  assert.equal(prevented, true);
  assert.equal(stopped, true);
  assert.deepEqual(selected, ['选项二']);
  assert.equal(overlay.isVisible(), false);
  assert.equal(overlay.element.hidden, true);

  overlay.dispose();
});
