import assert from 'node:assert/strict';
import test from 'node:test';
import {
  normalizePortrait,
  faceUrl,
  facePool,
  pickFace,
  isExpressionFace,
  blushTier,
  resolveLookLayers,
  storedPose,
  resolveSpriteState,
  createActingGate,
} from '../frontend/src/sprite_state.js';
import {
  CTRL_SKIP_DELAY_MS,
  decide,
  createShortcuts,
} from '../frontend/src/adv/shortcuts.js';
import { fakeClock } from './helpers/adv_dom.mjs';

test('normalizePortrait returns null for missing, disabled, or empty costumes', () => {
  assert.equal(normalizePortrait(null), null);
  assert.equal(normalizePortrait({ enabled: false, costumes: [{ id: 'a' }] }), null);
  assert.equal(normalizePortrait({ enabled: true }), null);
  assert.equal(normalizePortrait({ enabled: true, costumes: [] }), null);
  assert.equal(normalizePortrait({ enabled: true, costumes: [{ name: 'no-id' }] }), null);
});

test('normalizePortrait normalizes geometry, object costumes, and defaultCostume fallback', () => {
  const model = normalizePortrait({
    enabled: true,
    defaultCostume: 'missing',
    costumes: {
      casual: {
        name: 'Casual',
        faceRect: { x: 10, y: 20, width: 100, height: 120 },
        headAnchor: { x: 0.5, y: 0.2 },
        crop: { x: 1, y: 2, width: 300, height: 400 },
        stage: { scale: 1.2, offset: { x: 5, y: -10 } },
      },
      invalidGeo: {
        faceRect: { x: 0, y: 0, width: 0, height: 10 },
        headAnchor: { x: NaN, y: 1 },
        crop: { left: 0, top: 0, width: -5, height: 10 },
        stage: { scale: 0, offset: { x: 0, y: 0 } },
      },
    },
  });

  assert.ok(model);
  assert.equal(model.defaultCostume, 'casual');
  assert.equal(model.costumes.length, 2);
  assert.deepEqual(model.costumes[0].faceRect, { x: 10, y: 20, width: 100, height: 120 });
  assert.deepEqual(model.costumes[0].headAnchor, { x: 0.5, y: 0.2 });
  assert.deepEqual(model.costumes[0].crop, { left: 1, top: 2, width: 300, height: 400 });
  assert.deepEqual(model.costumes[0].stage, { scale: 1.2, offset: { x: 5, y: -10 } });

  assert.equal(model.costumes[1].faceRect, undefined);
  assert.equal(model.costumes[1].headAnchor, undefined);
  assert.equal(model.costumes[1].crop, undefined);
  assert.equal(model.costumes[1].stage, undefined);
});

test('normalizePortrait v3 builds costumes from outfits and looks', () => {
  const model = normalizePortrait({
    enabled: true,
    version: 3,
    default_pose: 'stand',
    outfits: { uniform: { name: 'Uniform', icon: 'U' } },
    looks: {
      'stand/uniform': {
        outfit: 'uniform',
        crop: { left: 0, top: 0, width: 200, height: 300 },
      },
    },
  });
  assert.ok(model);
  assert.equal(model.isV3, true);
  assert.equal(model.defaultPose, 'stand');
  assert.equal(model.costumes[0].id, 'uniform');
  assert.deepEqual(model.costumes[0].crop, { left: 0, top: 0, width: 200, height: 300 });
});

