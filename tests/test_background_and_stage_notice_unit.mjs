import test from 'node:test';
import assert from 'node:assert/strict';

import {
  timeOfDay,
  resolveVariant,
  isAutoBackgroundSelection,
  resolveSceneBackgroundKey,
  effectiveBackgroundKey,
  selectionUrl,
  normalizeBackgroundSelection,
  createBackgroundView,
} from '../frontend/src/adv/background.js';
import {
  MAX_NOTICES_PER_TURN,
  collectTurnStageNotices,
  createStageNotice,
} from '../frontend/src/adv/stage_notice.js';

function createMockElement(tag, doc) {
  const attrs = new Map();
  const children = [];
  const classSet = new Set();
  const el = {
    tagName: tag.toUpperCase(),
    ownerDocument: doc,
    children,
    dataset: {},
    hidden: false,
    parentNode: null,
    onload: null,
    onerror: null,
    src: '',
    classList: {
      add(...names) { for (const n of names) classSet.add(n); },
      remove(...names) { for (const n of names) classSet.delete(n); },
      contains(name) { return classSet.has(name); },
      toggle(name, force) {
        const shouldAdd = force !== undefined ? Boolean(force) : !classSet.has(name);
        if (shouldAdd) classSet.add(name);
        else classSet.delete(name);
        return shouldAdd;
      },
    },
    setAttribute(name, value) { attrs.set(name, String(value)); },
    getAttribute(name) { return attrs.has(name) ? attrs.get(name) : null; },
    appendChild(child) {
      child.parentNode = el;
      children.push(child);
      return child;
    },
    remove() {
      if (!el.parentNode) return;
      const idx = el.parentNode.children.indexOf(el);
      if (idx >= 0) el.parentNode.children.splice(idx, 1);
      el.parentNode = null;
    },
  };
  return el;
}

function createMockDocument() {
  const doc = {
    createElement(tag) {
      return createMockElement(tag, doc);
    },
  };
  return doc;
}

test('timeOfDay maps hours to day, evening, night and handles invalid dates', () => {
  assert.equal(timeOfDay(new Date(2026, 0, 1, 6, 0)), 'day');
  assert.equal(timeOfDay(new Date(2026, 0, 1, 15, 59)), 'day');
  assert.equal(timeOfDay(new Date(2026, 0, 1, 16, 0)), 'evening');
  assert.equal(timeOfDay(new Date(2026, 0, 1, 18, 59)), 'evening');
  assert.equal(timeOfDay(new Date(2026, 0, 1, 19, 0)), 'night');
  assert.equal(timeOfDay(new Date(2026, 0, 1, 5, 59)), 'night');
  assert.equal(timeOfDay(null), 'day');
  assert.equal(timeOfDay({ getHours: () => 99 }), 'day');
});

test('resolveVariant falls back through closest light levels and handles missing variants', () => {
  const bg = { variants: { day: '/day.webp', night: '/night.webp' } };
  assert.deepEqual(resolveVariant(bg, 'day'), { time: 'day', url: '/day.webp' });
  assert.deepEqual(resolveVariant(bg, 'evening'), { time: 'day', url: '/day.webp' });
  assert.deepEqual(resolveVariant(bg, 'night'), { time: 'night', url: '/night.webp' });
  assert.equal(resolveVariant(null, 'day'), null);
  assert.equal(resolveVariant({ variants: {} }, 'day'), null);
});

test('background selection helpers resolve keys, auto mode, and thumbnail URLs', () => {
  assert.equal(isAutoBackgroundSelection(null), true);
  assert.equal(isAutoBackgroundSelection(''), true);
  assert.equal(isAutoBackgroundSelection('auto'), true);
  assert.equal(isAutoBackgroundSelection('none'), false);
  assert.equal(isAutoBackgroundSelection('workA/bg1'), false);

  const list = [
    { key: 'workA/bg1', work: 'workA', id: 'bg1', variants: { day: '/a1.webp' } },
    { key: 'workB/bg1', work: 'workB', id: 'bg1', variants: { night: '/b1.webp' } },
    { key: 'workB/unique', work: 'workB', id: 'unique', variants: { day: '/u.webp' } },
  ];
  const works = [{ id: 'workA', default: 'workA/bg1' }];

  assert.equal(resolveSceneBackgroundKey('workA/bg1', { list, work: 'workB' }), 'workA/bg1');
  assert.equal(resolveSceneBackgroundKey('bg1', { list, work: 'workA' }), 'workA/bg1');
  assert.equal(resolveSceneBackgroundKey('bg1', { list }), '');
  assert.equal(resolveSceneBackgroundKey('unique', { list }), 'workB/unique');
  assert.equal(resolveSceneBackgroundKey('none', { list }), '');

  assert.equal(effectiveBackgroundKey('none', { list, works, work: 'workA' }), '');
  assert.equal(effectiveBackgroundKey('workB/bg1', { list, works, work: 'workA' }), 'workB/bg1');
  assert.equal(effectiveBackgroundKey('', { list, works, work: 'workA' }), 'workA/bg1');
  assert.equal(effectiveBackgroundKey('', { list, works, work: 'workB' }), 'workB/bg1');

  assert.deepEqual(normalizeBackgroundSelection(null), { id: '', time: 'auto' });
  assert.deepEqual(normalizeBackgroundSelection({ id: 'workA/bg1', time: 'invalid' }), { id: 'workA/bg1', time: 'auto' });
  assert.equal(selectionUrl(list, { id: 'workA/bg1', time: 'day' }), '/a1.webp');
  assert.equal(selectionUrl(list, { id: 'missing', time: 'day' }), '');
});

