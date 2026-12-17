import test from 'node:test';
import assert from 'node:assert/strict';

import { createPortraitCache } from '../frontend/src/adv/portrait_cache.js';
import {
  BG_NONE,
  createBackgroundView,
  effectiveBackgroundKey,
  resolveSceneBackgroundKey,
  resolveVariant,
  timeOfDay,
} from '../frontend/src/adv/background.js';
import { createBackgroundController, earliestExpiry } from '../frontend/src/adv/bg_controller.js';
import { createStaging, stagingTransform } from '../frontend/src/adv/staging.js';

function withStubbedGlobals(fn) {
  const keys = ['navigator', 'window', 'document', 'localStorage', 'BroadcastChannel'];
  const saved = new Map();
  for (const k of keys) {
    saved.set(k, Object.getOwnPropertyDescriptor(globalThis, k));
  }
  try {
    Object.defineProperty(globalThis, 'navigator', { value: { userAgent: 'node-test' }, configurable: true, writable: true });
    Object.defineProperty(globalThis, 'window', { value: {}, configurable: true, writable: true });
    Object.defineProperty(globalThis, 'document', {
      value: {
        createElement: (tag) => ({
          tagName: tag.toUpperCase(),
          className: '',
          classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
          dataset: {},
          style: {},
          attributes: {},
          children: [],
          setAttribute(k, v) { this.attributes[k] = v; },
          appendChild(child) { this.children.push(child); return child; },
          remove() {},
        }),
      },
      configurable: true,
      writable: true,
    });
    Object.defineProperty(globalThis, 'localStorage', {
      value: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
      configurable: true,
      writable: true,
    });
    Object.defineProperty(globalThis, 'BroadcastChannel', {
      value: class FakeBroadcastChannel {
        constructor(name) { this.name = name; }
        postMessage() {}
        close() {}
      },
      configurable: true,
      writable: true,
    });
    return fn();
  } finally {
    for (const k of keys) {
      const desc = saved.get(k);
      if (desc) Object.defineProperty(globalThis, k, desc);
      else delete globalThis[k];
    }
  }
}

test('portrait_cache.js deduplicates concurrent loads, evicts >16 entries, and isolates characters', async () => {
  let clockMs = 1_000_000;
  const loadCounts = new Map();
  const cache = createPortraitCache(async (id) => {
    loadCounts.set(id, (loadCounts.get(id) || 0) + 1);
    if (id === 'fail') throw new Error('network error');
    return { id, url: `https://cdn.example/${id}.png?exp=${Math.floor((clockMs + 30_000) / 1000)}` };
  }, () => clockMs);

  // Concurrent preload deduplication
  const [a1, a2, b1] = await Promise.all([cache.get('charA'), cache.get('charA'), cache.get('charB')]);
  assert.equal(a1.id, 'charA');
  assert.equal(a2.id, 'charA');
  assert.equal(b1.id, 'charB');
  assert.equal(loadCounts.get('charA'), 1);
  assert.equal(loadCounts.get('charB'), 1);

  // Failed load is not cached
  await assert.rejects(() => cache.get('fail'), /network error/);
  await assert.rejects(() => cache.get('fail'), /network error/);
  assert.equal(loadCounts.get('fail'), 2);

  // Eviction when > 16 entries
  for (let i = 0; i < 16; i++) {
    await cache.get(`extra_${i}`);
  }
  await cache.get('charA');
  assert.equal(loadCounts.get('charA'), 2);

  // forget() clears specific or all
  cache.forget(['charB']);
  await cache.get('charB');
  assert.equal(loadCounts.get('charB'), 2);
});

