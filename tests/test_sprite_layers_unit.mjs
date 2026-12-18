import test from 'node:test';
import assert from 'node:assert/strict';

import {
  FRAMING,
  PRELOAD_BUDGET,
  percent,
  releaseImage,
  loadImage,
  createPreloadQueue,
  preload,
  frameFaces,
  faceLayerIds,
  blushLayerIds,
  planLayers,
  hasMouthFrames,
  computeFraming,
  computeStagingBounds,
  collectUpcomingFaceUrls,
} from '../frontend/src/adv/sprite_layers.js';

function createMockImageClass({
  width = 100,
  height = 100,
  failLoad = false,
  failDecode = false,
  syncComplete = false,
} = {}) {
  return class MockImage {
    constructor() {
      this.naturalWidth = width;
      this.naturalHeight = height;
      this.complete = syncComplete;
      this.onload = null;
      this.onerror = null;
      this._src = '';
    }
    set src(val) {
      this._src = val;
      if (!val) return;
      queueMicrotask(() => {
        if (failLoad) this.onerror?.();
        else this.onload?.();
      });
    }
    get src() {
      return this._src;
    }
    decode() {
      if (failDecode) return Promise.reject(new Error('decode-failed'));
      return Promise.resolve();
    }
  };
}

test('percent formats ratio as percentage string', () => {
  assert.equal(percent(50, 200), '25%');
  assert.equal(percent(0, 100), '0%');
});

test('releaseImage clears handlers and src with or without removeAttribute', () => {
  let removed = false;
  const imgWithRemove = {
    onload: () => {},
    onerror: () => {},
    src: 'a.png',
    removeAttribute(attr) {
      if (attr === 'src') removed = true;
    },
  };
  releaseImage(imgWithRemove);
  assert.equal(imgWithRemove.onload, null);
  assert.equal(imgWithRemove.onerror, null);
  assert.equal(removed, true);

  const imgWithoutRemove = { onload: () => {}, onerror: () => {}, src: 'b.png' };
  releaseImage(imgWithoutRemove);
  assert.equal(imgWithoutRemove.src, '');
});

test('loadImage handles success, load error, decode error, preload-budget, and cancel', async () => {
  const OkImage = createMockImageClass({ width: 64, height: 64 });
  const ok = loadImage(OkImage, 'ok.png');
  const loaded = await ok.promise;
  assert.equal(loaded.src, 'ok.png');

  const ErrImage = createMockImageClass({ failLoad: true });
  await assert.rejects(() => loadImage(ErrImage, 'bad.png').promise, /image-load-failed/);

  const DecodeErrImage = createMockImageClass({ failDecode: true });
  await assert.rejects(() => loadImage(DecodeErrImage, 'dec.png').promise, /decode-failed/);

  const HugeImage = createMockImageClass({ width: 10000, height: 10000 });
  await assert.rejects(
    () => loadImage(HugeImage, 'huge.png', { speculative: true }).promise,
    /preload-budget/,
  );

  const ZeroImage = createMockImageClass({ width: 0, height: 100 });
  await assert.rejects(
    () => loadImage(ZeroImage, 'zero.png', { speculative: true }).promise,
    /preload-budget/,
  );

  await assert.rejects(
    () => loadImage(OkImage, 'blocked.png', { beforeDecode: () => false }).promise,
    /preload-budget/,
  );

  const cancelled = loadImage(OkImage, 'cancel.png');
  cancelled.cancel();
  await assert.rejects(() => cancelled.promise, /image-cancelled/);
});

test('preload and createPreloadQueue deduplicate, skip oversized estimates, and handle destroy', async () => {
  const OkImage = createMockImageClass({ width: 32, height: 32 });
  const results = await preload([
    'a.png',
    'a.png',
    { url: 'b.png', width: 32, height: 32 },
    { url: 'too-big.png', width: 10000, height: 10000 },
    '',
  ], { ImageClass: OkImage });
  assert.deepEqual(results, [
    { url: 'a.png', success: true },
    { url: 'b.png', success: true },
  ]);

  const queue = createPreloadQueue(OkImage);
  queue.destroy();
  assert.deepEqual(await queue.add(['c.png']), []);
});

