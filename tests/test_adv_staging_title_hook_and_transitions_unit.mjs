import { describe, it } from 'node:test';
import assert from 'node:assert/strict';

import { createStaging, stagingTransform } from '../frontend/src/adv/staging.js';
import { showTitle } from '../frontend/src/adv/title_hook.js';
import { createSpriteTransition } from '../frontend/src/adv/transitions.js';
import { canReplayLine } from '../frontend/src/adv/replay.js';

describe('adv/staging.js: createStaging & stagingTransform', () => {
  it('enters deterministically with custom random and resets to center', () => {
    const staging = createStaging({ random: () => 0 });
    assert.deepEqual(staging.enter(), { x: -1, depth: 1 });
    assert.deepEqual(staging.current(), { x: -1, depth: 1 });
    staging.reset();
    assert.deepEqual(staging.current(), { x: 0, depth: 1 });
    assert.deepEqual(staging.enter({ enabled: false }), { x: 0, depth: 1 });
  });

  it('clamps explicit moves and resets when disabled', () => {
    const staging = createStaging({ random: () => 0.99 });
    staging.enter({ enabled: false });
    assert.deepEqual(staging.next({ move: 'left' }), { x: -1, depth: 1 });
    assert.deepEqual(staging.next({ move: 'left' }), { x: -2, depth: 1 });
    assert.deepEqual(staging.next({ move: 'left' }), { x: -2, depth: 1 });
    assert.deepEqual(staging.next({ move: 'closeup' }), { x: -2, depth: 3 });
    assert.deepEqual(staging.next({ move: 'center' }), { x: 0, depth: 3 });
    assert.deepEqual(staging.next({ move: 'retreat' }), { x: 0, depth: 2 });
    assert.deepEqual(staging.next({ enabled: false }), { x: 0, depth: 1 });
  });

  it('triggers director auto-move after quiet >= 3 and recenters at quiet >= 7', () => {
    const staging = createStaging({ random: () => 0.1 });
    staging.enter({ enabled: false });
    staging.next({ move: 'right' }); // x=1, quiet=0
    staging.next(); // quiet=1
    staging.next(); // quiet=2
    const after3 = staging.next({ emotion: 'happy' }); // quiet=3, random<0.3 -> approach
    assert.deepEqual(after3, { x: 1, depth: 2 });

    // No random trigger when random >= 0.3, until quiet >= 7 forces center
    const calm = createStaging({ random: () => 0.9 });
    calm.enter({ enabled: false });
    calm.next({ move: 'right' }); // x=1, quiet=0
    for (let i = 0; i < 6; i++) calm.next();
    assert.deepEqual(calm.next(), { x: 0, depth: 1 });
  });

  it('stagingTransform clamps scale and coordinates for extreme face bounds', () => {
    const t1 = stagingTransform({ x: 0, depth: 1 });
    assert.equal(t1.scale, 1);
    assert.equal(t1.x, 0);
    assert.equal(t1.y, 0);

    const t2 = stagingTransform({ x: 2, depth: 3 }, { centerX: 1100, headY: 10, faceBottom: 1000 });
    assert.ok(t2.scale <= 660 / 990 + 1e-9);
    assert.ok(Number.isFinite(t2.x) && Number.isFinite(t2.y));
  });
});

describe('adv/transitions.js: createSpriteTransition', () => {
  it('runs swap immediately when reducedMotion is true or layer.animate is missing', async () => {
    let swapped = 0;
    const t = createSpriteTransition({}, { reducedMotion: () => true });
    await t.change(async () => { swapped++; });
    assert.equal(swapped, 1);
  });

  it('aborts superseded change before swap runs', async () => {
    let resolveFirst;
    const firstFinished = new Promise((r) => { resolveFirst = r; });
    const layer = {
      animate: () => ({
        finished: firstFinished,
        cancel() { resolveFirst(); },
      }),
    };
    const t = createSpriteTransition(layer, { reducedMotion: () => false });
    const order = [];
    const p1 = t.change(async () => { order.push('swap1'); });
    const p2 = t.change(async () => { order.push('swap2'); });
    resolveFirst();
    await Promise.all([p1, p2]);
    assert.deepEqual(order, ['swap2']);
  });

  it('destroy prevents subsequent change calls from running swap', async () => {
    let swapped = 0;
    const t = createSpriteTransition({});
    t.destroy();
    await t.change(async () => { swapped++; });
    assert.equal(swapped, 0);
  });
});

describe('adv/title_hook.js: showTitle', () => {
  it('returns null when .adv-layer-overlay is absent', () => {
    const res = showTitle({}, { documentObj: { querySelector: () => null } });
    assert.equal(res, null);
  });

  it('wires reduced-motion listener and cleans up on destroy', () => {
    let listener = null;
    let removed = false;
    const motion = {
      matches: true,
      addEventListener: (_ev, fn) => { listener = fn; },
      removeEventListener: (_ev, fn) => { if (fn === listener) removed = true; },
    };
    const fakeEl = {
      hidden: false,
      inert: false,
      children: [],
      dataset: {},
      style: {},
      classList: { add() {}, remove() {}, toggle() {} },
      setAttribute() {},
      removeAttribute() {},
      appendChild() {},
      replaceChildren() {},
      remove() {},
      contains() { return false; },
      addEventListener() {},
      removeEventListener() {},
      querySelector() { return null; },
      querySelectorAll() { return []; },
    };
    const root = {
      ...fakeEl,
      replaceChildren() {},
    };
    const documentObj = {
      querySelector: (sel) => (sel === '.adv-layer-overlay' ? root : null),
      createElement: () => ({ ...fakeEl, style: {} }),
      addEventListener() {},
      removeEventListener() {},
    };
    const screen = showTitle(
      { listSessions: () => [], listCharacters: () => [], getStatus: () => ({}), getBackgrounds: () => [], subscribeSettings: () => () => {}, voiceEnabled: () => true },
      { documentObj, matchMedia: () => motion },
    );
    assert.ok(screen);
    assert.equal(typeof listener, 'function');
    screen.destroy();
    assert.equal(removed, true);
  });
});

describe('adv/replay.js: canReplayLine', () => {
  const now = 1_000_000_000;
  const sevenDays = 7 * 86400000;

  it('allows ready and failed audio within 7 days when voiceOn is true', () => {
    assert.equal(canReplayLine({ audio: { status: 'ready', chunks: ['a'], generated_at: now - 1000 } }, null, true, now), true);
    assert.equal(canReplayLine({ audio: { status: 'failed', chunks: ['a'], generated_at: now - sevenDays } }, null, true, now), true);
  });

  it('rejects when voiceOn is false, chunks empty, status invalid, or expired', () => {
    assert.equal(canReplayLine({ audio: { status: 'ready', chunks: ['a'], generated_at: now } }, null, false, now), false);
    assert.equal(canReplayLine({ audio: { status: 'ready', chunks: [], generated_at: now } }, null, true, now), false);
    assert.equal(canReplayLine({ audio: { status: 'pending', chunks: ['a'], generated_at: now } }, null, true, now), false);
    assert.equal(canReplayLine({ audio: { status: 'ready', chunks: ['a'], generated_at: now - sevenDays - 1 } }, null, true, now), false);
  });

  it('falls back to msg.ts when generated_at is absent', () => {
    assert.equal(canReplayLine({ audio: { status: 'ready', chunks: ['a'] } }, { ts: now - sevenDays - 1 }, true, now), false);
    assert.equal(canReplayLine({ audio: { status: 'ready', chunks: ['a'] } }, { ts: now - 10 }, true, now), true);
  });
});