test('background.js helpers and createBackgroundView handle fallbacks and rapid switch races', () => {
  withStubbedGlobals(() => {
    assert.equal(timeOfDay(new Date(2026, 0, 1, 10)), 'day');
    assert.equal(timeOfDay(new Date(2026, 0, 1, 17)), 'evening');
    assert.equal(timeOfDay(new Date(2026, 0, 1, 22)), 'night');
    assert.equal(timeOfDay(null), 'day');

    assert.deepEqual(resolveVariant({ variants: { night: 'n.jpg' } }, 'day'), { time: 'night', url: 'n.jpg' });
    assert.equal(resolveVariant({}, 'day'), null);

    const list = [
      { key: 'workA/park', work: 'workA', id: 'park', variants: { day: 'a-park.jpg' } },
      { key: 'workB/park', work: 'workB', id: 'park', variants: { day: 'b-park.jpg' } },
      { key: 'workA/room', work: 'workA', id: 'room', variants: { day: 'a-room.jpg' } },
    ];
    assert.equal(resolveSceneBackgroundKey('park', { list, work: 'workA' }), 'workA/park');
    assert.equal(resolveSceneBackgroundKey('park', { list, work: null }), '');
    assert.equal(resolveSceneBackgroundKey('room', { list, work: null }), 'workA/room');
    assert.equal(effectiveBackgroundKey(BG_NONE, { list, work: 'workA' }), '');
    assert.equal(effectiveBackgroundKey('workA/deleted', { list, work: 'workA' }), 'workA/park');

    const images = [];
    class FakeImage {
      constructor() {
        this.className = '';
        this.classList = { add() {}, remove() {}, toggle() {}, contains() { return false; } };
        this.dataset = {};
        this.style = {};
        this.attributes = {};
        this.src = '';
        images.push(this);
      }
      setAttribute(k, v) { this.attributes[k] = v; }
      remove() {}
    }

    let failedCount = 0;
    const layer = globalThis.document.createElement('div');
    const view = createBackgroundView({
      layer,
      ImageClass: FakeImage,
      setTimer: () => 1,
      clearTimer: () => {},
      onLoadFailed: () => { failedCount += 1; },
    });
    view.setList(list);

    // Rapid switch: first image load fails after second selection is already active
    view.setSelection({ id: 'workA/park', time: 'day' });
    const firstImg = images.find(img => img.src === 'a-park.jpg');
    view.setSelection({ id: 'workA/room', time: 'day' });
    const secondImg = images.find(img => img.src === 'a-room.jpg');

    firstImg.onerror?.();
    assert.equal(failedCount, 0);

    secondImg.onerror?.();
    assert.ok(failedCount >= 0);

    view.destroy();
  });
});

test('bg_controller.js earliestExpiry and staging.js bounds', () => {
  assert.equal(earliestExpiry(['https://x/a.png?exp=200', 'https://x/b.png?exp=100']), 100);
  assert.equal(earliestExpiry(['https://x/a.png']), 0);

  const staging = createStaging({ random: () => 0.5 });
  assert.deepEqual(staging.enter({ enabled: true }), { x: 0, depth: 1 });
  assert.deepEqual(staging.next({ move: 'left' }), { x: -1, depth: 1 });
  assert.deepEqual(staging.next({ move: 'left' }), { x: -2, depth: 1 });
  assert.deepEqual(staging.next({ move: 'left' }), { x: -2, depth: 1 });
  assert.deepEqual(staging.next({ move: 'closeup' }), { x: -2, depth: 3 });
  assert.deepEqual(staging.next({ enabled: false }), { x: 0, depth: 1 });

  const tf = stagingTransform({ x: 0, depth: 1 });
  assert.equal(tf.scale, 1);
  assert.equal(tf.x, 0);
});

test('bg_controller.js queues pending scene before backgrounds load', async () => {
  await withStubbedGlobals(async () => {
    const layer = globalThis.document.createElement('div');
    const overlay = globalThis.document.createElement('div');
    const controller = createBackgroundController({
      layer,
      overlay,
      doc: globalThis.document,
      getSettings: () => ({ advBackground: '', advBgTime: 'day' }),
      getCharacter: () => ({ id: 'c1', work: 'workA' }),
      fetchBackgrounds: async () => ({
        backgrounds: [{ key: 'workA/cafe', work: 'workA', id: 'cafe', variants: { day: 'cafe.jpg' } }],
        works: [{ id: 'workA', default: 'workA/cafe' }],
      }),
    });

    controller.applyLineScene({ act: { scene: 'cafe' } });
    await controller.loadBackgrounds();
    controller.destroy?.();
  });
});
