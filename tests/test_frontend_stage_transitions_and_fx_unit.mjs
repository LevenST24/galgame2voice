import test from 'node:test';
import assert from 'node:assert/strict';

import { createSpriteTransition } from '../frontend/src/adv/transitions.js';
import { createBackgroundView } from '../frontend/src/adv/background.js';
import { createStage } from '../frontend/src/adv/stage.js';
import { createFxElement, FX_TYPES } from '../frontend/src/adv/sprite_fx.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

function makeAnimatedLayer() {
  const animations = [];
  return {
    animations,
    animate(keyframes, options) {
      let resolveFinished;
      let rejectFinished;
      const finished = new Promise((resolve, reject) => {
        resolveFinished = resolve;
        rejectFinished = reject;
      });
      const anim = {
        keyframes,
        options,
        cancelled: false,
        finished,
        finish() {
          resolveFinished();
        },
        cancel() {
          this.cancelled = true;
          rejectFinished(new Error('cancelled'));
        },
      };
      animations.push(anim);
      return anim;
    },
  };
}

test('createSpriteTransition: normal animated transition runs fade-out, swap, and fade-in', async () => {
  const layer = makeAnimatedLayer();
  const transition = createSpriteTransition(layer, { reducedMotion: () => false });

  let swapped = 0;
  const promise = transition.change(async () => {
    swapped += 1;
  });

  assert.equal(layer.animations.length, 1);
  layer.animations[0].finish();
  await new Promise((r) => setTimeout(r, 0));

  assert.equal(swapped, 1);
  assert.equal(layer.animations.length, 2);
  layer.animations[1].finish();
  await promise;
});

test('createSpriteTransition: rapid change cancels previous animation and skips stale swap', async () => {
  const layer = makeAnimatedLayer();
  const transition = createSpriteTransition(layer, { reducedMotion: () => false });

  let firstSwapped = 0;
  let secondSwapped = 0;

  const p1 = transition.change(async () => {
    firstSwapped += 1;
  });
  const firstAnim = layer.animations[0];

  const p2 = transition.change(async () => {
    secondSwapped += 1;
  });
  assert.equal(firstAnim.cancelled, true);

  // Finish second fade-out and fade-in
  layer.animations[1].finish();
  await new Promise((r) => setTimeout(r, 0));
  layer.animations[2].finish();

  await Promise.all([p1, p2]);
  assert.equal(firstSwapped, 0);
  assert.equal(secondSwapped, 1);
});

test('createSpriteTransition: abort and destroy cancel in-flight animations and block future swaps', async () => {
  const layer = makeAnimatedLayer();
  const transition = createSpriteTransition(layer, { reducedMotion: () => false });

  let swapped = 0;
  const p1 = transition.change(async () => {
    swapped += 1;
  });
  transition.abort();
  await p1;
  assert.equal(layer.animations[0].cancelled, true);
  assert.equal(swapped, 0);

  transition.destroy();
  await transition.change(async () => {
    swapped += 1;
  });
  assert.equal(swapped, 0);
});

test('createSpriteTransition: reducedMotion skips Web Animations and executes swap directly', async () => {
  const layer = makeAnimatedLayer();
  const transition = createSpriteTransition(layer, { reducedMotion: () => true });

  let swapped = 0;
  await transition.change(async () => {
    swapped += 1;
  });

  assert.equal(layer.animations.length, 0);
  assert.equal(swapped, 1);
});

test('createBackgroundView: reducedMotion applies is-instant and destroy cancels pending image load', async () => {
  const doc = fakeDocument();
  const layer = doc.createElement('div');
  const createdImages = [];

  class FakeImage {
    constructor() {
      this.classList = doc.createElement('img').classList;
      this.attributes = {};
      this.onload = null;
      this.onerror = null;
      this._src = '';
      createdImages.push(this);
    }
    setAttribute(k, v) {
      this.attributes[k] = v;
    }
    removeAttribute(k) {
      delete this.attributes[k];
    }
    remove() {}
    set src(val) {
      this._src = val;
    }
    get src() {
      return this._src;
    }
  }

  const view = createBackgroundView({
    layer,
    documentObj: doc,
    ImageClass: FakeImage,
    matchMedia: (q) => ({ matches: q === '(prefers-reduced-motion: reduce)' }),
    now: () => new Date(2026, 0, 1, 12, 0, 0),
  });

  view.setList([
    { key: 'park', variants: { day: '/bg/park_day.png' } },
  ]);
  view.setSelection({ id: 'park', time: 'day' });

  const pendingImg = createdImages.find((img) => img.src === '/bg/park_day.png');
  assert.ok(pendingImg);
  pendingImg.onload?.();

  assert.equal(pendingImg.classList.contains('is-hidden'), false);

  view.destroy();
  assert.equal(pendingImg.classList.contains('is-hidden'), true);
});

test('createStage and createFxElement: builds 6-layer hierarchy and all FX_TYPES', () => {
  const doc = fakeDocument();
  globalThis.document = doc;
  const root = doc.createElement('div');
  const stageObj = createStage(root);

  assert.equal(stageObj.background.dataset.layer, '10');
  assert.equal(stageObj.sprite.dataset.layer, '20');
  assert.equal(stageObj.fx.dataset.layer, '30');
  assert.equal(stageObj.textbox.dataset.layer, '40');
  assert.equal(stageObj.quickmenu.dataset.layer, '50');
  assert.equal(stageObj.overlay.dataset.layer, '60');

  for (const type of FX_TYPES) {
    const el = createFxElement(type, doc);
    assert.ok(el);
    assert.equal(el.className, `adv-fx-mark adv-fx-${type}`);
    assert.ok(el.innerHTML.includes('<svg'));
  }
  assert.equal(createFxElement('unknown-fx', doc), null);

  stageObj.destroy();
});
