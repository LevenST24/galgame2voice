import test from 'node:test';
import assert from 'node:assert/strict';

import {
  LINE_FAVORITES_STORAGE_KEY,
  MAX_LINE_FAVORITES,
  makeLineFavoriteKey,
  createLineFavoritesStore,
  migrateFavoriteMessageKeys,
} from '../frontend/src/adv/line_favorites.js';
import { createQuickMenu } from '../frontend/src/adv/quick_menu.js';

function createDomStub() {
  const doc = {
    activeElement: null,
    createElement(tagName) {
      return makeElement(tagName);
    },
  };

  function makeElement(tagName) {
    const attrs = new Map();
    const listeners = new Map();
    const classes = new Set();
    const el = {
      tagName: tagName.toUpperCase(),
      ownerDocument: doc,
      parentNode: null,
      children: [],
      dataset: {},
      type: '',
      title: '',
      disabled: false,
      innerHTML: '',
      textContent: '',
      _className: '',
      get className() {
        return [...classes].join(' ');
      },
      set className(val) {
        classes.clear();
        for (const c of String(val || '').split(/\s+/).filter(Boolean)) {
          classes.add(c);
        }
      },
      classList: {
        add(...names) {
          for (const n of names) classes.add(n);
        },
        remove(...names) {
          for (const n of names) classes.delete(n);
        },
        toggle(name, force) {
          if (force === undefined) {
            if (classes.has(name)) {
              classes.delete(name);
              return false;
            }
            classes.add(name);
            return true;
          }
          if (force) classes.add(name);
          else classes.delete(name);
          return !!force;
        },
        contains(name) {
          return classes.has(name);
        },
      },
      setAttribute(name, value) {
        attrs.set(name, String(value));
      },
      getAttribute(name) {
        return attrs.has(name) ? attrs.get(name) : null;
      },
      appendChild(child) {
        child.parentNode = el;
        el.children.push(child);
        return child;
      },
      removeChild(child) {
        const idx = el.children.indexOf(child);
        if (idx >= 0) el.children.splice(idx, 1);
        child.parentNode = null;
        return child;
      },
      addEventListener(type, fn) {
        if (!listeners.has(type)) listeners.set(type, new Set());
        listeners.get(type).add(fn);
      },
      removeEventListener(type, fn) {
        listeners.get(type)?.delete(fn);
      },
      dispatchEvent(event) {
        const evt = {
          detail: 0,
          stopped: false,
          stopPropagation() {
            this.stopped = true;
          },
          ...event,
        };
        for (const fn of [...(listeners.get(evt.type) || [])]) {
          fn(evt);
        }
        return evt;
      },
      closest(selector) {
        if (selector.startsWith('.')) {
          const cls = selector.slice(1);
          let cur = el;
          while (cur) {
            if (cur.classList?.contains(cls)) return cur;
            cur = cur.parentNode;
          }
        }
        return null;
      },
      querySelectorAllByAction(action) {
        const out = [];
        function walk(node) {
          if (node.dataset?.action === action) out.push(node);
          for (const c of node.children || []) walk(c);
        }
        walk(el);
        return out;
      },
    };
    return el;
  }

  return doc;
}

test('makeLineFavoriteKey handles server IDs, m_<id> messages, local fallback, and empty inputs', () => {
  assert.equal(makeLineFavoriteKey(null), '');
  assert.equal(makeLineFavoriteKey({}), '');
  assert.equal(makeLineFavoriteKey({ serverId: 42, lineIndex: 0 }), 'srv:42:0');
  assert.equal(makeLineFavoriteKey({ serverMessageId: ' 99 ', lineIndex: null }), 'srv:99:legacy');
  assert.equal(makeLineFavoriteKey({ messageId: 'm_105', lineIndex: 2 }), 'srv:105:2');

  const locA = makeLineFavoriteKey({ sessionId: 's1', messageId: 'tmp_1', lineIndex: 0, zh: '你好', ja: 'こんにちは' });
  const locB = makeLineFavoriteKey({ sessionId: 's1', messageId: 'tmp_1', lineIndex: 0, zh: '你好', ja: 'こんにちは' });
  const locC = makeLineFavoriteKey({ sessionId: 's1', messageId: 'tmp_1', lineIndex: 0, zh: '再见', ja: 'こんにちは' });
  assert.match(locA, /^loc:s1:tmp_1:0:[0-9a-z]+$/);
  assert.equal(locA, locB);
  assert.notEqual(locA, locC);
});

