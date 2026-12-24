import assert from 'node:assert/strict';
import test from 'node:test';
import { edgeStyle, hasSolidBorder } from '../frontend/src/adv/sprite_edges.js';

const docWith = (alphaAt) => ({ reads: 0, createElement() {
  const doc = this;
  return { getContext: () => ({ drawImage() {}, getImageData(_x, _y, w, h) {
    doc.reads += 1;
    const data = new Uint8ClampedArray(w * h * 4);
    for (let i = 0; i < w * h; i += 1) data[i * 4 + 3] = alphaAt(i % w, Math.floor(i / w), w);
    return { data };
  } }) };
} });

test('only a picture that is solid all the way round is softened', () => {
  assert.equal(hasSolidBorder({}, docWith(() => 255)), true);
  // A cut-out that touches the bottom edge, and one clipped on both sides.
  assert.equal(hasSolidBorder({}, docWith((x, y, w) => (y > 4 && x > 3 && x < w - 3 ? 255 : 0))), false);
  assert.equal(hasSolidBorder({}, docWith((x, y) => (y > 0 ? 255 : 0))), false);
});

test('a cut-out clears the fade a card picture left on the same buffer', () => {
  const style = {};
  const solid = docWith(() => 255);
  Object.assign(style, edgeStyle({}, 'card.png', solid));
  assert.match(style.maskImage, /linear-gradient/);
  edgeStyle({}, 'card.png', solid);
  assert.equal(solid.reads, 1);
  Object.assign(style, edgeStyle({}, 'cutout.png', docWith(() => 0)));
  assert.equal(style.maskImage, '');
  assert.equal(style.maskComposite, '');
});

test('a picture that cannot be read is left alone', () => {
  assert.equal(edgeStyle({}, 'far.png', { createElement: () => ({ getContext() { throw new Error('tainted'); } }) }).maskImage, '');
  assert.equal(edgeStyle({}, 'none.png', { createElement: () => ({}) }).maskImage, '');
});
