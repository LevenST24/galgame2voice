import { describe, it, beforeEach } from 'node:test';
import assert from 'node:assert/strict';

function createClassList(initial = []) {
  const set = new Set(initial);
  return {
    add(...names) { for (const n of names) set.add(n); },
    remove(...names) { for (const n of names) set.delete(n); },
    toggle(name, force) {
      if (force === undefined) {
        if (set.has(name)) { set.delete(name); return false; }
        set.add(name); return true;
      }
      if (force) set.add(name);
      else set.delete(name);
      return force;
    },
    contains(name) { return set.has(name); },
  };
}

function createMockElement(tagName = 'DIV', { id = '', classes = [], isConnected = true } = {}) {
  const el = {
    tagName,
    id,
    hidden: false,
    inert: false,
    disabled: false,
    tabIndex: 0,
    scrollTop: 0,
    isConnected,
    classList: createClassList(classes),
    children: [],
    parentElement: null,
    _queries: new Map(),
    _queryAll: new Map(),
    focus() {
      globalThis.document.activeElement = el;
    },
    closest(selector) {
      let cur = el;
      while (cur) {
        if (selector.includes('[inert]') && cur.inert) return cur;
        if (selector.includes('[hidden]') && cur.hidden) return cur;
        if (selector.includes('.hidden') && cur.classList.contains('hidden')) return cur;
        cur = cur.parentElement;
      }
      return null;
    },
    contains(target) {
      if (target === el) return true;
      return el.children.some(child => child.contains(target));
    },
    querySelector(selector) {
      return el._queries.get(selector) ?? null;
    },
    querySelectorAll(selector) {
      return el._queryAll.get(selector) ?? [];
    },
    getClientRects() {
      return [{}];
    },
  };
  return el;
}

function setupMockDocument() {
  const body = createMockElement('BODY');
  const advRoot = createMockElement('DIV', { id: 'advRoot' });
  const advStage = createMockElement('DIV', { classes: ['adv-stage'] });
  advRoot._queries.set('.adv-stage', advStage);

  const listeners = new Map();
  const doc = {
    body,
    activeElement: body,
    getElementById(id) {
      if (id === 'advRoot') return advRoot;
      return null;
    },
    querySelectorAll() {
      return [];
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
  };
  globalThis.document = doc;
  return { doc, advRoot, advStage };
}

const { doc, advRoot, advStage } = setupMockDocument();
const {
  openModal,
  closeModal,
  closeAllModals,
  hasOpenModal,
  onModalChange,
} = await import('../frontend/src/settings_ui.js');

describe('frontend focus trap and restore', () => {
  beforeEach(() => {
    closeAllModals();
    doc.activeElement = doc.body;
    advRoot.inert = false;
    advStage.classList.remove('is-home');
  });

  it('restores focus to the previous activeElement when closing a modal', () => {
    const triggerBtn = createMockElement('BUTTON');
    triggerBtn.focus();
    assert.equal(doc.activeElement, triggerBtn);

    const overlay = createMockElement('DIV', { classes: ['hidden'] });
    const modalPanel = createMockElement('DIV', { classes: ['modal'] });
    overlay.children.push(modalPanel);
    overlay._queries.set('.modal', modalPanel);

    const states = [];
    const unsubscribe = onModalChange(isOpen => states.push(isOpen));

    openModal(overlay);
    assert.equal(hasOpenModal(), true);
    assert.equal(advRoot.inert, true);
    assert.equal(doc.activeElement, modalPanel);

    closeModal(overlay);
    assert.equal(hasOpenModal(), false);
    assert.equal(advRoot.inert, false);
    assert.equal(doc.activeElement, triggerBtn);
    assert.deepEqual(states, [true, false]);

    unsubscribe();
  });

  it('restores focus through nested modals', () => {
    const triggerBtn = createMockElement('BUTTON');
    triggerBtn.focus();

    const outerOverlay = createMockElement('DIV', { classes: ['hidden'] });
    const outerModal = createMockElement('DIV', { classes: ['modal'] });
    const innerTrigger = createMockElement('BUTTON');
    outerOverlay._queries.set('.modal', outerModal);

    const innerOverlay = createMockElement('DIV', { classes: ['hidden'] });
    const innerModal = createMockElement('DIV', { classes: ['modal'] });
    innerOverlay._queries.set('.modal', innerModal);

    openModal(outerOverlay);
    innerTrigger.focus();
    openModal(innerOverlay);

    assert.equal(outerOverlay.inert, true);
    assert.equal(doc.activeElement, innerModal);

    closeModal(innerOverlay);
    assert.equal(outerOverlay.inert, false);
    assert.equal(doc.activeElement, innerTrigger);

    closeModal(outerOverlay);
    assert.equal(hasOpenModal(), false);
    assert.equal(doc.activeElement, triggerBtn);
  });

  it('falls back to .adv-stage when previousFocus is disconnected', () => {
    const ephemeralBtn = createMockElement('BUTTON', { isConnected: true });
    ephemeralBtn.focus();

    const overlay = createMockElement('DIV', { classes: ['hidden'] });
    const modalPanel = createMockElement('DIV', { classes: ['modal'] });
    overlay.children.push(modalPanel);
    overlay._queries.set('.modal', modalPanel);

    openModal(overlay);
    // Simulate trigger removed from DOM while modal was open
    ephemeralBtn.isConnected = false;

    closeModal(overlay);
    assert.equal(doc.activeElement, advStage);
  });
});
