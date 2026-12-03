import test from 'node:test';
import assert from 'node:assert/strict';
import { createSpriteView, FRAMING, preload } from '../frontend/src/adv/sprite.js';
import { fakeFades, microtasks } from './helpers/adv_dom.mjs';

class FakeElement {
  constructor(tagName = 'div') {
    this.tagName = tagName;
    const classes = new Set();
    this.classList = classes;
    classes.add = (...names) => names.forEach(n => Set.prototype.add.call(classes, n));
    classes.remove = (...names) => names.forEach(n => Set.prototype.delete.call(classes, n));
    classes.contains = name => Set.prototype.has.call(classes, name);
    Object.assign(this, { style: {}, children: [], src: '', naturalWidth: 800, naturalHeight: 1600, width: 800, height: 1600 });
    this._listeners = new Map();
  }
  set innerHTML(val) { this.children = []; this._innerHTML = val; }
  get innerHTML() { return this._innerHTML || ''; }
  get className() { return [...this.classList].join(' '); }
  set className(val) {
    this.classList.clear();
    String(val || '').split(/\s+/).filter(Boolean).forEach(n => Set.prototype.add.call(this.classList, n));
  }
  appendChild(child) { this.children.push(child); return child; }
  remove() { this._removed = true; }
  addEventListener(event, fn) {
    if (!this._listeners.has(event)) this._listeners.set(event, []);
    this._listeners.get(event).push(fn);
  }
  removeEventListener(event, fn) {
    const list = this._listeners.get(event);
    const idx = list ? list.indexOf(fn) : -1;
    if (idx !== -1) list.splice(idx, 1);
  }
  dispatchEvent(event) { for (const fn of this._listeners.get(event.type) || []) fn(event); }
  decode() { return Promise.resolve(); }
}

function setupView() {
  const rafQueue = [];
  const doc = { createElement: tag => new FakeElement(tag), hidden: false };
  const spriteLayer = new FakeElement('div');
  const fxLayer = new FakeElement('div');
  const faceSlot = new FakeElement('div');
  const imageOptions = { naturalWidth: 800, naturalHeight: 1600, decode: null };
  class DetachedImage extends FakeElement {
    constructor() {
      super('img');
      this.naturalWidth = imageOptions.naturalWidth;
      this.naturalHeight = imageOptions.naturalHeight;
    }
    decode() { return imageOptions.decode ? imageOptions.decode() : Promise.resolve(); }
  }
  const flushRaf = () => { const q = [...rafQueue]; rafQueue.length = 0; q.forEach(cb => cb()); };
  const waitForRaf = async () => {
    for (let i = 0; i < 100 && rafQueue.length === 0; i += 1) await new Promise(resolve => setTimeout(resolve, 0));
  };
  const view = createSpriteView({
    spriteLayer, fxLayer, faceSlot, onStatus: () => {}, raf: cb => { rafQueue.push(cb); }, documentObj: doc, ImageClass: DetachedImage,
  });
  const model = createTestModel();
  view.setModel(model);
  const motion = spriteLayer.children[0].children[0];
  return {
    view, model, spriteLayer, fxLayer, faceSlot, imageOptions, flushRaf, waitForRaf, rafQueue, motion,
    stage: [motion.children[0], motion.children[1]],
    face: [faceSlot.children[0], faceSlot.children[1]],
    async commit(input, options) {
      const pending = view.apply(input, options);
      await waitForRaf(); flushRaf(); await pending;
    },
  };
}

function createTestModel() {
  const calibrated = { faceRect: { x: 175, y: 0, width: 362, height: 325 }, headAnchor: { x: 356, y: 2 } };
  return {
    defaultCostume: 'uniform',
    costumes: [
      { id: 'uniform', ...calibrated },
      { id: 'stage_custom', ...calibrated, stage: { scale: 0.8, offset: { x: 340, y: -260 } } },
      { id: 'legacy' },
    ],
    sprites: {
      uniform: { '01': { file: '/uniform/01.webp' }, '02': { file: '/uniform/02.webp' } },
      stage_custom: { '01': { file: '/stage_custom/01.webp' } },
      legacy: { '01': { file: '/legacy/01.png' } },
    },
  };
}

const uniform01 = { state: { outfit: 'uniform', face: '01' }, faceUrl: '/uniform/01.webp' };
const visible = el => el.classList.contains('is-visible');

