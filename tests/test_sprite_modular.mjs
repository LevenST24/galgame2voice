import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import * as sprite from '../frontend/src/adv/sprite.js';
import * as spriteLayers from '../frontend/src/adv/sprite_layers.js';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

test('frontend/src/adv/sprite.js stays <= 600 LOC and backlog.js stays <= 650 LOC', () => {
  const spriteLines = fs.readFileSync(path.join(ROOT, 'frontend/src/adv/sprite.js'), 'utf8').split(/\r?\n/).length;
  const backlogLines = fs.readFileSync(path.join(ROOT, 'frontend/src/adv/backlog.js'), 'utf8').split(/\r?\n/).length;
  assert.ok(spriteLines <= 600, `Expected sprite.js <= 600 LOC, got ${spriteLines}`);
  assert.ok(backlogLines <= 650, `Expected backlog.js <= 650 LOC, got ${backlogLines}`);
});

test('sprite.js re-exports FRAMING, LIP_SYNC, preload, and planLayers from sprite_layers.js', () => {
  assert.strictEqual(sprite.FRAMING, spriteLayers.FRAMING);
  assert.strictEqual(sprite.LIP_SYNC, spriteLayers.LIP_SYNC);
  assert.strictEqual(sprite.preload, spriteLayers.preload);
  assert.strictEqual(sprite.planLayers, spriteLayers.planLayers);
  assert.equal(typeof sprite.createSpriteView, 'function');
  assert.equal(typeof spriteLayers.releaseImage, 'function');
  assert.equal(typeof spriteLayers.loadImage, 'function');
  assert.equal(typeof spriteLayers.createPreloadQueue, 'function');
  assert.equal(typeof spriteLayers.frameFaces, 'function');
  assert.equal(typeof spriteLayers.faceLayerIds, 'function');
  assert.equal(typeof spriteLayers.blushLayerIds, 'function');
});

test('planLayers resolves body, face groups, blush override, fx, and z-index ranks', () => {
  const rect = { x: 0, y: 0, width: 800, height: 1600 };
  const model = {
    layers: {
      body: { file: '/l/body.webp', rect, z: 0, opacity: 1 },
      face_base: { file: '/l/face_base.webp', rect, z: 2, opacity: 1 },
      face_closed: { file: '/l/face_closed.webp', rect, z: 2, opacity: 1 },
      blush_face: { file: '/l/blush_face.webp', rect, z: 5, opacity: 0.7 },
      fx_sweat: { file: '/l/fx_sweat.webp', rect, z: 10, opacity: 1 },
    },
    looks: {
      'a/uniform': {
        crop: { left: 0, top: 0, width: 800, height: 1600 },
        body: ['body'],
        blush: [],
        fx: { sweat: ['fx_sweat'] },
        faces: {
          smile: {
            layers: ['face_base'],
            eyesClosed: false,
            blush: ['blush_face'],
            blink: { closed: 'smile_closed' },
          },
          smile_closed: {
            layers: ['face_closed'],
            eyesClosed: true,
            frameOnly: true,
          },
        },
      },
    },
  };

  const plan = sprite.planLayers(model, 'a/uniform', { face: 'smile', blush: true, fx: 'sweat' });
  assert.ok(plan);
  assert.equal(plan.base, 'smile');
  assert.equal(plan.blush, true);
  assert.equal(plan.fxName, 'sweat');
  assert.deepEqual(plan.groups, ['smile', 'smile_closed']);
  assert.deepEqual(plan.items.map(i => i.id), ['body', 'face_base', 'face_closed', 'blush_face', 'fx_sweat']);
  assert.deepEqual(plan.items.map(i => i.rank), [0, 1, 1, 2, 3]);
  assert.equal(plan.items[3].opacity, 0.7);

  // frameOnly face cannot be planned as base expression.
  assert.equal(sprite.planLayers(model, 'a/uniform', { face: 'smile_closed' }), null);
});