test('frameFaces, faceLayerIds, blushLayerIds, and hasMouthFrames', () => {
  const look = {
    blush: ['look_blush'],
    faces: {
      happy: {
        layers: ['eye_open', 'mouth_closed'],
        blink: { half: 'happy_bh', closed: 'happy_bc' },
        mouth: { closed: 'happy', half: 'happy_mh', open: 'happy_mo' },
        combinedFrames: { bc_mo: 'happy_bc_mo' },
      },
      happy_bh: { layers: ['eye_half'], derived: true },
      happy_bc: { layers: ['eye_closed'], derived: true },
      happy_mh: { layers: ['mouth_half'], derived: true },
      happy_mo: { layers: ['mouth_open'], derived: true },
      happy_bc_mo: { layers: ['eye_closed', 'mouth_open'], derived: true },
      sleeping: {
        eyesClosed: true,
        layers: ['eye_closed'],
        blink: { half: 'happy_bh', closed: 'happy_bc' },
        blush: ['face_blush'],
      },
    },
  };

  assert.deepEqual(frameFaces(look, 'happy'), [
    'happy',
    'happy_bh',
    'happy_bc',
    'happy_mh',
    'happy_mo',
    'happy_bc_mo',
  ]);
  // eyesClosed: true suppresses blink partners.
  assert.deepEqual(frameFaces(look, 'sleeping'), ['sleeping']);

  assert.deepEqual(faceLayerIds(look, 'happy'), ['eye_open', 'mouth_closed']);
  assert.deepEqual(faceLayerIds(look, 'missing'), []);

  assert.deepEqual(blushLayerIds(look, 'happy', false), []);
  assert.deepEqual(blushLayerIds(look, 'happy', true), ['look_blush']);
  assert.deepEqual(blushLayerIds(look, 'sleeping', true), ['face_blush']);

  assert.equal(hasMouthFrames({ looks: { default: look } }), true);
  assert.equal(hasMouthFrames({ looks: { default: { faces: { neutral: {} } } } }), false);
  assert.equal(hasMouthFrames(null), false);
});

test('planLayers returns null for invalid inputs and plans layers with clamped opacity and z-ranks', () => {
  const model = {
    layers: {
      body: { file: 'body.png', rect: { x: 0, y: 0, width: 100, height: 200 }, z: 0, opacity: 2 },
      face: { file: 'face.png', rect: { x: 10, y: 10, width: 50, height: 50 }, z: 10, opacity: -0.5 },
      blush: { file: 'blush.png', rect: { x: 10, y: 20, width: 40, height: 20 }, z: 5 },
      sparkle: { file: 'fx.png', rect: { x: 0, y: 0, width: 100, height: 100 }, z: 20 },
    },
    looks: {
      casual: {
        crop: { width: 100, height: 200 },
        body: ['body'],
        blush: ['blush'],
        fx: { sparkle: ['sparkle'] },
        faces: {
          smile: { layers: ['face'] },
          smile_blink: { layers: ['face'], derived: true },
        },
      },
    },
  };

  assert.equal(planLayers(null, 'casual', { face: 'smile' }), null);
  assert.equal(planLayers(model, 'missing', { face: 'smile' }), null);
  assert.equal(planLayers(model, 'casual', { face: 'nonexistent' }), null);
  assert.equal(
    planLayers({ ...model, looks: { casual: { ...model.looks.casual, crop: { width: 0, height: 200 } } } }, 'casual', { face: 'smile' }),
    null,
  );

  const plan = planLayers(model, 'casual', { face: 'smile', blush: true, fx: 'sparkle' });
  assert.ok(plan);
  assert.equal(plan.fxName, 'sparkle');
  assert.equal(plan.items.length, 4);
  assert.equal(plan.items[0].opacity, 1);
  assert.equal(plan.items[1].opacity, 0);
  assert.deepEqual(plan.items.map((i) => i.rank), [0, 2, 1, 3]);
});

test('computeFraming and computeStagingBounds handle stage override, calibrated, and legacy fallback', () => {
  const stageCostume = {
    stage: { scale: 2, offset: { x: 100, y: 50 } },
    faceRect: { x: 10, y: 20, width: 150, height: 150 },
    headAnchor: { x: 50, y: 25 },
  };
  const stageResult = computeFraming(stageCostume, 300, 400);
  assert.deepEqual(stageResult.anchor, { x: 200, y: 100 });
  assert.equal(stageResult.centerX, 200);
  assert.equal(stageResult.stageStyle.width, 'calc(600 * var(--u))');

  const calibratedCostume = {
    faceRect: { x: 20, y: 30, width: 170, height: 170 },
    headAnchor: { x: 100, y: 50 },
  };
  const calResult = computeFraming(calibratedCostume, 500, 1000);
  assert.deepEqual(calResult.anchor, { x: FRAMING.centerX, y: FRAMING.headTopY });
  assert.equal(calResult.centerX, FRAMING.centerX);

  const legacyResult = computeFraming({}, 500, 1000);
  assert.equal(legacyResult.faceStyle, null);
  assert.equal(legacyResult.anchor, null);
  assert.equal(legacyResult.centerX, 1100);

  const bounds = computeStagingBounds(calibratedCostume, 1000, calResult.anchor, calResult.centerX);
  assert.equal(bounds.headY, FRAMING.headTopY);
  assert.equal(bounds.centerX, FRAMING.centerX);
});

test('collectUpcomingFaceUrls wraps around and excludes current face', () => {
  const model = {
    sprites: {
      c1: {
        a: { file: 'a.png', width: 10, height: 20 },
        b: { file: 'b.png', width: 10, height: 20 },
        c: { file: 'c.png', width: 10, height: 20 },
      },
    },
  };
  assert.deepEqual(
    collectUpcomingFaceUrls(model, { id: 'c1' }, 'b'),
    [
      { url: 'c.png', width: 10, height: 20 },
      { url: 'a.png', width: 10, height: 20 },
    ],
  );
  assert.deepEqual(collectUpcomingFaceUrls(null, { id: 'c1' }, 'a'), []);
  assert.equal(PRELOAD_BUDGET, 96 * 1024 * 1024);
});
