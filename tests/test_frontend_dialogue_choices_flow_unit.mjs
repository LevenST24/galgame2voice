import test from 'node:test';
import assert from 'node:assert/strict';

import {
  createChoiceOverlay,
  normalizeTurnChoices,
  MIN_TURN_CHOICES,
  MAX_TURN_CHOICES,
  MAX_CHOICE_TEXT_LENGTH,
} from '../frontend/src/adv/choice_overlay.js';

function createFakeElement(tagName, ownerDocument) {
  const attrs = new Map();
  const listeners = new Map();
  const el = {
    tagName: String(tagName || 'div').toUpperCase(),
    ownerDocument,
    className: '',
    type: '',
    hidden: false,
    textContent: '',
    dataset: {},
    children: [],
    parentNode: null,
    onclick: null,
    setAttribute(name, value) {
      attrs.set(String(name), String(value));
    },
    getAttribute(name) {
      return attrs.has(String(name)) ? attrs.get(String(name)) : null;
    },
    appendChild(child) {
      child.parentNode = el;
      el.children.push(child);
      return child;
    },
    replaceChildren(...nodes) {
      for (const child of el.children) child.parentNode = null;
      el.children = [];
      for (const node of nodes) el.appendChild(node);
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    remove() {
      if (el.parentNode) {
        el.parentNode.children = el.parentNode.children.filter((c) => c !== el);
        el.parentNode = null;
      }
    },
    click() {
      let stopped = false;
      const event = {
        stopPropagation() {
          stopped = true;
        },
      };
      el.onclick?.(event);
      if (!stopped) {
        for (const fn of listeners.get('click') || []) {
          fn(event);
        }
      }
    },
  };
  return el;
}

function createFakeStage() {
  const doc = {
    activeElement: null,
    createElement(tag) {
      return createFakeElement(tag, doc);
    },
  };
  const stage = createFakeElement('div', doc);
  return { stage, doc };
}

test('normalizeTurnChoices enforces 2..4 unique trimmed choices capped at 80 chars', () => {
  assert.deepEqual(normalizeTurnChoices(null), []);
  assert.deepEqual(normalizeTurnChoices(['only one']), []);
  assert.deepEqual(normalizeTurnChoices(['  ', '', 123, 'valid']), []);

  const longChoice = 'A'.repeat(MAX_CHOICE_TEXT_LENGTH + 20);
  const normalized = normalizeTurnChoices([
    '  First  ',
    'First',
    'Second',
    longChoice,
    'Fourth',
    'Fifth',
  ]);
  assert.equal(normalized.length, MAX_TURN_CHOICES);
  assert.equal(normalized[0], 'First');
  assert.equal(normalized[1], 'Second');
  assert.equal(normalized[2].length, MAX_CHOICE_TEXT_LENGTH);
  assert.equal(normalized[3], 'Fourth');
  assert.equal(MIN_TURN_CHOICES, 2);
});

test('createChoiceOverlay renders buttons, locks selection on click, and resets state', () => {
  const { stage } = createFakeStage();
  const selected = [];
  const overlay = createChoiceOverlay(stage, {
    onSelect: (text) => selected.push(text),
  });

  assert.equal(overlay.isVisible(), false);
  assert.deepEqual(overlay.choices, []);

  const shown = overlay.show(['Go left', 'Go right', 'Wait']);
  assert.equal(shown, true);
  assert.equal(overlay.isVisible(), true);
  assert.deepEqual(overlay.choices, ['Go left', 'Go right', 'Wait']);

  const container = overlay.element;
  assert.ok(container);
  assert.equal(container.className, 'adv-choices');
  assert.equal(container.getAttribute('role'), 'group');
  assert.equal(container.hidden, false);
  assert.equal(container.children.length, 3);
  assert.equal(container.children[0].textContent, '1. Go left');
  assert.equal(container.children[1].getAttribute('data-choice-index'), '1');

  // Clicking once selects and immediately locks/clears the overlay
  const secondBtn = container.children[1];
  secondBtn.click();
  assert.deepEqual(selected, ['Go right']);
  assert.equal(overlay.isVisible(), false);
  assert.deepEqual(overlay.choices, []);
  assert.equal(container.hidden, true);
  assert.equal(container.children.length, 0);

  // Subsequent click on stale button reference does not double-fire
  secondBtn.click();
  assert.deepEqual(selected, ['Go right']);
});

test('createChoiceOverlay handleKey supports 1..4 outside typing elements and ignores modifiers', () => {
  const { stage, doc } = createFakeStage();
  const selected = [];
  const overlay = createChoiceOverlay(stage, {
    onSelect: (text) => selected.push(text),
  });

  overlay.show(['Ask', 'Leave']);

  // Typing element blocks key selection
  const input = doc.createElement('input');
  assert.equal(overlay.handleKey({ key: '1', target: input }), false);
  doc.activeElement = doc.createElement('textarea');
  assert.equal(overlay.handleKey({ key: '1' }), false);
  doc.activeElement = null;

  // Modifier / composing / out-of-range keys are ignored
  assert.equal(overlay.handleKey({ key: '1', ctrlKey: true }), false);
  assert.equal(overlay.handleKey({ key: '1', isComposing: true }), false);
  assert.equal(overlay.handleKey({ key: '3' }), false);
  assert.equal(overlay.handleKey({ key: '0' }), false);

  // Valid key '2' selects second choice and prevents default
  let prevented = false;
  let stopped = false;
  const handled = overlay.handleKey({
    key: '2',
    preventDefault() { prevented = true; },
    stopPropagation() { stopped = true; },
  });
  assert.equal(handled, true);
  assert.equal(prevented, true);
  assert.equal(stopped, true);
  assert.deepEqual(selected, ['Leave']);
  assert.equal(overlay.isVisible(), false);
});

test('createChoiceOverlay queue/flush, clear cancellation, and dispose lifecycle', () => {
  const { stage } = createFakeStage();
  const overlay = createChoiceOverlay(stage);

  // Queue and cancel via flush(false)
  assert.equal(overlay.queue(['A', 'B']), true);
  assert.equal(overlay.isVisible(), false);
  assert.equal(overlay.flush(false), false);
  assert.equal(overlay.isVisible(), false);
  assert.equal(overlay.flush(true), false);

  // Queue and flush(true)
  assert.equal(overlay.queue(['X', 'Y']), true);
  assert.equal(overlay.flush(true), true);
  assert.equal(overlay.isVisible(), true);
  assert.deepEqual(overlay.choices, ['X', 'Y']);

  // Clear resets state
  overlay.clear();
  assert.equal(overlay.isVisible(), false);
  assert.deepEqual(overlay.choices, []);

  // Dispose removes element and blocks future operations
  overlay.dispose();
  assert.equal(overlay.element, null);
  assert.equal(overlay.show(['One', 'Two']), false);
  assert.equal(overlay.queue(['One', 'Two']), false);
  assert.equal(overlay.handleKey({ key: '1' }), false);
});
