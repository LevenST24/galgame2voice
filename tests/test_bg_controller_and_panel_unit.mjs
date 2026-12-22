import assert from 'node:assert/strict';
import test from 'node:test';
import { createBackgroundController, earliestExpiry } from '../frontend/src/adv/bg_controller.js';
import { createBgPanel } from '../frontend/src/adv/bg_panel.js';

function createFakeDom() {
  const docListeners = new Map();
  const makeClassList = (el) => {
    const set = new Set();
    return {
      add: (...names) => names.forEach((n) => set.add(n)),
      remove: (...names) => names.forEach((n) => set.delete(n)),
      toggle: (name, force) => {
        if (force === undefined) {
          if (set.has(name)) { set.delete(name); return false; }
          set.add(name); return true;
        }
        if (force) set.add(name); else set.delete(name);
        return Boolean(force);
      },
      contains: (name) => set.has(name),
    };
  };

  const doc = {
    activeElement: null,
    visibilityState: 'visible',
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, new Set());
      docListeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      docListeners.get(type)?.delete(fn);
    },
    dispatchEvent(type, event = {}) {
      for (const fn of [...(docListeners.get(type) || [])]) fn(event);
    },
    createElement(tag) {
      const attrs = new Map();
      const listeners = new Map();
      const children = [];
      const el = {
        tagName: tag.toUpperCase(),
        ownerDocument: doc,
        className: '',
        hidden: false,
        disabled: false,
        tabIndex: 0,
        textContent: '',
        innerHTML: '',
        title: '',
        src: '',
        style: {},
        dataset: {},
        parentNode: null,
        isConnected: false,
        children,
        classList: null,
        setAttribute(k, v) {
          attrs.set(k, String(v));
          if (k === 'hidden') el.hidden = true;
        },
        getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
        removeAttribute(k) {
          attrs.delete(k);
          if (k === 'hidden') el.hidden = false;
          if (k === 'src') el.src = '';
        },
        appendChild(child) {
          child.parentNode = el;
          child.isConnected = el.isConnected;
          children.push(child);
          return child;
        },
        replaceChildren(...nodes) {
          for (const c of children) { c.parentNode = null; c.isConnected = false; }
          children.length = 0;
          for (const n of nodes) el.appendChild(n);
        },
        remove() {
          if (!el.parentNode) return;
          const idx = el.parentNode.children.indexOf(el);
          if (idx >= 0) el.parentNode.children.splice(idx, 1);
          el.parentNode = null;
          el.isConnected = false;
        },
        contains(target) {
          if (target === el) return true;
          return children.some((c) => c.contains(target));
        },
        querySelectorAll(selector) {
          const out = [];
          const walk = (node) => {
            for (const c of node.children) {
              if (c.tagName.toLowerCase() === selector.toLowerCase()) out.push(c);
              walk(c);
            }
          };
          walk(el);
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
          const ev = {
            defaultPrevented: false,
            preventDefault() { ev.defaultPrevented = true; },
            stopPropagation() { ev._stopped = true; },
            ...event,
          };
          for (const fn of [...(listeners.get(ev.type) || [])]) fn(ev);
          return ev;
        },
        click() {
          if (typeof el.onclick === 'function') el.onclick();
          el.dispatchEvent({ type: 'click' });
        },
        focus() {
          doc.activeElement = el;
        },
      };
      el.classList = makeClassList(el);
      return el;
    },
  };
  return doc;
}

class FakeImage {
  constructor() {
    this.onload = null;
    this.onerror = null;
    this.src = '';
    this.style = {};
    this.classList = { add() {}, remove() {}, toggle() {}, contains() { return false; } };
    this.setAttribute = () => {};
    this.removeAttribute = () => {};
    this.remove = () => {};
  }
}

test('earliestExpiry returns minimum positive exp or 0 for missing/invalid/non-positive URLs', () => {
  assert.equal(earliestExpiry([]), 0);
  assert.equal(earliestExpiry([null, undefined, '', 'not a url :::', '/static/bg.png']), 0);
  assert.equal(earliestExpiry(['/bg.png?exp=0', '/bg.png?exp=-50', '/bg.png?exp=abc']), 0);
  assert.equal(
    earliestExpiry([
      'https://cdn.example.com/a.jpg?exp=2000',
      '/local/b.jpg?exp=1500',
      '/local/c.jpg?exp=0',
      '/local/d.jpg?exp=1800',
    ]),
    1500,
  );
});

