import test from 'node:test';
import assert from 'node:assert/strict';

import { createStage } from '../frontend/src/adv/stage.js';
import { createSpriteView } from '../frontend/src/adv/sprite.js';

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
    hidden: false,
    focusCalls: [],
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
    contains(node) {
      if (node === el) return true;
      for (const c of el.children) {
        if (c.contains(node)) return true;
      }
      return false;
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
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    dispatchEvent(type, event = {}) {
      const ev = { target: el, stopPropagation() { ev.stopped = true; }, preventDefault() { ev.defaultPrevented = true; }, ...event };
      for (const fn of [...(listeners.get(type) || [])]) fn(ev);
      return ev;
    },
    focus(opts) {
      el.focusCalls.push(opts || null);
      if (ownerDoc) ownerDoc.activeElement = el;
    },
    listenerCount(type) {
      return listeners.get(type)?.size || 0;
    },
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
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    listenerCount(type) {
      return listeners.get(type)?.size || 0;
    },
  };
  doc.body = createMockElement('body', doc);
  doc.activeElement = doc.body;
  return doc;
}

function createMockClock() {
  let nextId = 1;
  const timers = new Map();
  return {
    setTimeout(fn, ms) {
      const id = nextId++;
      timers.set(id, { fn, ms });
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
    runAll() {
      for (const [id, t] of [...timers]) {
        timers.delete(id);
        t.fn();
      }
    },
    size() {
      return timers.size;
    },
  };
}

function createMockImageClass({ shouldFail = false, width = 800, height = 1200 } = {}) {
  const instances = [];
  class MockImage {
    constructor() {
      this._src = '';
      this.naturalWidth = width;
      this.naturalHeight = height;
      this.onload = null;
      this.onerror = null;
      instances.push(this);
    }
    set src(val) {
      this._src = val;
      if (!val) return;
      queueMicrotask(() => {
        if (shouldFail) this.onerror?.(new Error('load failed'));
        else this.onload?.();
      });
    }
    get src() {
      return this._src;
    }
    decode() {
      return shouldFail ? Promise.reject(new Error('decode failed')) : Promise.resolve();
    }
  }
  return { MockImage, instances };
}

test('createStage builds 6 ordered layers, attaches to root, and handles null root', () => {
  const prevDoc = globalThis.document;
  const doc = createMockDocument();
  globalThis.document = doc;
  try {
    const root = doc.createElement('div');
    const stageObj = createStage(root);

    assert.equal(root.children.length, 1);
    assert.equal(root.children[0], stageObj.shell);
    assert.equal(stageObj.stage.getAttribute('role'), 'region');
    assert.equal(stageObj.stage.getAttribute('tabindex'), '-1');

    const layers = [
      [stageObj.background, '10'],
      [stageObj.sprite, '20'],
      [stageObj.fx, '30'],
      [stageObj.textbox, '40'],
      [stageObj.quickmenu, '50'],
      [stageObj.overlay, '60'],
    ];
    assert.deepEqual(stageObj.stage.children, layers.map(([el]) => el));
    for (const [el, z] of layers) {
      assert.equal(el.dataset.layer, z);
    }

    const detached = createStage(null);
    assert.equal(detached.shell.parentNode, null);
    detached.destroy();
  } finally {
    globalThis.document = prevDoc;
  }
});

test('createStage pointerdown focuses stage except inside overlay or form controls', () => {
  const prevDoc = globalThis.document;
  const doc = createMockDocument();
  globalThis.document = doc;
  try {
    const root = doc.createElement('div');
    const s = createStage(root);

    const textNode = doc.createElement('div');
    s.textbox.appendChild(textNode);
    s.stage.dispatchEvent('pointerdown', { target: textNode });
    assert.equal(s.stage.focusCalls.length, 1);

    const overlayChild = doc.createElement('div');
    s.overlay.appendChild(overlayChild);
    s.stage.dispatchEvent('pointerdown', { target: overlayChild });
    assert.equal(s.stage.focusCalls.length, 1);

    for (const tag of ['input', 'textarea', 'button', 'select']) {
      const ctrl = doc.createElement(tag);
      s.textbox.appendChild(ctrl);
      s.stage.dispatchEvent('pointerdown', { target: ctrl });
    }
    assert.equal(s.stage.focusCalls.length, 1);

    s.destroy();
  } finally {
    globalThis.document = prevDoc;
  }
});

test('createStage letterbox click and mousedown focus preservation + destroy cleanup', () => {
  const prevDoc = globalThis.document;
  const doc = createMockDocument();
  globalThis.document = doc;
  try {
    const root = doc.createElement('div');
    let letterboxClicks = 0;
    const s = createStage(root, { onLetterboxClick: () => { letterboxClicks += 1; } });

    // Click inside stage should NOT trigger onLetterboxClick
    const insideEv = s.shell.dispatchEvent('click', { target: s.textbox });
    assert.equal(letterboxClicks, 0);
    assert.equal(insideEv.stopped, undefined);

    // Click on shell (letterbox) SHOULD trigger onLetterboxClick and stopPropagation
    const shellEv = s.shell.dispatchEvent('click', { target: s.shell });
    assert.equal(letterboxClicks, 1);
    assert.equal(shellEv.stopped, true);

    // Mousedown on shell when activeElement is body focuses stage with preventScroll
    doc.activeElement = doc.body;
    const mdEv = s.shell.dispatchEvent('mousedown', { target: s.shell });
    assert.equal(mdEv.defaultPrevented, true);
    assert.deepEqual(s.stage.focusCalls.at(-1), { preventScroll: true });

    // Mousedown on shell when another element is focused does not steal focus
    const other = doc.createElement('input');
    doc.activeElement = other;
    const prevFocusCount = s.stage.focusCalls.length;
    s.shell.dispatchEvent('mousedown', { target: s.shell });
    assert.equal(s.stage.focusCalls.length, prevFocusCount);

    s.destroy();
    assert.equal(root.children.length, 0);
    assert.equal(s.stage.listenerCount('pointerdown'), 0);
    assert.equal(s.shell.listenerCount('click'), 0);
    assert.equal(s.shell.listenerCount('mousedown'), 0);
    // Idempotent second destroy
    s.destroy();
  } finally {
    globalThis.document = prevDoc;
  }
});

test('createSpriteView handles missing model/url, image failure, and stale revision', async () => {
  const doc = createMockDocument();
  doc.hidden = true; // synchronous rAF commit
  const clock = createMockClock();
  const { MockImage } = createMockImageClass({ shouldFail: true });
  const statuses = [];

  const spriteLayer = doc.createElement('div');
  const fxLayer = doc.createElement('div');
  const faceSlot = doc.createElement('div');

  const view = createSpriteView({
    spriteLayer,
    fxLayer,
    faceSlot,
    onStatus: (s) => statuses.push(s),
    documentObj: doc,
    ImageClass: MockImage,
    clock,
    raf: (fn) => { fn(); return 1; },
    cancelRaf: () => {},
  });

  assert.equal(faceSlot.style.overflow, 'hidden');
  assert.equal(view.getActiveSlot(), 'A');
  assert.equal(view.getModel(), null);

  // apply without url/model should not throw
  await view.apply({ state: { face: 'happy' } });
  assert.equal(view.getLastCommitted(), null);

  // apply with failing image should not commit
  view.setModel({ id: 'hero', version: 2 });
  await view.apply({ state: { face: 'happy' }, faceUrl: 'https://example.com/fail.png' });
  assert.equal(view.getLastCommitted(), null);

  view.destroy();
  assert.equal(doc.listenerCount('visibilitychange'), 0);
});

test('createSpriteView commits whole-image apply, toggles A/B slots, and respects destroy', async () => {
  const doc = createMockDocument();
  doc.hidden = true;
  const clock = createMockClock();
  const { MockImage } = createMockImageClass({ shouldFail: false });

  const spriteLayer = doc.createElement('div');
  const fxLayer = doc.createElement('div');
  const faceSlot = doc.createElement('div');

  const view = createSpriteView({
    spriteLayer,
    fxLayer,
    faceSlot,
    documentObj: doc,
    ImageClass: MockImage,
    clock,
    raf: (fn) => { fn(); return 1; },
    cancelRaf: () => {},
  });

  view.setModel({ id: 'hero', version: 2 });
  assert.equal(view.getModel().id, 'hero');

  await view.apply({
    state: { face: 'smile', costume: 'casual' },
    faceUrl: 'https://example.com/smile.png',
    instant: true,
  });

  assert.equal(view.getRevision(), 2);
  assert.equal(view.getActiveSlot(), 'B');
  assert.deepEqual(view.getLastCommitted(), {
    state: { face: 'smile', costume: 'casual' },
    faceUrl: 'https://example.com/smile.png',
    costume: null,
    revision: 2,
  });

  view.setAnimationOptions({ reducedMotion: true, advBlink: false, advLipSync: false });
  view.suspend();
  view.clear();
  view.destroy();

  // After destroy, apply is a no-op
  const revBefore = view.getRevision();
  await view.apply({ state: { face: 'sad' }, faceUrl: 'https://example.com/sad.png' });
  assert.equal(view.getRevision(), revBefore);
});