test('nothing is visible before decode', async () => {
  const { view, stage: [stageImgA, stageImgB], flushRaf, waitForRaf, imageOptions } = setupView();
  const decodeWaiters = [];
  imageOptions.decode = () => new Promise(resolve => decodeWaiters.push(resolve));
  const applyPromise = view.apply(uniform01);
  assert.equal(visible(stageImgB), false);
  assert.equal(visible(stageImgA), false);
  decodeWaiters.forEach(resolve => resolve());
  await waitForRaf();
  flushRaf();
  await applyPromise;
  assert.equal(visible(stageImgB), true);
  assert.equal(visible(stageImgA), false);
});

test('stage and crop swap in one frame with the same revision', async () => {
  const h = setupView();
  assert.notEqual(h.faceSlot.style.position, 'relative');
  await h.commit(uniform01);
  assert.equal(visible(h.stage[1]), true);
  assert.equal(visible(h.face[1]), true);
  assert.equal(h.stage[0].classList.contains('is-hidden'), true);
  assert.equal(h.face[0].classList.contains('is-hidden'), true);
  const comm = h.view.getLastCommitted();
  assert.ok(comm);
  assert.equal(comm.revision, h.view.getRevision());
});

test('a stale decode after setModel paints nothing', async () => {
  const { view, stage: [, stageImgB], flushRaf, imageOptions } = setupView();
  let resolveOldDecode;
  imageOptions.decode = () => new Promise(resolve => { resolveOldDecode = resolve; });
  const firstApply = view.apply(uniform01);
  view.setModel(null);
  resolveOldDecode();
  await firstApply;
  flushRaf();
  assert.equal(visible(stageImgB), false);
  assert.equal(view.getLastCommitted(), null);
});

test('reduced motion skips the crossfade', async () => {
  const h = setupView();
  await h.commit(uniform01, { reducedMotion: true });
  assert.equal(visible(h.stage[1]), true);
  assert.equal(visible(h.face[1]), true);
  for (const el of [h.spriteLayer, h.fxLayer, h.faceSlot]) assert.equal(el.classList.contains('adv-reduced-motion'), true);
  await h.commit({ state: { outfit: 'uniform', face: '02' }, faceUrl: '/uniform/02.webp' }, { reducedMotion: false });
  for (const el of [h.spriteLayer, h.fxLayer, h.faceSlot]) assert.equal(el.classList.contains('adv-reduced-motion'), false);
});

test('framing and crop math for the calibrated, stage-override and legacy cases', async () => {
  const h = setupView();
  const [stageImgA, stageImgB] = h.stage;
  const faceImgB = h.face[1];
  const box = el => [el.style.left, el.style.top, el.style.width, el.style.height];
  const calc = (...values) => values.map(v => `calc(${v} * var(--u))`);

  // Calibrated: the face height maps to FRAMING.faceHeightU, anchored at the head.
  h.imageOptions.naturalWidth = 792;
  h.imageOptions.naturalHeight = 1623;
  await h.commit({ ...uniform01, costume: h.model.costumes[0] });
  const scale = FRAMING.faceHeightU / 325;
  assert.deepEqual(box(stageImgB), calc(FRAMING.centerX - 356 * scale, FRAMING.headTopY - 2 * scale, 792 * scale, 1623 * scale));
  const faceScale = 450 / 362;
  assert.deepEqual(box(faceImgB), calc(-175 * faceScale, 0, 792 * faceScale, 1623 * faceScale));
  assert.equal(faceImgB.style.display, '');

  // Stage override: explicit scale and offset.
  await h.commit({ state: { outfit: 'stage_custom', face: '01' }, faceUrl: '/stage_custom/01.webp', costume: h.model.costumes[1] });
  assert.deepEqual(box(stageImgA), calc(340, -260, 792 * 0.8, 1623 * 0.8));

  // Legacy 351x1080 without calibration: full height, centred at x=1100.
  h.imageOptions.naturalWidth = 351;
  h.imageOptions.naturalHeight = 1080;
  await h.commit({ state: { outfit: 'legacy', face: '01' }, faceUrl: '/legacy/01.png', costume: h.model.costumes[2] });
  assert.deepEqual(box(stageImgB), calc(1100 - 351 / 2, 0, 351, 1080));
  assert.equal(faceImgB.style.display, 'none', 'Legacy pack has no face crop');
});

