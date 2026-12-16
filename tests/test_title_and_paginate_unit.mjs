import test from 'node:test';
import assert from 'node:assert/strict';

import { paginate, pairSubtitle } from '../frontend/src/adv/paginate.js';
import { formatHomeTime, createTitleScreen } from '../frontend/src/adv/title.js';

function createMockElement(tag, doc) {
  const attrs = new Map();
  const listeners = new Map();
  const children = [];
  let classNameValue = '';
  const classSet = new Set();

  const el = {
    tagName: tag.toUpperCase(),
    ownerDocument: doc,
    children,
    dataset: {},
    style: {},
    hidden: false,
    disabled: false,
    type: '',
    textContent: '',
    parentNode: null,
    get isConnected() {
      return Boolean(this.parentNode);
    },
    get className() {
      return classNameValue;
    },
    set className(val) {
      classNameValue = String(val ?? '');
      classSet.clear();
      for (const cls of classNameValue.split(/\s+/).filter(Boolean)) classSet.add(cls);
    },
    classList: {
      add(...names) {
        for (const n of names) classSet.add(n);
        classNameValue = Array.from(classSet).join(' ');
      },
      remove(...names) {
        for (const n of names) classSet.delete(n);
        classNameValue = Array.from(classSet).join(' ');
      },
      contains(name) {
        return classSet.has(name);
      },
      toggle(name, force) {
        const shouldAdd = force !== undefined ? Boolean(force) : !classSet.has(name);
        if (shouldAdd) classSet.add(name);
        else classSet.delete(name);
        classNameValue = Array.from(classSet).join(' ');
        return shouldAdd;
      },
    },
    setAttribute(name, value) {
      attrs.set(name, String(value));
      if (name === 'hidden') el.hidden = true;
    },
    getAttribute(name) {
      return attrs.has(name) ? attrs.get(name) : null;
    },
    removeAttribute(name) {
      attrs.delete(name);
      if (name === 'hidden') el.hidden = false;
    },
    appendChild(child) {
      child.parentNode = el;
      children.push(child);
      return child;
    },
    replaceChildren(...nodes) {
      children.length = 0;
      for (const n of nodes) el.appendChild(n);
    },
    remove() {
      if (!el.parentNode) return;
      const idx = el.parentNode.children.indexOf(el);
      if (idx >= 0) el.parentNode.children.splice(idx, 1);
      el.parentNode = null;
    },
    contains(target) {
      if (target === el) return true;
      return children.some(c => c.contains(target));
    },
    closest(selector) {
      if (!selector.startsWith('.')) return null;
      const cls = selector.slice(1);
      let cur = el;
      while (cur) {
        if (cur.classList?.contains(cls)) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
    querySelector(selector) {
      if (selector.startsWith('.')) {
        const cls = selector.slice(1);
        for (const c of children) {
          if (c.classList?.contains(cls)) return c;
          const found = c.querySelector?.(selector);
          if (found) return found;
        }
        return null;
      }
      const tagUpper = selector.toUpperCase();
      for (const c of children) {
        if (c.tagName === tagUpper) return c;
        const found = c.querySelector?.(selector);
        if (found) return found;
      }
      return null;
    },
    querySelectorAll(selector) {
      const out = [];
      const visit = node => {
        for (const c of node.children) {
          if (selector.startsWith('.')) {
            if (c.classList?.contains(selector.slice(1))) out.push(c);
          } else if (c.tagName === selector.toUpperCase()) {
            out.push(c);
          }
          visit(c);
        }
      };
      visit(el);
      return out;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    dispatchEvent(event) {
      for (const fn of listeners.get(event.type) || []) fn(event);
    },
    focus() {},
  };
  return el;
}

function createMockDocument() {
  const listeners = new Map();
  const doc = {
    hidden: false,
    createElement(tag) {
      return createMockElement(tag, doc);
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    dispatchEvent(event) {
      for (const fn of listeners.get(event.type) || []) fn(event);
    },
  };
  return doc;
}

test('paginate handles empty, non-function fits, and single-page inputs', () => {
  assert.deepEqual(paginate('', () => true), ['']);
  assert.deepEqual(paginate(null, () => true), ['']);
  assert.deepEqual(paginate('hello', null), ['hello']);
  assert.deepEqual(paginate('hello', s => s.length <= 10), ['hello']);
});

test('paginate prefers punctuation breaks, avoids orphan marks, and is lossless', () => {
  const text = '你好，世界！这是一个测试。';
  const pages = paginate(text, s => s.length <= 7);
  assert.equal(pages.join(''), text);
  assert.ok(pages.length >= 2);
  assert.equal(pages[0], '你好，世界！');
});

test('paginate force-splits long unbreakable runs by grapheme clusters without splitting emoji', () => {
  const text = '😀😁😂😃😄😅';
  const pages = paginate(text, s => Array.from(s).length <= 2);
  assert.equal(pages.join(''), text);
  assert.deepEqual(pages, ['😀😁', '😂😃', '😄😅']);

  // Single grapheme exceeding fits still makes forward progress
  const single = paginate('ab', () => false);
  assert.deepEqual(single, ['a', 'b']);
});

test('pairSubtitle preserves pageCount, is lossless, and respects fits/shares', () => {
  assert.deepEqual(pairSubtitle('Hello world', 1), ['Hello world']);
  assert.deepEqual(pairSubtitle('', 3), ['', '', '']);

  const sub = 'First clause, second clause. Third clause!';
  const pages = pairSubtitle(sub, 3, s => s.length <= 20, [0.3, 0.7]);
  assert.equal(pages.length, 3);
  assert.equal(pages.join(''), sub);
  assert.ok(pages.every(p => p.length <= 20));
});

test('formatHomeTime formats today, yesterday, weekday, same-year, and cross-year dates', () => {
  const now = new Date(2026, 4, 15, 14, 30); // 2026-05-15 14:30
  assert.equal(formatHomeTime(null, now), '');
  assert.equal(formatHomeTime('invalid-date', now), '');
  assert.equal(formatHomeTime(new Date(2026, 4, 15, 9, 5), now), '今天 09:05');
  assert.equal(formatHomeTime(new Date(2026, 4, 14, 21, 0), now), '昨天 21:00');
  assert.equal(formatHomeTime(new Date(2026, 4, 12, 10, 0), now), '周二');
  assert.equal(formatHomeTime(new Date(2026, 3, 1, 10, 0), now), '4月1日');
  assert.equal(formatHomeTime(new Date(2025, 11, 25, 10, 0), now), '2025年12月25日');
});

test('createTitleScreen manages open/close/destroy lifecycle and Escape handling', () => {
  const doc = createMockDocument();
  const root = doc.createElement('div');
  const timers = new Map();
  let nextId = 1;
  const clock = {
    setTimeout(fn) {
      const id = nextId++;
      timers.set(id, fn);
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
  };

  const title = createTitleScreen(root, {
    documentObj: doc,
    clock,
    matchMedia: () => ({ matches: false }),
    actions: {
      listSessions: () => [{ id: 's1', title: 'Session 1', updatedAt: '2026-05-15T10:00:00Z' }],
      getActiveId: () => 's1',
      getStatus: async () => ({ modelLoaded: true, hasModel: true, model: { state: 'ok', connection: 'ok', label: 'GPT' }, engine: { state: 'ready' } }),
    },
  });

  assert.equal(title.isOpen, false);
  assert.equal(title.element.hidden, true);

  title.open();
  assert.equal(title.isOpen, true);
  assert.equal(title.element.hidden, false);

  // Escape stops propagation on the title screen
  let stopped = false;
  title.element.dispatchEvent({
    type: 'keydown',
    key: 'Escape',
    repeat: false,
    isComposing: false,
    stopPropagation() { stopped = true; },
    preventDefault() {},
  });
  assert.equal(stopped, true);

  title.close();
  assert.equal(title.isOpen, false);
  assert.equal(title.element.hidden, true);

  title.destroy();
  title.open();
  assert.equal(title.isOpen, false);
});
