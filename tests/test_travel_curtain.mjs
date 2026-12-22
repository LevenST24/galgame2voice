import assert from 'node:assert/strict';
import test from 'node:test';
import { fakeDocument } from './helpers/adv_dom.mjs';
import { createBackgroundView } from '../frontend/src/adv/background.js';
import { createTravelCurtain, fadeOut } from '../frontend/src/adv/transitions.js';

const settle = async () => { for (let i = 0; i < 6; i++) await Promise.resolve(); };

function animated(element) {
  const animations = [];
  element.animate = (frames, options) => {
    let resolve, reject;
    const finished = new Promise((yes, no) => { resolve = yes; reject = no; });
    const animation = { frames, options, finished, cancelled: false, finish: resolve,
      cancel() { this.cancelled = true; reject(new Error('cancelled')); } };
    finished.catch(() => {});
    animations.push(animation); return animation;
  };
  return animations;
}

test('the place changes only while the stage is dark, and the curtain lifts again', async () => {
  const doc = fakeDocument(), stage = doc.createElement('div');
  const curtain = createTravelCurtain(stage, doc);
  const animations = animated(stage.children[0]);
  let swaps = 0;
  curtain.travel(() => { swaps += 1; });
  assert.deepEqual(animations[0].frames, [{ opacity: 0 }, { opacity: 1 }]);
  assert.equal(swaps, 0);
  animations[0].finish(); await settle();
  assert.equal(swaps, 1);
  assert.deepEqual(animations[1].frames, [{ opacity: 1 }, { opacity: 0 }]);
  animations[1].finish(); await settle();
  assert.ok(animations.every(animation => animation.cancelled), 'nothing stays over the stage');
  curtain.travel(() => { swaps += 1; });
  curtain.destroy(); await settle();
  assert.equal(swaps, 1);
  assert.equal(stage.children.length, 0);
});

test('only the story travels: a picked background and a hidden or unsupported page change at once', async () => {
  const doc = fakeDocument(), trips = [];
  class Image { constructor() { return doc.createElement('img'); } }
  const curtain = { usable: true, travel: swap => trips.push(swap) };
  const layer = doc.createElement('div');
  const view = createBackgroundView({ layer, documentObj: doc, ImageClass: Image, matchMedia: () => null, curtain,
    setTimer: () => 0, clearTimer: () => {} });
  const shown = () => layer.children.filter(el => el.classList.contains('is-visible')).map(el => el.src);
  view.setList(['home', 'park', 'sea'].map(id => ({ key: `t/${id}`, variants: { day: `/${id}.webp` } })));
  view.setSelection({ id: 't/home', time: 'day' });
  assert.deepEqual(shown(), ['/home.webp']);
  view.setSelection({ id: 't/park', time: 'day' }, { travel: true });
  assert.deepEqual(shown(), ['/home.webp'], 'the old place stays until it is dark');
  view.setSelection({ id: 't/sea', time: 'day' });
  assert.deepEqual(shown(), ['/sea.webp']);
  trips[0]();
  assert.deepEqual(shown(), ['/sea.webp'], 'an outdated trip changes nothing');
  view.setSelection({ id: 't/park', time: 'day' }, { travel: true });
  trips[1]();
  assert.deepEqual(shown(), ['/park.webp']);
  curtain.usable = false;
  view.setSelection({ id: 't/home', time: 'day' }, { travel: true });
  assert.deepEqual(shown(), ['/home.webp']);
  view.destroy();
});

test('the pose left behind fades instead of vanishing, and stops when a new line needs its place', async () => {
  const doc = fakeDocument(), element = doc.createElement('div'), animations = animated(element);
  let done = false;
  const fade = fadeOut([element, doc.createElement('div')]);
  fade.done.then(() => { done = true; });
  await settle();
  assert.equal(done, false);
  assert.deepEqual(animations[0].frames, [{ opacity: 1 }, { opacity: 0 }]);
  fade.cancel(); await settle();
  assert.equal(done, true);
  assert.equal(animations[0].cancelled, true);
});
