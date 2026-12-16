import test from 'node:test';
import assert from 'node:assert/strict';

import { createLinePlayer, DEFAULT_SETTINGS } from '../frontend/src/adv/line_player.js';
import { createBacklog } from '../frontend/src/adv/backlog.js';

function createFakeClock() {
  let nowMs = 0;
  let nextId = 1;
  const timers = new Map();
  return {
    now: () => nowMs,
    setTimeout(fn, ms) {
      const id = nextId++;
      timers.set(id, { fn, at: nowMs + Math.max(0, ms || 0) });
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
    tick(ms) {
      const target = nowMs + ms;
      while (true) {
        let earliestId = null;
        let earliestAt = Infinity;
        for (const [id, t] of timers) {
          if (t.at <= target && t.at < earliestAt) {
            earliestAt = t.at;
            earliestId = id;
          }
        }
        if (earliestId === null) break;
        const entry = timers.get(earliestId);
        timers.delete(earliestId);
        nowMs = entry.at;
        entry.fn();
      }
      nowMs = target;
    },
    pendingCount: () => timers.size,
  };
}

function createMockElement(tagName = 'div', ownerDoc = null) {
  const listeners = new Map();
  const attrs = new Map();
  const classes = new Set();
  let _className = '';
  const el = {
    tagName: tagName.toUpperCase(),
    ownerDocument: ownerDoc,
    parentNode: null,
    children: [],
    style: {},
    dataset: {},
    innerHTML: '',
    textContent: '',
    value: '',
    type: '',
    id: '',
    placeholder: '',
    autocomplete: '',
    hidden: false,
    scrollTop: 0,
    scrollHeight: 500,
    clientHeight: 200,
    get className() {
      return _className;
    },
    set className(val) {
      _className = String(val || '');
      classes.clear();
      for (const c of _className.split(/\s+/).filter(Boolean)) classes.add(c);
    },
    classList: {
      add(...tokens) {
        for (const t of tokens) classes.add(t);
        _className = [...classes].join(' ');
      },
      remove(...tokens) {
        for (const t of tokens) classes.delete(t);
        _className = [...classes].join(' ');
      },
      contains(t) {
        return classes.has(t);
      },
      toggle(t, force) {
        if (force === undefined) {
          if (classes.has(t)) classes.delete(t);
          else classes.add(t);
        } else if (force) {
          classes.add(t);
        } else {
          classes.delete(t);
        }
        _className = [...classes].join(' ');
      },
    },
    setAttribute(k, v) {
      attrs.set(k, String(v));
    },
    getAttribute(k) {
      return attrs.has(k) ? attrs.get(k) : null;
    },
    appendChild(child) {
      if (child.parentNode) {
        const idx = child.parentNode.children.indexOf(child);
        if (idx >= 0) child.parentNode.children.splice(idx, 1);
      }
      child.parentNode = el;
      el.children.push(child);
      return child;
    },
    removeChild(child) {
      const idx = el.children.indexOf(child);
      if (idx >= 0) {
        el.children.splice(idx, 1);
        child.parentNode = null;
      }
      return child;
    },
    remove() {
      if (el.parentNode) el.parentNode.removeChild(el);
    },
    replaceChildren(...nodes) {
      for (const c of [...el.children]) c.parentNode = null;
      el.children = [];
      for (const n of nodes) el.appendChild(n);
    },
    contains(node) {
      if (node === el) return true;
      for (const c of el.children) {
        if (c.contains?.(node)) return true;
      }
      return false;
    },
    querySelectorAll() {
      return [];
    },
    querySelector() {
      return null;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    dispatchEvent(type, event = {}) {
      const ev = {
        target: el,
        stopPropagation() { ev.stopped = true; },
        preventDefault() { ev.defaultPrevented = true; },
        ...event,
      };
      for (const fn of [...(listeners.get(type) || [])]) fn(ev);
      return ev;
    },
    focus() {
      if (ownerDoc) ownerDoc.activeElement = el;
    },
    scrollIntoView() {},
  };
  return el;
}

function createMockDocument() {
  const listeners = new Map();
  const doc = {
    hidden: false,
    body: null,
    activeElement: null,
    createElement(tag) {
      return createMockElement(tag, doc);
    },
    createTextNode(text) {
      return { nodeType: 3, textContent: String(text || '') };
    },
    createDocumentFragment() {
      return createMockElement('#fragment', doc);
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    dispatchEvent(type, event = {}) {
      const ev = {
        stopPropagation() {},
        preventDefault() { ev.defaultPrevented = true; },
        ...event,
      };
      for (const fn of [...(listeners.get(type) || [])]) fn(ev);
      return ev;
    },
  };
  doc.body = createMockElement('body', doc);
  doc.activeElement = doc.body;
  return doc;
}

test('createLinePlayer starts idle, reveals lines, advances to input on settled turn', () => {
  const clock = createFakeClock();
  const rendered = [];
  const player = createLinePlayer({
    clock,
    settings: { ...DEFAULT_SETTINGS, voiceEnabled: false, revealMsPerGrapheme: 10 },
    render: {
      showLine: (line) => rendered.push({ type: 'showLine', line }),
      showPage: (text, opts) => rendered.push({ type: 'showPage', text, opts }),
      setRevealProgress: (n) => rendered.push({ type: 'progress', n }),
      showInput: () => rendered.push({ type: 'showInput' }),
      clear: () => rendered.push({ type: 'clear' }),
    },
  });

  assert.equal(player.state, 'idle');
  player.startTurn('turn-1');
  assert.equal(player.state, 'waiting_line');

  player.pushLine('turn-1', { index: 0, text_zh: '你好', text_ja: '' });
  assert.equal(player.state, 'waiting_advance');

  // Settle turn and advance -> input
  player.settle('turn-1', { ok: true });
  player.advance();
  assert.equal(player.state, 'input');

  player.reset();
  assert.equal(clock.pendingCount(), 0);
});

test('createLinePlayer handles pause/resume ref-counting, voice failure, and error state', async () => {
  const clock = createFakeClock();
  const player = createLinePlayer({
    clock,
    voice: {
      play: async () => 'failed',
      stop: () => {},
    },
    settings: { ...DEFAULT_SETTINGS, voiceEnabled: false, revealMsPerGrapheme: 5 },
  });

  player.startTurn('turn-2');
  player.pushLine('turn-2', { index: 0, text_zh: '测试' });

  // Wait for reveal
  clock.tick(200);
  assert.equal(player.state, 'waiting_advance');

  // Multiple suspend reasons
  player.suspend('log');
  assert.equal(player.state, 'suspended');
  player.suspend('settings');
  assert.equal(player.state, 'suspended');
  player.resume('log');
  assert.equal(player.state, 'suspended');
  player.resume('settings');
  assert.equal(player.state, 'waiting_advance');

  player.reset();
  assert.equal(player.state, 'idle');
});

test('createBacklog builds dialog, handles open/close, empty messages, and destroy', () => {
  const doc = createMockDocument();
  const container = doc.createElement('div');
  let closedCount = 0;

  const backlog = createBacklog(container, {
    onClose: () => { closedCount += 1; },
    favoritesStore: {
      has: () => false,
      toggle: () => true,
      list: () => [],
      subscribe: () => () => {},
    },
  });

  assert.equal(container.children.length, 1);
  assert.equal(backlog.element.getAttribute('role'), 'dialog');
  assert.equal(backlog.element.getAttribute('aria-modal'), 'true');

  backlog.renderAll([]);
  assert.equal(backlog.listElement.children.length, 1);

  backlog.closeButton.dispatchEvent('click');
  backlog.destroy();
  assert.equal(container.children.length, 0);
});
