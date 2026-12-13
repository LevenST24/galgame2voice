import assert from 'node:assert/strict';
import { test } from 'node:test';
import { openModal, closeModal, hasOpenModal, initSettingsUi } from '../frontend/src/settings_ui.js';

// Exercise focus ownership and keyboard behavior with a small DOM surface.
class Node {
  constructor(parent = null) {
    this.parent = parent; this.isConnected = true; this.disabled = false; this.tabIndex = 0;
    this.attrs = {}; this.classes = new Set(); this.handlers = {};
    this.classList = { add: n => this.classes.add(n), remove: n => this.classes.delete(n) };
  }
  focus() { document.activeElement = this; }
  closest(selector) {
    for (let node = this; node; node = node.parent) {
      if ((selector.includes('[inert]') && node.inert) ||
          (selector.includes('[hidden]') && node.hidden) ||
          (selector.includes('.hidden') && node.classes.has('hidden'))) return node;
    }
    return null;
  }
  contains(node) { for (; node; node = node.parent) if (node === this) return true; return false; }
  getClientRects() { return this.closest('[inert], [hidden], .hidden') ? [] : [{}]; }
  hasAttribute(name) { return name in this.attrs; }
  addEventListener(name, callback) { this.handlers[name] = callback; }
  removeEventListener(name) { delete this.handlers[name]; }
  click() { this.handlers.click?.(); }
  querySelector() { return null; }
  querySelectorAll() { return []; }
}
const app = new Node();
let handler;
globalThis.document = {
  activeElement: null,
  getElementById: id => id === 'advRoot' ? app : null,
  querySelectorAll: () => [],
  addEventListener: (_event, callback) => { handler = callback; },
};
initSettingsUi();
function dialog() {
  const overlay = new Node(), modal = new Node(overlay), first = new Node(modal), last = new Node(modal);
  overlay.querySelector = selector => selector === '.modal' ? modal : selector === '[data-close]' ? first : null;
  overlay.querySelectorAll = () => [modal, first, last];
  first.addEventListener('click', () => closeModal(overlay));
  return { overlay, modal, first, last };
}
const key = (key, shiftKey = false, extra = {}) => {
  const event = { key, shiftKey, prevented: false, stopped: false, ...extra,
    preventDefault() { this.prevented = true; }, stopImmediatePropagation() { this.stopped = true; } };
  handler(event); return event;
};

test('Escape key during IME composition (isComposing or keyCode 229) does not close the dialog', () => {
  const d = dialog(); openModal(d.overlay);
  assert.equal(hasOpenModal(), true);

  for (const ime of [{ isComposing: true }, { keyCode: 229 }]) {
    const escape = key('Escape', false, ime);
    assert.equal(escape.prevented, false);
    assert.equal(escape.stopped, false);
    assert.equal(hasOpenModal(), true, `Modal should remain open with ${JSON.stringify(ime)}`);
    assert.equal(key('Tab', false, ime).prevented, false, `Tab should not prevent default with ${JSON.stringify(ime)}`);
  }
  const eventNormal = key('Escape');
  assert.equal(eventNormal.prevented, true);
  assert.equal(eventNormal.stopped, true);
  assert.equal(hasOpenModal(), false, 'Modal should close on normal Escape');
});