test('createBackgroundView renders sky, loads artwork, handles errors, and cleans up on destroy', async () => {
  const doc = createMockDocument();
  const layer = doc.createElement('div');
  const timers = new Map();
  let nextTimer = 1;
  let loadFailedCount = 0;

  class MockImage {
    constructor() {
      this.classList = createMockElement('img', doc).classList;
      this.attrs = new Map();
      this.onload = null;
      this.onerror = null;
      this._src = '';
    }
    setAttribute(k, v) { this.attrs.set(k, v); }
    set src(val) { this._src = val; }
    get src() { return this._src; }
    decode() { return Promise.resolve(); }
  }

  const view = createBackgroundView({
    layer,
    now: () => new Date(2026, 0, 1, 12, 0),
    setTimer(fn) { const id = nextTimer++; timers.set(id, fn); return id; },
    clearTimer(id) { timers.delete(id); },
    matchMedia: () => ({ matches: true }),
    ImageClass: MockImage,
    documentObj: doc,
    onLoadFailed: () => { loadFailedCount++; },
  });

  assert.equal(layer.children.length, 3);
  assert.equal(layer.children[0].dataset.time, 'day');

  view.setList([{ key: 'w/bg', variants: { day: '/day.webp', night: '/night.webp' } }]);
  view.setSelection({ id: 'w/bg', time: 'day' });

  const buffer0 = layer.children[1];
  assert.equal(buffer0.src, '/day.webp');
  buffer0.onload?.();
  await Promise.resolve();
  assert.equal(buffer0.classList.contains('is-visible'), true);

  // Switching back to empty selection hides the artwork buffer
  view.setSelection({ id: '', time: 'auto' });
  assert.equal(buffer0.classList.contains('is-visible'), false);

  view.destroy();
  assert.equal(timers.size, 0);
});

test('collectTurnStageNotices deduplicates, trims, and caps at MAX_NOTICES_PER_TURN', () => {
  const notices = collectTurnStageNotices({
    affection: {
      level_up: true,
      level: 3,
      level_name: ' 亲密 ',
      new_milestones: [
        { title: '初次相遇' },
        { title: '初次相遇' },
        { title: '   ' },
        { title: 'M2' },
        { title: 'M3' },
        { title: 'M4' },
      ],
      easter_egg: { title: '隐藏彩蛋' },
    },
    storyEvent: { title: '被截断的事件' },
  });

  assert.equal(notices.length, MAX_NOTICES_PER_TURN);
  assert.deepEqual(notices[0], { kind: 'level_up', badge: '好感提升', title: 'Lv.3 亲密' });
  assert.deepEqual(notices[1], { kind: 'milestone', badge: '解锁里程碑', title: '初次相遇' });
  assert.deepEqual(notices[5], { kind: 'easter_egg', badge: '触发彩蛋', title: '隐藏彩蛋' });
});

test('createStageNotice queues notices sequentially, supports clear and dispose', () => {
  const doc = createMockDocument();
  const stage = doc.createElement('div');
  const timers = new Map();
  let nextId = 1;
  const clock = {
    setTimeout(fn) { const id = nextId++; timers.set(id, fn); return id; },
    clearTimeout(id) { timers.delete(id); },
  };

  const notice = createStageNotice(stage, { durationMs: 1000, clock });
  notice.enqueue([
    { kind: 'level_up', badge: '好感提升', title: 'Lv.2' },
    { kind: 'story_event', badge: '剧情事件', title: '新篇章' },
  ]);

  assert.deepEqual(notice.current, { kind: 'level_up', badge: '好感提升', title: 'Lv.2' });
  assert.equal(notice.pending, 1);
  assert.equal(notice.element.hidden, false);
  assert.equal(notice.element.dataset.kind, 'level_up');

  // Advance timer to show next notice
  const firstTimerId = Array.from(timers.keys())[0];
  const cb = timers.get(firstTimerId);
  timers.delete(firstTimerId);
  cb();

  assert.deepEqual(notice.current, { kind: 'story_event', badge: '剧情事件', title: '新篇章' });
  assert.equal(notice.pending, 0);

  notice.clear();
  assert.equal(notice.current, null);
  assert.equal(notice.element.hidden, true);
  assert.equal(timers.size, 0);

  notice.dispose();
  notice.enqueue([{ kind: 'level_up', badge: '好感提升', title: 'Lv.3' }]);
  assert.equal(notice.current, null);
});