test('faceUrl, facePool, and pickFace handle fallbacks and recentFaces', () => {
  assert.equal(faceUrl(null, 'a', 'f1'), '');
  const model = {
    sprites: {
      casual: {
        f1: { file: '/f1.png' },
        f2: { file: '/f2.png' },
        f3: { file: '/f3.png' },
      },
    },
    faces: {
      f1: { parts: [{ romaji: 'egao' }] },
      f2: { parts: [{ romaji: 'egao' }] },
      f3: { parts: [] },
    },
    expressionSets: {
      happy: [
        { id: 'f1', strength: 1 },
        { id: 'f2', strength: 5 },
      ],
      gentle: [{ id: 'f3', strength: 2 }],
    },
  };

  assert.equal(faceUrl(model, 'casual', 'f1'), '/f1.png');
  assert.equal(faceUrl(model, 'casual', 'missing'), '');
  assert.deepEqual(facePool(null, 'casual', 'happy'), []);
  // Unknown emotion falls back to gentle
  assert.deepEqual(facePool(model, 'casual', 'unknown').map(e => e.id), ['f3']);
  // Entering emotion picks strongest
  assert.equal(pickFace(model, 'casual', 'happy', null), 'f2');
  // Staying in emotion skips activeFace and recentFaces, falls back to ranked(false)
  assert.equal(pickFace(model, 'casual', 'happy', 'f2', ['f1']), 'f1');
});

test('isExpressionFace, blushTier, resolveLookLayers, and storedPose edge cases', () => {
  assert.equal(isExpressionFace({ a: { frameOnly: true }, b: {} }, 'a'), false);
  assert.equal(isExpressionFace({ a: { frameOnly: true }, b: {} }, 'b'), true);
  assert.equal(isExpressionFace(null, 'b'), false);

  const model = {
    sprites: { c: { base: { file: '/b.png' }, blushed: { file: '/bl.png' } } },
    faces: { base: { blush: 'blushed' } },
    looks: {
      'stand/c': {
        body: ['body0'],
        blush: ['blush0'],
        fx: { sparkle: ['fx0'] },
        defaultFace: 'f1',
        faces: { f1: { layers: ['face0'] } },
      },
    },
    layers: {
      body0: { canvas: 'main', file: 'b.png', rect: [0, 0, 1, 1], z: 1 },
      face0: { canvas: 'main', file: 'f.png', rect: [0, 0, 1, 1], z: 1 },
      blush0: { canvas: 'main', file: 'bl.png', rect: [0, 0, 1, 1], z: 2 },
      fx0: { canvas: 'main', file: 'fx.png', rect: [0, 0, 1, 1], z: 10 },
    },
  };

  // Shyish emotions trigger blush at affection 2; others require 3
  assert.equal(blushTier(model, 'c', 'shy', 2, 'base'), 'blushed');
  assert.equal(blushTier(model, 'c', 'happy', 2, 'base'), 'base');
  assert.equal(blushTier(model, 'c', 'happy', 3, 'base'), 'blushed');

  assert.deepEqual(resolveLookLayers(model, 'missing', 'f1'), []);
  const layers = resolveLookLayers(model, 'stand/c', 'f1', true, 'sparkle');
  assert.deepEqual(layers.map(l => l.id), ['body0', 'face0', 'blush0', 'fx0']);

  const msgs = [
    { role: 'assistant', lines: [{ act: { pose: 'old' } }] },
    ...Array.from({ length: 20 }, () => ({ role: 'user', lines: [{ act: { pose: 'ignored' } }] })),
  ];
  // 'old' is outside the last 20 messages
  assert.equal(storedPose(msgs), null);
  msgs.push({ role: 'assistant', lines: [{ act: { pose: 'sit' } }, { act: {} }] });
  assert.equal(storedPose(msgs), 'sit');
});

test('resolveSpriteState handles null model and costume fallback', () => {
  assert.equal(resolveSpriteState(null, null, {}), null);
  const model = normalizePortrait({
    enabled: true,
    defaultCostume: 'a',
    costumes: [{ id: 'a' }, { id: 'b' }],
    sprites: { a: { f1: { file: '/a.png' } }, b: { f1: { file: '/b.png' } } },
    expressionSets: { gentle: [{ id: 'f1', strength: 1 }] },
  });
  const res = resolveSpriteState(model, { state: { outfit: 'b' }, recentFaces: ['f1'] }, { emotion: 'gentle' }, { costume: 'nonexistent' });
  assert.equal(res.state.outfit, 'a');
  assert.deepEqual(res.recentFaces, []);
});