test('a motion class is applied, then cleared, and suppressed while skipping', async () => {
  const h = setupView();
  await h.commit(uniform01, { motion: 'nod' });
  assert.equal(h.motion.classList.contains('adv-motion-nod'), true);
  h.motion.dispatchEvent({ type: 'animationend' });
  assert.equal(h.motion.classList.contains('adv-motion-nod'), false);
  for (const flag of ['skipping', 'reducedMotion', 'suppressActing']) {
    await h.commit(uniform01, { motion: 'bounce', [flag]: true });
    assert.equal(h.motion.classList.contains('adv-motion-bounce'), false, flag);
  }
});

test('an fx is placed at mapped headAnchor, then expires at 1200ms', async () => {
  const h = setupView();
  await h.commit({ state: { outfit: 'uniform', face: '01', fx: 'sweat' }, faceUrl: '/uniform/01.webp' });
  const marks = h.fxLayer.children[0].children;
  assert.equal(marks.length, 1);
  assert.equal(marks[0].classList.contains('adv-fx-sweat'), true);
  assert.equal(marks[0].style.left, `calc(${FRAMING.centerX} * var(--u))`);
  assert.equal(marks[0].style.top, `calc(${FRAMING.headTopY} * var(--u))`);
  await new Promise(r => setTimeout(r, 1250));
  assert.equal(h.fxLayer.children[0].children.length, 0, 'FX should expire after 1200ms');
  await h.commit({ state: { outfit: 'legacy', face: '01', fx: 'sweat' }, faceUrl: '/legacy/01.png', costume: h.model.costumes[2] });
  assert.equal(h.fxLayer.children[0].children.length, 0, 'No fx when headAnchor is absent');
});

test('the preload caps', async () => {
  const requested = [];
  let concurrent = 0;
  let maxObservedConcurrent = 0;
  class FakePreloadImage {
    constructor() { this.naturalWidth = 800; this.naturalHeight = 1600; }
    removeAttribute() {}
    set src(url) {
      requested.push(url);
      concurrent++;
      maxObservedConcurrent = Math.max(maxObservedConcurrent, concurrent);
      setTimeout(() => {
        concurrent--;
        if (typeof this.onload === 'function') this.onload();
      }, 5);
    }
  }
  const urls = Array.from({ length: 8 }, (_, i) => `/face/0${i + 1}.png`);
  const results = await preload(urls, { maxConcurrent: 2, maxUrls: 6, ImageClass: FakePreloadImage });
  assert.equal(results.length, 6, 'Should cap total URLs to 6');
  assert.equal(requested.length, 6);
  assert.ok(maxObservedConcurrent <= 2, `Concurrent requests was ${maxObservedConcurrent}, expected <= 2`);
});