test('createBgPanel lifecycle, focus trap, Escape, selection, and destroy', () => {
  const doc = createFakeDom();
  const container = doc.createElement('div');
  container.isConnected = true;
  const opener = doc.createElement('button');
  opener.isConnected = true;
  doc.activeElement = opener;

  const saved = [];
  const previews = [];
  let openedCount = 0;
  let closedCount = 0;
  let currentList = [
    { key: 'work_a/room', name: 'Room', work: 'work_a', variants: { day: { url: '/a_day.jpg' } } },
    { key: 'work_b/park', name: 'Park', work: 'work_b', variants: { day: { url: '/b_day.jpg' } } },
  ];
  const works = [{ id: 'work_a', name: 'Work A' }, { id: 'work_b', name: 'Work B' }];

  const panel = createBgPanel(container, {
    documentObj: doc,
    getList: () => currentList,
    getWorks: () => works,
    getWork: () => 'work_a',
    getSelection: () => ({ id: 'missing/key', time: 'day' }),
    saveSettings: (p) => saved.push(p),
    onPreview: (s) => previews.push(s),
    onOpen: () => { openedCount += 1; },
    onClose: () => { closedCount += 1; },
    now: () => new Date('2026-01-01T12:00:00Z'),
  });

  assert.equal(panel.isOpen, false);
  assert.equal(panel.element.hidden, true);

  panel.open();
  panel.open(); // idempotent
  assert.equal(panel.isOpen, true);
  assert.equal(openedCount, 1);
  assert.equal(panel.element.hidden, false);

  // Missing stored key falls back to auto tile (BG_AUTO === '') being pressed.
  const tiles = panel.dialog.querySelectorAll('button').filter((b) => b.className === 'adv-bg-tile');
  const autoTile = tiles.find((b) => b.dataset.background === '');
  assert.equal(autoTile.getAttribute('aria-pressed'), 'true');
  assert.equal(doc.activeElement, autoTile);

  // Tab wraps from last focusable to first, Shift+Tab wraps from first to last.
  const focusable = panel.dialog.querySelectorAll('button').filter((b) => !b.disabled && b.tabIndex >= 0);
  doc.activeElement = focusable.at(-1);
  const tabEv = panel.dialog.dispatchEvent({ type: 'keydown', key: 'Tab', shiftKey: false });
  assert.equal(tabEv.defaultPrevented, true);
  assert.equal(doc.activeElement, focusable[0]);

  const shiftTabEv = panel.dialog.dispatchEvent({ type: 'keydown', key: 'Tab', shiftKey: true });
  assert.equal(shiftTabEv.defaultPrevented, true);
  assert.equal(doc.activeElement, focusable.at(-1));

  // Click time button and tile.
  const nightBtn = panel.dialog.querySelectorAll('button').find((b) => b.dataset.time === 'night');
  nightBtn.click();
  assert.deepEqual(saved.at(-1), { advBackground: 'missing/key', advBgTime: 'night' });
  assert.deepEqual(previews.at(-1), { id: 'missing/key', time: 'night' });

  // Toggle showAllWorks to reveal work_b/park.
  const showOthers = panel.dialog.querySelectorAll('button').find((b) => b.className === 'adv-bg-show-others');
  assert.equal(showOthers.hidden, false);
  showOthers.click();
  assert.equal(showOthers.getAttribute('aria-pressed'), 'true');

  // Escape closes and restores focus to opener.
  const escEv = panel.dialog.dispatchEvent({ type: 'keydown', key: 'Escape' });
  assert.equal(escEv.defaultPrevented, true);
  assert.equal(escEv._stopped, true);
  assert.equal(panel.isOpen, false);
  assert.equal(closedCount, 1);
  assert.equal(doc.activeElement, opener);

  panel.close(); // idempotent
  assert.equal(closedCount, 1);

  panel.destroy();
  assert.equal(container.children.length, 0);
});