test('createLineFavoritesStore supports toggle, FIFO eviction, replaceKey, clear, and resilient storage fallback', () => {
  const mem = new Map();
  const storage = {
    getItem: (k) => mem.get(k) ?? null,
    setItem: (k, v) => mem.set(k, v),
    removeItem: (k) => mem.delete(k),
  };

  const store = createLineFavoritesStore(storage);
  assert.equal(store.count(), 0);
  assert.equal(store.toggle(''), false);
  assert.equal(store.toggle(null), false);

  assert.equal(store.toggle('k1'), true);
  assert.equal(store.has('k1'), true);
  assert.equal(store.count(), 1);
  assert.equal(store.toggle('k1'), false);
  assert.equal(store.has('k1'), false);

  for (let i = 0; i < MAX_LINE_FAVORITES + 5; i += 1) {
    store.toggle(`item_${i}`);
  }
  assert.equal(store.count(), MAX_LINE_FAVORITES);
  assert.equal(store.has('item_0'), false);
  assert.equal(store.has('item_4'), false);
  assert.equal(store.has('item_5'), true);
  assert.equal(store.has(`item_${MAX_LINE_FAVORITES + 4}`), true);

  assert.equal(store.replaceKey('item_5', 'item_5_new'), true);
  assert.equal(store.has('item_5'), false);
  assert.equal(store.has('item_5_new'), true);
  assert.equal(store.replaceKey('missing', 'x'), false);

  store.clear();
  assert.equal(store.count(), 0);
  assert.equal(mem.has(LINE_FAVORITES_STORAGE_KEY), false);

  // Corrupt JSON + throwing storage should still work in memory
  const brokenStorage = {
    getItem: () => '{not-json',
    setItem: () => {
      throw new Error('QuotaExceededError');
    },
  };
  const fallbackStore = createLineFavoritesStore(brokenStorage);
  assert.equal(fallbackStore.toggle('safe_1'), true);
  assert.equal(fallbackStore.has('safe_1'), true);
  fallbackStore.clear();
  assert.equal(fallbackStore.count(), 0);
});

test('migrateFavoriteMessageKeys migrates multi-line and legacy single-line keys', () => {
  const store = createLineFavoritesStore(null);
  assert.equal(migrateFavoriteMessageKeys(store, {}), 0);

  const oldLine0 = makeLineFavoriteKey({ sessionId: 's1', messageId: 'tmp_1', lineIndex: 0, zh: '第一句', ja: '一' });
  const oldLine1 = makeLineFavoriteKey({ sessionId: 's1', messageId: 'tmp_1', lineIndex: 1, zh: '第二句', ja: '二' });
  store.toggle(oldLine0);
  store.toggle(oldLine1);

  const migrated = migrateFavoriteMessageKeys(store, {
    sessionId: 's1',
    fromMessageId: 'tmp_1',
    toMessage: {
      id: 'm_50',
      serverMessageId: 50,
      lines: [
        { index: 0, zh: '第一句', ja: '一' },
        { index: 1, zh: '第二句', ja: '二' },
      ],
    },
  });
  assert.equal(migrated, 2);
  assert.equal(store.has('srv:50:0'), true);
  assert.equal(store.has('srv:50:1'), true);

  const legacyOld = makeLineFavoriteKey({ sessionId: 's1', messageId: 'tmp_2', lineIndex: null, zh: '整段', ja: '全文' });
  store.toggle(legacyOld);
  const legacyMigrated = migrateFavoriteMessageKeys(store, {
    sessionId: 's1',
    fromMessageId: 'tmp_2',
    toMessage: { id: 'm_51', serverMessageId: 51, content: '整段', japanese: '全文' },
  });
  assert.equal(legacyMigrated, 1);
  assert.equal(store.has('srv:51:legacy'), true);
});

test('createQuickMenu renders buttons, handles actions/toggles/status, and cleans up on destroy', () => {
  const prevDocument = globalThis.document;
  const doc = createDomStub();
  globalThis.document = doc;

  try {
    const stage = doc.createElement('div');
    stage.className = 'adv-stage';
    let stageFocused = false;
    stage.focus = () => {
      stageFocused = true;
    };

    const actions = [];
    const menu = createQuickMenu(stage, {
      onAction: (action) => actions.push(action),
    });

    assert.equal(stage.children.length, 1);
    assert.equal(menu.strip.children[0], menu.element);

    const autoBtn = menu.element.querySelectorAllByAction('auto')[0];
    const voiceBtn = menu.element.querySelectorAllByAction('replay_voice')[0];
    const configBtn = menu.element.querySelectorAllByAction('config')[0];
    const statusBtn = menu.element.querySelectorAllByAction('model_status')[0];
    assert.ok(autoBtn && voiceBtn && configBtn && statusBtn);

    doc.activeElement = autoBtn;
    const clickEvt = autoBtn.dispatchEvent({ type: 'click', detail: 1 });
    assert.equal(clickEvt.stopped, true);
    assert.equal(stageFocused, true);
    assert.deepEqual(actions, ['auto']);

    menu.setToggle('auto', true);
    assert.equal(autoBtn.getAttribute('aria-pressed'), 'true');
    assert.equal(autoBtn.classList.contains('is-active'), true);
    menu.setToggle('unknown', true);

    menu.setEnabled('voice', false);
    assert.equal(voiceBtn.disabled, true);
    menu.setEnabled('replay_voice', true);
    assert.equal(voiceBtn.disabled, false);

    menu.setModelStatus({ label: 'GPT-4o', title: 'Connected', state: 'busy' });
    assert.equal(statusBtn.title, 'Connected');
    assert.match(statusBtn.getAttribute('aria-label'), /GPT-4o（回复中）/);

    menu.setHidden(true);
    assert.equal(menu.strip.classList.contains('is-hidden'), true);
    menu.setRevealed(true);
    assert.equal(menu.element.classList.contains('is-revealed'), true);

    menu.destroy();
    assert.equal(stage.children.length, 0);

    // Demo mode omits background, config, and model_status
    const demoMenu = createQuickMenu(stage, { demoMode: true });
    assert.equal(demoMenu.element.querySelectorAllByAction('config').length, 0);
    assert.equal(demoMenu.element.querySelectorAllByAction('background').length, 0);
    assert.equal(demoMenu.element.querySelectorAllByAction('model_status').length, 0);
    demoMenu.destroy();
  } finally {
    globalThis.document = prevDocument;
  }
});