test('createActingGate enforces repeat, cooldowns, invalid nowMs, and resetLine', () => {
  const gate = createActingGate();
  assert.equal(gate.allowMotion('nod', 1000, false), false);
  assert.equal(gate.allowMotion('nod', NaN, true), false);
  // Rejected line still sets previousMotion, so next 'nod' is treated as repeat
  assert.equal(gate.allowMotion('nod', 1000, true), false);
  // Clearing with null allows 'nod' again
  assert.equal(gate.allowMotion(null, 1500, true), false);
  assert.equal(gate.allowMotion('nod', 2000, true), true);
  // Cooldown 2000ms
  assert.equal(gate.allowMotion('wave', 3500, true), false);
  assert.equal(gate.allowMotion('jump', 4000, true), true);

  assert.equal(gate.allowFx('sparkle', 1000, true), true);
  assert.equal(gate.allowFx('sparkle', 3500, true), false);
  assert.equal(gate.allowFx('heart', 1500, true), true);
  assert.equal(gate.allowFx('sparkle', 4000, true), true);

  gate.resetLine();
  assert.equal(gate.allowMotion('wave', 7000, true), true);
});

test('shortcuts decide covers composition, Escape, Enter/Space, F5, Ctrl+K, and repeat suppression', () => {
  assert.equal(decide(null), null);
  assert.equal(decide({ type: 'keydown', key: 'Enter', isComposing: true }), null);
  assert.equal(decide({ type: 'keydown', key: 'Enter', keyCode: 229 }), null);
  assert.equal(decide({ type: 'keydown', key: 'Enter' }, { composing: true }), null);

  assert.equal(decide({ type: 'blur' }), 'skip-hold-end');
  assert.equal(decide({ type: 'keyup', key: 'Control' }, { inInput: true }), null);
  assert.equal(decide({ type: 'keyup', key: 'Control' }, { inInput: false }), 'skip-hold-end');

  assert.equal(decide({ type: 'keydown', key: 'Escape' }, { overlayOpen: true }), 'close_overlay');
  assert.equal(decide({ type: 'keydown', key: 'Escape' }, { hidden: true }), 'unhide');
  assert.equal(decide({ type: 'keydown', key: 'Escape' }), 'stop');

  assert.equal(decide({ type: 'keydown', key: 'k', ctrlKey: true }, { inInput: true }), 'new_session');
  let prevented = false;
  assert.equal(decide({ type: 'keydown', key: 'K', metaKey: true, repeat: true, preventDefault() { prevented = true; } }), null);
  assert.equal(prevented, true);

  assert.equal(decide({ type: 'keydown', key: 'F5' }, { stageFocused: false }), null);
  assert.equal(decide({ type: 'keydown', key: 'F5' }, { stageFocused: true }), 'log');

  let repeatPrevented = false;
  assert.equal(decide({ type: 'keydown', key: 'h', repeat: true, preventDefault() { repeatPrevented = true; } }), null);
  assert.equal(repeatPrevented, true);
});

test('createShortcuts handles Ctrl hold delay, chord cancellation, and destroy', () => {
  const clock = fakeClock();
  const listeners = new Map();
  const target = {
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
  };
  const emit = (type, event = {}) => {
    for (const fn of [...(listeners.get(type) || [])]) fn({ type, preventDefault() {}, stopPropagation() {}, ...event });
  };

  const actions = [];
  const shortcuts = createShortcuts(target, {
    getContext: () => ({ inInput: false, overlayOpen: false }),
    onAction: (action) => actions.push(action),
    clock,
  });

  emit('keydown', { key: 'Control' });
  clock.tick(CTRL_SKIP_DELAY_MS - 1);
  assert.deepEqual(actions, []);
  clock.tick(1);
  assert.deepEqual(actions, ['skip-hold-start']);

  // Ctrl+wheel cancels skip-hold
  emit('wheel', { ctrlKey: true, deltaY: -10 });
  assert.deepEqual(actions, ['skip-hold-start', 'skip-hold-end']);

  shortcuts.destroy();
  emit('keydown', { key: 'Escape' });
  assert.deepEqual(actions, ['skip-hold-start', 'skip-hold-end']);
});