test('closing a dialog restores its trigger and releases the background', () => {
  const trigger = new Node(); trigger.focus();
  const d = dialog(); openModal(d.overlay);
  assert.equal(document.activeElement, d.modal); assert.equal(app.inert, true);
  closeModal(d.overlay);
  assert.equal(document.activeElement, trigger); assert.equal(app.inert, false); assert.equal(hasOpenModal(), false);
});
test('Tab and Shift+Tab remain in the visible dialog', () => {
  const d = dialog(); openModal(d.overlay);
  assert.equal(key('Tab').prevented, true); assert.equal(document.activeElement, d.first);
  assert.equal(key('Tab', true).prevented, true); assert.equal(document.activeElement, d.last);
  assert.equal(key('Tab').prevented, true); assert.equal(document.activeElement, d.first);
  closeModal(d.overlay);
});
test('a nested token dialog owns focus and Escape closes only that dialog', () => {
  const settings = dialog(), token = dialog();
  openModal(settings.overlay); settings.last.focus(); openModal(token.overlay, {focus:token.last});
  assert.equal(settings.overlay.inert, true); assert.equal(document.activeElement, token.last);
  const event = key('Escape');
  assert.equal(event.stopped, true); assert.equal(token.overlay.hidden, true);
  assert.equal(settings.overlay.inert, false); assert.equal(app.inert, true);
  assert.equal(document.activeElement, settings.last); assert.equal(hasOpenModal(), true);
  closeModal(settings.overlay);
});
test('a dialog whose trigger is gone hands focus to the stage, so its keyboard shortcuts keep working', () => {
  const stage = new Node(app);
  stage.classList.contains = name => stage.classes.has(name);
  const oldQuery = app.querySelector;
  app.querySelector = selector => selector === '.adv-stage' ? stage : null;
  try {
    // A toast's 前往处理 button removes itself before it opens settings.
    const toastButton = new Node(); toastButton.focus();
    const d = dialog(); openModal(d.overlay); toastButton.isConnected = false;
    closeModal(d.overlay);
    assert.equal(document.activeElement, stage);
    // A trigger still on the page keeps its focus.
    const trigger = new Node(); trigger.focus(); openModal(d.overlay); closeModal(d.overlay);
    assert.equal(document.activeElement, trigger);
    // The home screen covers the stage; it is not given focus there.
    stage.classes.add('is-home');
    const gone = new Node(); gone.focus(); openModal(d.overlay); gone.isConnected = false; closeModal(d.overlay);
    assert.notEqual(document.activeElement, stage);
  } finally { app.querySelector = oldQuery; }
});
test('holding Escape closes only the top dialog: the key repeat does not close the one beneath', () => {
  const settings = dialog(), token = dialog();
  openModal(settings.overlay); openModal(token.overlay, { focus: token.last });
  key('Escape');
  assert.equal(token.overlay.hidden, true); assert.equal(hasOpenModal(), true);
  const repeat = key('Escape', false, { repeat: true });
  // Still swallowed, so the held key does not reach a field's own Escape handler either.
  assert.equal(repeat.prevented, true); assert.equal(repeat.stopped, true);
  assert.notEqual(settings.overlay.hidden, true); assert.equal(hasOpenModal(), true);
  key('Escape');
  assert.equal(hasOpenModal(), false);
});
test('reopening an already open dialog does not leave duplicate focus ownership', () => {
  const d = dialog(); openModal(d.overlay); openModal(d.overlay); closeModal(d.overlay);
  assert.equal(hasOpenModal(), false); assert.equal(app.inert, false);
});
test('hidden and disabled controls are excluded from the focus loop', () => {
  const d = dialog(); d.last.disabled = true; openModal(d.overlay); d.first.focus();
  assert.equal(key('Tab').prevented, true); assert.equal(document.activeElement, d.first);
  d.first.hidden = true;
  assert.equal(key('Tab').prevented, true);
  closeModal(d.overlay);
});

test('auth token input ignores Enter and Escape during IME composition and preserves normal submit and cancel', async () => {
  const modal = new Node(), input = new Node(modal), saveBtn = new Node(modal);
  input.value = 'test-token';

  const oldGetElementById = document.getElementById;
  const hadWindow = 'window' in globalThis;
  const oldWindow = globalThis.window;
  const byId = { tokenModal: modal, consoleTokenInput: input, tokenModalSave: saveBtn };
  document.getElementById = id => byId[id] ?? oldGetElementById(id);
  globalThis.window = {
    sessionStorage: {
      _store: {},
      getItem(k) { return this._store[k] || ''; },
      setItem(k, v) { this._store[k] = String(v); },
      removeItem(k) { delete this._store[k]; },
    },
  };

  const { promptConsoleToken } = await import('../frontend/src/auth.js');

  try {
    let resolved = false;
    let p = promptConsoleToken().then(val => { resolved = true; return val; });

    const press = (key, extra = {}) => {
      const event = { key, ...extra, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } };
      input.handlers.keydown(event);
      return event;
    };
    for (const key of ['Escape', 'Enter']) {
      for (const ime of [{ isComposing: true }, { keyCode: 229 }]) {
        assert.equal(press(key, ime).defaultPrevented, false);
        assert.equal(resolved, false);
      }
    }
    assert.equal(press('Escape').defaultPrevented, true);
    assert.equal(await p, null);
    assert.equal(resolved, true);

    resolved = false;
    p = promptConsoleToken().then(val => { resolved = true; return val; });
    input.value = 'saved-token-123';
    assert.equal(press('Enter').defaultPrevented, true);
    assert.equal(await p, 'saved-token-123');
    assert.equal(resolved, true);
  } finally {
    document.getElementById = oldGetElementById;
    if (hadWindow) globalThis.window = oldWindow;
    else delete globalThis.window;
  }
});