test('staging and acting use separate transforms and fx follows the stage', async () => {
  const h = setupView();
  h.view.setStaging({ x: 1, depth: 2 });
  await h.commit({ state: { outfit: 'uniform', face: '01', fx: 'heart' }, faceUrl: '/uniform/01.webp' }, { motion: 'nod' });
  const staging = h.spriteLayer.children[0];
  assert.match(staging.style.transform, /scale\(/);
  assert.equal(h.fxLayer.children[0].style.transform, staging.style.transform);
  assert.equal(h.motion.classList.contains('adv-motion-nod'), true);
  h.view.setStaging({ x: 0, depth: 1 }, { instant: true });
  assert.equal(staging.style.transition, 'none');
  assert.equal(h.motion.classList.contains('adv-motion-nod'), true);
  h.view.destroy();
});

async function show(harness, face, options) {
  const result = harness.view.apply({ state: { outfit: 'uniform', face }, faceUrl: `/uniform/${face}.webp` }, options);
  await Promise.race([result, harness.waitForRaf()]);
  harness.flushRaf();
  await result;
  await microtasks();
  return result;
}

test('a line or a closed LOG with the face already on stage leaves the stage untouched', async () => {
  const h = setupView();
  h.view.setModel(createTestModel());
  const [stageA, stageB] = h.spriteLayer.children[0].children[0].children;
  const [faceA, faceB] = h.faceSlot.children;
  await show(h, '01');
  assert.equal(stageB.classList.contains('is-visible'), true);
  await show(h, '01');
  assert.equal(h.rafQueue.length, 0);
  assert.equal(h.view.getActiveSlot(), 'B', 'no second copy is swapped in');
  for (const el of [stageB, faceB]) {
    assert.equal(el.classList.contains('is-visible'), true);
    assert.equal(el.classList.contains('is-hidden'), false, 'the visible copy does not fade out');
    assert.notEqual(el.style.opacity, '0');
  }
  assert.equal(stageA.classList.contains('is-visible'), false, 'the other buffer does not fade in');

  // LOG, config and the drawer suspend the line: the face window returns,
  // the stage stays as it is.
  h.view.suspend();
  assert.equal(faceB.classList.contains('is-hidden'), true);
  await show(h, '01');
  assert.equal(h.view.getActiveSlot(), 'B');
  assert.equal(faceB.classList.contains('is-visible'), true);
  assert.equal(faceB.style.visibility, 'visible');
  assert.equal(faceA.classList.contains('is-visible'), false);
  assert.equal(stageB.classList.contains('is-visible'), true);
  assert.equal(h.view.getLastCommitted().revision, h.view.getRevision());
});

test('a SKIP swap is immediate: neither buffer runs the opacity transition', async () => {
  const h = setupView();
  h.view.setModel(createTestModel());
  const [stageA, stageB] = h.spriteLayer.children[0].children[0].children;
  const [faceA, faceB] = h.faceSlot.children;
  const fades = fakeFades([stageA, stageB, faceA, faceB]);
  await show(h, '01');
  fades.finish();
  await microtasks();
  await show(h, '02', { skipping: true });
  for (const el of [stageA, faceA]) {
    assert.equal(el.classList.contains('is-visible'), true);
    assert.equal(el.style.transition, 'none', 'the incoming copy appears at once');
  }
  for (const el of [stageB, faceB]) {
    assert.equal(el.classList.contains('is-hidden'), true);
    assert.equal(el.style.transition, 'none', 'the outgoing copy goes at once');
  }
  // The next ordinary line fades again.
  await show(h, '01');
  assert.equal(stageB.style.transition, '');
});

test('a new face fades in over the old one, which stays opaque until the fade ends', async () => {
  const h = setupView();
  h.view.setModel(createTestModel());
  const [stageA, stageB] = h.spriteLayer.children[0].children[0].children;
  const [faceA, faceB] = h.faceSlot.children;
  const fades = fakeFades([stageA, stageB, faceA, faceB]);
  await show(h, '01');
  fades.finish();
  await microtasks();

  await show(h, '02');
  for (const el of [stageA, faceA]) assert.equal(el.classList.contains('is-visible'), true);
  for (const el of [stageB, faceB]) {
    assert.equal(el.classList.contains('is-hidden'), false, 'the old face stays under the fade');
    assert.equal(el.classList.contains('is-leaving'), true);
  }
  fades.finish(stageA);
  fades.finish(faceA);
  await microtasks();
  for (const el of [stageB, faceB]) {
    assert.equal(el.classList.contains('is-hidden'), true, 'the old face goes once the new one is opaque');
    assert.equal(el.classList.contains('is-leaving'), false);
  }

  // A line during a fade shows the fading face fully before reusing the old buffer.
  await show(h, '01');
  for (const el of [stageB, faceB]) assert.equal(el.classList.contains('is-visible'), true);
  for (const el of [stageA, faceA]) assert.equal(el.classList.contains('is-leaving'), true);
  await show(h, '02');
  for (const el of [stageA, faceA]) assert.equal(el.classList.contains('is-visible'), true);
  for (const el of [stageB, faceB]) {
    assert.equal(el.classList.contains('is-leaving'), true);
    assert.equal(el.style.transition, 'none', 'the interrupted fade ends opaque at once');
  }
  fades.finish();
  await microtasks();
  assert.equal(stageB.classList.contains('is-hidden'), true);

  // Clearing the stage drops a fade in progress.
  await show(h, '01');
  h.view.clear();
  for (const el of [stageA, stageB]) {
    assert.equal(el.classList.contains('is-leaving'), false);
    assert.equal(el.classList.contains('is-hidden'), true);
  }
});
