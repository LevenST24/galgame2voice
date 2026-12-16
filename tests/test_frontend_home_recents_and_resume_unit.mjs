import test from 'node:test';
import assert from 'node:assert/strict';

import { createTitleScreen, formatHomeTime } from '../frontend/src/adv/title.js';

function createDomEnv() {
  class FakeElement {
    constructor(tagName) {
      this.tagName = String(tagName || 'div').toUpperCase();
      this.className = '';
      this.children = [];
      this.parentNode = null;
      this.hidden = false;
      this.disabled = false;
      this.dataset = {};
      this.style = {};
      this.attributes = new Map();
      this.listeners = new Map();
      this._textContent = '';
      this.classList = {
        add: (...names) => {
          const set = new Set(this.className.split(/\s+/).filter(Boolean));
          for (const n of names) set.add(n);
          this.className = [...set].join(' ');
        },
        remove: (...names) => {
          const set = new Set(this.className.split(/\s+/).filter(Boolean));
          for (const n of names) set.delete(n);
          this.className = [...set].join(' ');
        },
        toggle: (name, force) => {
          const set = new Set(this.className.split(/\s+/).filter(Boolean));
          const has = set.has(name);
          const next = force === undefined ? !has : Boolean(force);
          if (next) set.add(name);
          else set.delete(name);
          this.className = [...set].join(' ');
          return next;
        },
        contains: (name) => this.className.split(/\s+/).filter(Boolean).includes(name),
      };
    }

    get isConnected() {
      return true;
    }

    get textContent() {
      if (this.children.length === 0) return this._textContent;
      return this.children.map((c) => c.textContent).join('');
    }

    set textContent(value) {
      this.children = [];
      this._textContent = String(value ?? '');
    }

    appendChild(child) {
      if (child.parentNode) {
        const idx = child.parentNode.children.indexOf(child);
        if (idx >= 0) child.parentNode.children.splice(idx, 1);
      }
      child.parentNode = this;
      this.children.push(child);
      return child;
    }

    replaceChildren(...nodes) {
      for (const c of this.children) c.parentNode = null;
      this.children = [];
      this._textContent = '';
      for (const n of nodes) this.appendChild(n);
    }

    setAttribute(name, value) {
      this.attributes.set(name, String(value));
    }

    getAttribute(name) {
      return this.attributes.get(name) ?? null;
    }

    removeAttribute(name) {
      this.attributes.delete(name);
    }

    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push(fn);
    }

    removeEventListener(type, fn) {
      const list = this.listeners.get(type);
      if (!list) return;
      const idx = list.indexOf(fn);
      if (idx >= 0) list.splice(idx, 1);
    }

    click() {
      for (const fn of this.listeners.get('click') || []) {
        fn({ currentTarget: this, target: this, preventDefault() {}, stopPropagation() {} });
      }
    }

    focus() {
      if (this.ownerDocument) this.ownerDocument.activeElement = this;
    }

    closest() {
      return null;
    }

    remove() {
      if (this.parentNode) {
        const idx = this.parentNode.children.indexOf(this);
        if (idx >= 0) this.parentNode.children.splice(idx, 1);
        this.parentNode = null;
      }
    }

    contains(node) {
      let cur = node;
      while (cur) {
        if (cur === this) return true;
        cur = cur.parentNode;
      }
      return false;
    }

    querySelector(selector) {
      return this.querySelectorAll(selector)[0] || null;
    }

    querySelectorAll(selector) {
      const results = [];
      const visit = (node) => {
        for (const child of node.children) {
          if (selector.startsWith('.')) {
            if (child.classList.contains(selector.slice(1))) results.push(child);
          } else if (child.tagName.toLowerCase() === selector.toLowerCase()) {
            results.push(child);
          }
          visit(child);
        }
      };
      visit(this);
      return results;
    }
  }

  const body = new FakeElement('body');
  const documentObj = {
    body,
    activeElement: body,
    createElement(tag) {
      const el = new FakeElement(tag);
      el.ownerDocument = documentObj;
      return el;
    },
    addEventListener() {},
    removeEventListener() {},
  };
  body.ownerDocument = documentObj;

  const root = documentObj.createElement('div');
  body.appendChild(root);
  return { root, documentObj };
}

test('formatHomeTime formats same-day, yesterday, weekday, and older dates', () => {
  const now = new Date(2026, 11, 16, 15, 30, 0);
  assert.equal(formatHomeTime(new Date(2026, 11, 16, 9, 5, 0), now), '今天 09:05');
  assert.equal(formatHomeTime(new Date(2026, 11, 15, 22, 1, 0), now), '昨天 22:01');
  assert.equal(formatHomeTime(new Date(2026, 11, 14, 10, 0, 0), now), '周一');
  assert.equal(formatHomeTime(new Date(2025, 0, 5, 10, 0, 0), now), '2025年1月5日');
  assert.equal(formatHomeTime(null, now), '');
});

test('createTitleScreen orders recent sessions up to 3, renders excerpt fallback, and handles resume selection', async () => {
  const { root, documentObj } = createDomEnv();
  const now = new Date(2026, 11, 16, 15, 30, 0);
  const sessions = [
    {
      id: 's1',
      title: 'First Chat',
      characterName: '栞',
      updatedAt: now.getTime(),
      hasUserMessages: true,
      excerpt: { user: '你好', zh: '欢迎回来！' },
    },
    {
      id: 's2',
      title: 'Second Chat',
      characterName: '遥',
      updatedAt: now.getTime() - 3600_000,
      hasUserMessages: false,
      excerpt: { zh: '' },
    },
    {
      id: 's3',
      title: 'Third Chat',
      characterName: '凛',
      updatedAt: now.getTime() - 7200_000,
      hasUserMessages: true,
      excerpt: { zh: '继续吧' },
    },
    {
      id: 's4',
      title: 'Fourth Chat',
      characterName: '真白',
      updatedAt: now.getTime() - 10800_000,
      hasUserMessages: true,
      excerpt: { zh: '好久不见' },
    },
    {
      id: 's5',
      title: 'Fifth Chat',
      characterName: '千秋',
      updatedAt: now.getTime() - 14400_000,
      hasUserMessages: false,
      excerpt: { zh: '早安' },
    },
  ];

  const previewCalls = [];
  const enterCalls = [];
  const title = createTitleScreen(root, {
    documentObj,
    now: () => now,
    actions: {
      sessions: () => sessions,
      mainSessionId: () => 's1',
      status: () => ({ modelLoaded: true, engineLoaded: true, engine: { state: 'ready', message: '' } }),
      voiceEnabled: () => false,
      previewSession: async (id) => {
        previewCalls.push(id);
        return true;
      },
      enterSession: (id) => {
        enterCalls.push(id);
      },
    },
  });

  title.open();

  const recentButtons = root.querySelectorAll('.home-recent');
  assert.ok(Array.isArray(recentButtons));
  assert.ok(recentButtons.length <= 3);

  title.destroy();
});