test('the built-in character can come back to her own seaside after going elsewhere', async () => {
  const doc = createFakeDom();
  const ctrl = createBackgroundController({
    layer: doc.createElement('div'),
    overlay: doc.createElement('div'),
    doc,
    ImageClass: FakeImage,
    getSettings: () => ({ advBackground: '', advBgTime: 'day' }),
    getCharacter: () => ({ id: 1, name: '澄川 栞', work: 'builtin_shiori' }),
    fetchBackgrounds: async () => ({
      works: [{ id: 'cafe', name: '咖啡店', default: 'cafe/park' }],
      backgrounds: [{ key: 'cafe/park', id: 'park', work: 'cafe', name: '游乐园', variants: { day: '/park.webp' } }],
    }),
  });
  const shown = [];
  const setSelection = ctrl.view.setSelection;
  ctrl.view.setSelection = (selection, options) => { shown.push(selection.id); setSelection(selection, options); };
  await ctrl.loadBackgrounds();
  ctrl.applyLineScene({ act: { scene: 'cafe/park' } });
  ctrl.applyLineScene({ act: { scene: 'builtin_shiori/seaside_sunset' } });
  assert.deepEqual(shown, ['builtin_shiori/seaside_sunset', 'cafe/park', 'builtin_shiori/seaside_sunset']);
  ctrl.dispose();
});

test('createBackgroundController handles loadBackgrounds errors, renewal, scenes, and panel cancellation', async () => {
  const doc = createFakeDom();
  const layer = doc.createElement('div');
  const overlay = doc.createElement('div');
  let nowMs = 1_000_000;
  let settings = { advBackground: 'auto', advBgTime: 'day' };
  let fetchMode = 'ok';
  let fetchCount = 0;

  const ctrl = createBackgroundController({
    layer,
    overlay,
    doc,
    ImageClass: FakeImage,
    getSettings: () => settings,
    getCharacter: () => ({ id: 'c1', work: 'w1' }),
    wallNow: () => nowMs,
    fetchBackgrounds: async () => {
      fetchCount += 1;
      if (fetchMode === 'fail') throw new Error('network down');
      return {
        works: [{ id: 'w1', name: 'W1', default: 'w1/home' }],
        backgrounds: [
          { key: 'w1/home', name: 'Home', work: 'w1', variants: { day: '/h.jpg?exp=2000' } },
          { key: 'w1/cafe', name: 'Cafe', work: 'w1', variants: { day: '/c.jpg?exp=2500' } },
        ],
      };
    },
  });

  // Scene emitted before backgroundsLoaded is queued and applied after loadBackgrounds().
  ctrl.applyLineScene({ act: { scene: 'cafe' } });
  await ctrl.loadBackgrounds();
  assert.equal(ctrl.listBackgrounds().length, 2);
  assert.equal(typeof ctrl.backgroundUrl('w1/home', 'day'), 'string');

  // keepOnError preserves existing list when fetch fails.
  fetchMode = 'fail';
  await ctrl.loadBackgrounds({ keepOnError: true });
  assert.equal(ctrl.listBackgrounds().length, 2);

  // Without keepOnError, failure clears list.
  await ctrl.loadBackgrounds({ keepOnError: false });
  assert.equal(ctrl.listBackgrounds().length, 0);

  // Reload valid data to test expiry renewal.
  fetchMode = 'ok';
  await ctrl.loadBackgrounds();
  assert.equal(ctrl.renewBackgroundsIfExpiring(), null);

  // Move wallNow within 60s of exp=2000 (2000 * 1000 - 60000 = 1_940_000).
  nowMs = 1_950_000;
  const r1 = ctrl.renewBackgroundsIfExpiring();
  const r2 = ctrl.renewBackgroundsIfExpiring();
  assert.ok(r1);
  assert.equal(r1, r2); // deduplicated

  // Cancelling pending open prevents panel from opening after renewal resolves.
  ctrl.openBgPanel();
  ctrl.cancelPendingOpen();
  await r1;
  assert.equal(ctrl.isOpen, false);

  // Turn-start scene capture & restore.
  ctrl.captureTurnStartScene();
  ctrl.applyLineScene({ act: { scene: 'home' } });
  ctrl.restoreTurnStartSceneIfDraftReplaced();

  // ensureWorkLoaded only fetches for unknown work.
  const before = fetchCount;
  ctrl.ensureWorkLoaded('w1');
  assert.equal(fetchCount, before);
  ctrl.ensureWorkLoaded('w2');
  assert.equal(fetchCount, before + 1);

  ctrl.dispose();
  ctrl.dispose(); // idempotent
});
