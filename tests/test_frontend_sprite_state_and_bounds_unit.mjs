import assert from 'node:assert/strict';
import test from 'node:test';

import {
  normalizePortrait,
  faceUrl,
  facePool,
  pickFace,
  isExpressionFace,
  resolveSpriteState,
  createActingGate,
} from '../frontend/src/sprite_state.js';

test('normalizePortrait returns null for missing, disabled, or empty payloads', () => {
  assert.equal(normalizePortrait(null), null);
  assert.equal(normalizePortrait(undefined), null);
  assert.equal(normalizePortrait({ enabled: false, costumes: [{ id: 'c1' }] }), null);
  assert.equal(normalizePortrait({ enabled: true }), null);
  assert.equal(normalizePortrait({ enabled: true, costumes: [] }), null);
  assert.equal(normalizePortrait({ enabled: true, costumes: [{ name: 'no-id' }] }), null);
});

test('normalizePortrait strips malformed geometry fields and normalizes v2 costumes', () => {
  const model = normalizePortrait({
    enabled: true,
    defaultCostume: 'missing_costume',
    costumes: [
      {
        id: 'casual',
        name: 'Casual',
        faceRect: { x: 10, y: 20, width: 0, height: 50 },
        headAnchor: { x: Number.NaN, y: 12 },
        crop: { left: 1, top: 2, width: -5, height: 10 },
        stage: { scale: 0, offset: { x: 0, y: 0 } },
      },
      {
        id: 'formal',
        faceRect: { x: 1, y: 2, width: 30, height: 40 },
        headAnchor: { x: 0.5, y: 0.25 },
        crop: { x: 4, y: 5, width: 100, height: 200 },
        stage: { scale: 1.25, offset: { x: 10, y: -5 } },
      },
    ],
  });

  assert.ok(model);
  assert.equal(model.defaultCostume, 'casual');
  assert.equal(model.costumes.length, 2);

  const [casual, formal] = model.costumes;
  assert.equal(casual.faceRect, undefined);
  assert.equal(casual.headAnchor, undefined);
  assert.equal(casual.crop, undefined);
  assert.equal(casual.stage, undefined);

  assert.deepEqual(formal.faceRect, { x: 1, y: 2, width: 30, height: 40 });
  assert.deepEqual(formal.headAnchor, { x: 0.5, y: 0.25 });
  assert.deepEqual(formal.crop, { left: 4, top: 5, width: 100, height: 200 });
  assert.deepEqual(formal.stage, { scale: 1.25, offset: { x: 10, y: -5 } });
});

test('normalizePortrait handles v3 outfits/looks with malformed bounds and default fallbacks', () => {
  const model = normalizePortrait({
    enabled: true,
    version: 3,
    default_pose: 'stand',
    defaultOutfit: 'unknown',
    poses: { stand: { label: 'Stand' } },
    outfits: {
      school: { name: 'School', icon: '🎒' },
    },
    looks: {
      'stand/school': {
        outfit: 'school',
        crop: { left: 0, top: 0, width: 400, height: 800 },
        faceRect: { x: 10, y: 10, width: 80, height: 80 },
        headAnchor: { x: 0.5, y: 0.2 },
        stage: { scale: -1, offset: { x: 0, y: 0 } },
      },
    },
  });

  assert.ok(model);
  assert.equal(model.version, 3);
  assert.equal(model.isV3, true);
  assert.equal(model.defaultPose, 'stand');
  assert.equal(model.defaultCostume, 'school');
  assert.equal(model.costumes.length, 1);
  assert.deepEqual(model.costumes[0].crop, { left: 0, top: 0, width: 400, height: 800 });
  assert.equal(model.costumes[0].stage, undefined);
});

test('faceUrl, facePool, pickFace, and isExpressionFace handle fallbacks safely', () => {
  assert.equal(faceUrl(null, 'c1', 'f1'), '');
  assert.deepEqual(facePool(null, 'c1', 'happy'), []);
  assert.equal(isExpressionFace({ f1: { frameOnly: true }, f2: {} }, 'f1'), false);
  assert.equal(isExpressionFace({ f1: { frameOnly: true }, f2: {} }, 'f2'), true);

  const model = normalizePortrait({
    enabled: true,
    costumes: [{ id: 'c1' }],
    sprites: {
      c1: {
        f_gentle: { file: '/gentle.png' },
        f_happy: { file: '/happy.png' },
      },
    },
    faces: {
      f_gentle: { parts: [{ romaji: 'a' }] },
      f_happy: { parts: [{ romaji: 'a' }] },
    },
    expressionSets: {
      gentle: [{ id: 'f_gentle', strength: 1 }],
      happy: [{ id: 'f_happy', strength: 2 }],
    },
  });

  assert.equal(faceUrl(model, 'c1', 'f_happy'), '/happy.png');
  assert.equal(facePool(model, 'c1', 'sad').length, 1);
  assert.equal(pickFace(model, 'c1', 'happy', null), 'f_happy');
});

test('resolveSpriteState and createActingGate handle null models and fallback states', () => {
  assert.equal(resolveSpriteState(null, null, {}), null);

  const model = normalizePortrait({
    enabled: true,
    costumes: [{ id: 'c1' }],
    sprites: { c1: { f1: { file: '/f1.png' } } },
    faces: { f1: {} },
    expressionSets: { gentle: [{ id: 'f1', strength: 1 }] },
  });

  const res = resolveSpriteState(model, null, { emotion: 'unknown' });
  assert.ok(res?.state);
  assert.equal(res.state.outfit, 'c1');
  assert.equal(res.state.face, 'f1');

  const gate = createActingGate();
  assert.equal(typeof gate, 'object');
});
