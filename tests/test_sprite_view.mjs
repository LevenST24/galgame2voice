// The character on the stage. The fake DOM cannot paint: the tests check which images show, where and in which order.
import assert from 'node:assert/strict';
import test from 'node:test';
import { createSpriteView } from '../frontend/src/adv/sprite.js';
import { edgeStyle } from '../frontend/src/adv/sprite_edges.js';
import { createPortraitCache } from '../frontend/src/adv/portrait_cache.js';
import { createStageGuest } from '../frontend/src/adv/stage_guest.js';
import { createSpriteTransition, createTravelCurtain } from '../frontend/src/adv/transitions.js';
import { normalizePortrait } from '../frontend/src/sprite_state.js';
import { Element, fakeClock, fakeDocument, fakeFades, microtasks } from './helpers/adv_dom.mjs';

const CALIBRATED = { faceRect: { x: 200, y: 100, width: 400, height: 340 }, headAnchor: { x: 400, y: 80 } };
const files = ids => Object.fromEntries(ids.map(id => [id, { file: `/${id}`, width: 800, height: 1600 }]));
const wholeImagePack = {
  enabled: true,
  costumes: [{ id: 'one', ...CALIBRATED }, { id: 'plain' },
    { id: 'tuned', ...CALIBRATED, stage: { scale: 0.5, offset: { x: 340, y: -260 } } }],
  sprites: { one: files(['a', 'b', 'c', 'd']), plain: files(['e']), tuned: files(['f']) },
};

function layeredPack() {
  const area = { x: 300, y: 150, width: 400, height: 300 };
  const layer = (id, z, extra) => [id, { file: `/${id}`, rect: area, z, ...extra }];
  const face = (id, extra) => ({ layers: [id, 'hair'], ...extra });
  const faces = {
    smile: face('smile', { blink: { half: 'half', closed: 'closed' }, mouth: { half: 'mouth_half', open: 'mouth_open' },
      combinedFrames: { 'closed:open': 'closed_open' } }),
    shy: face('shy', { blush: ['strong_blush'], blink: { closed: 'shy_closed' }, mouth: { open: 'shy_open' } }),
    sleepy: face('sleepy', { eyesClosed: true, blink: { closed: 'closed' } }),
    plain: face('plain'),
  };
  for (const id of ['half', 'closed', 'mouth_half', 'mouth_open', 'closed_open', 'shy_closed', 'shy_open']) {
    faces[id] = face(id, { frameOnly: true });
  }
  return {
    enabled: true, version: 3, defaultPose: 'a', outfits: { uniform: {} },
    layers: Object.fromEntries([layer('body', 0, { rect: { x: 100, y: 50, width: 800, height: 1600 } }),
      layer('hair', 5), layer('blush', 3, { opacity: 0.5 }), layer('strong_blush', 3), layer('sweat', 9),
      ...Object.keys(faces).map(id => layer(id, 2))]),
    looks: { 'a/uniform': { outfit: 'uniform', pose: 'a', ...CALIBRATED, defaultFace: 'smile', faces, body: ['body'],
      crop: { left: 100, top: 50, width: 800, height: 1600 }, blush: ['blush'], fx: { sweat: ['sweat'] } } },
  };
}

const whole = (face, { costume = 'one', fx = null } = {}) =>
  ({ state: { outfit: costume, face, fx }, faceUrl: `/${face}`, costume });
const layered = (face, state) =>
  ({ isV3: true, lookKey: 'a/uniform', state: { outfit: 'uniform', face, blush: false, fx: null, ...state } });

function setup({ pack = layeredPack(), random = () => 0 } = {}) {
  const doc = fakeDocument();
  const clock = fakeClock();
  const frames = new Map();
  const h = { doc, clock, images: [], decodes: [], status: [], manual: false };
  class Picture extends Element {
    constructor() { super('img', doc); h.images.push(this); }
    decode() {
      if (!h.manual) return Promise.resolve();
      return new Promise((resolve, reject) => h.decodes.push({ image: this, url: this.src, resolve, reject }));
    }
  }
  const [spriteLayer, fxLayer, faceSlot] = ['div', 'div', 'div'].map(tag => doc.createElement(tag));
  let frameId = 0;
  h.view = createSpriteView({
    spriteLayer, fxLayer, faceSlot, documentObj: doc, ImageClass: Picture, clock, now: clock.now, random,
    onStatus: event => h.status.push(event.kind),
    raf: fn => { frames.set(++frameId, fn); return frameId; }, cancelRaf: id => frames.delete(id),
  });
  h.model = normalizePortrait(pack);
  h.view.setModel(h.model);
  const motion = spriteLayer.children[0].children[0];
  const paint = element => (element.tagName === 'IMG' ? [element.src] : element.children
    .filter(image => image.style.visibility !== 'hidden')
    .sort((a, b) => Number(a.style.zIndex) - Number(b.style.zIndex)).map(image => image.src));
  Object.assign(h, {
    spriteLayer, fxLayer, faceSlot, motion, frames,
    marks: () => fxLayer.children[0].children,
    buffers: () => [...motion.children, ...faceSlot.children],
    shown: (parent, name = 'is-visible') => parent.children.filter(el => el.classList.contains(name)),
    // What the player sees on the stage and in the face window next to the text, back to front.
    painted: () => [motion, faceSlot].map(parent => h.shown(parent)
      .filter(el => el.style.visibility !== 'hidden').flatMap(paint).join(' ').replaceAll('/', '')),
    async settle() { await microtasks(); for (const [id, fn] of [...frames]) { frames.delete(id); fn(); } },
    async commit(input, options) { const done = h.view.apply(input, options); await h.settle(); return done; },
    tick(ms) { clock.tick(ms); return h.view.getVisibleFace(); },
  });
  return h;
}
const box = el => ['left', 'top', 'width', 'height'].map(key => {
  const [, value, unit] = String(el.style[key]).match(/^(?:calc\()?(-?[\d.]+)(%?)/);
  return `${Math.round(Number(value) * 100) / 100}${unit}`;
});

for (const [kind, pack, input, missing, first, second] of [
  ['whole-image', wholeImagePack, whole, { ...whole('b'), faceUrl: '' }, ['a', 'a'], ['b', 'b']],
  ['layered', layeredPack(), id => layered({ a: 'smile', b: 'plain' }[id]), layered('no such face'),
    ['body smile hair', 'body smile hair'], ['body plain hair', 'body plain hair']],
]) {
  test(`${kind}: a line shows once all its pictures are there; the newest wins, a broken one is ignored`, async () => {
    const h = setup({ pack });
    h.manual = true;
    const load = async id => {
      const from = h.decodes.length;
      const done = h.view.apply(input(id));
      await microtasks();
      return [done, h.decodes.slice(from)];
    };
    const [old, stale] = await load('a');
    const [latest, wanted] = await load('b');
    assert.deepEqual(await old, { stale: true }, 'settles without waiting for its picture');
    for (const entry of [...wanted.slice(1), ...stale]) entry.resolve();
    await h.settle();
    assert.deepEqual(h.painted(), ['', '']);
    wanted[0].resolve();
    await h.settle();
    assert.deepEqual([(await latest).stale, h.painted()], [false, second]);
    const [failed, broken] = await load('a');
    broken[0].reject(new Error('broken'));
    await h.settle();
    assert.deepEqual([(await failed).error.message, h.status, h.painted()], ['broken', ['decode-failed'], second]);
    assert.ok([...stale, ...broken].every(entry => entry.image.src === ''), 'unused pictures are released');
  });

  for (const [action, name, argument] of [['clear', 'an empty stage'], ['destroy', 'leaving'],
    ['setModel', 'a character without art', null], ['apply', 'a line without a picture', missing]]) {
    test(`${kind}: ${name} drops the character, the line being loaded and all pictures`, async () => {
      const h = setup({ pack });
      await h.commit(input('a'));
      h.manual = true;
      const waiting = h.view.apply(input('b'));
      await microtasks();
      h.decodes.forEach(entry => entry.resolve());
      await microtasks();
      assert.equal(h.frames.size, 1);
      h.view[action](argument);
      assert.deepEqual([h.frames.size, await waiting, h.clock.timers.size], [0, { stale: true }, 0]);
      assert.deepEqual([h.painted(), h.view.getLastCommitted()], [['', ''], null]);
      assert.ok([...h.images, ...h.buffers()].every(image => !image.src && !image.onload));
      if (/destroy|setModel/.test(action)) assert.deepEqual(await h.view.apply(input('b')), { stale: true });
    });
  }

  test(`${kind}: the same picture stays put; a new one fades in over the old, which then goes`, async () => {
    const h = setup({ pack });
    const leaving = () => [h.motion, h.faceSlot].flatMap(parent => h.shown(parent, 'is-leaving'));
    await h.commit(input('b'));
    const fades = fakeFades(h.buffers());
    await h.commit(input('a'));
    const under = leaving();
    assert.deepEqual([h.painted(), under.map(el => el.classList.contains('is-hidden'))], [first, [false, false]]);
    await h.commit(input('b'));
    assert.ok(under.every(el => el.classList.contains('is-visible')), 'the buffers of an unfinished fade are reused');
    const interrupted = leaving();
    assert.deepEqual(interrupted.map(el => el.style.transition), ['none', 'none'], 'fully shown at once');
    fades.finish();
    await microtasks();
    assert.ok(interrupted.every(el => el.classList.contains('is-hidden')));
    await h.commit(input('a'), { skipping: true });
    const stage = h.shown(h.motion);
    assert.deepEqual([leaving().length, stage.map(el => el.style.transition)], [0, ['none']]);
    h.view.suspend();
    assert.deepEqual(h.painted(), [first[0], ''], 'only the face window leaves for the player');
    await h.commit(input('a'));
    assert.deepEqual([h.painted(), h.shown(h.motion), stage[0].style.opacity], [first, stage, '']);
    h.view.setModel(normalizePortrait(structuredClone(pack)), { preserveCurrent: true });
    assert.deepEqual(h.painted(), first, 'an edited portrait stays until it is drawn again');
    await h.commit(input('a'));
    assert.notEqual(h.shown(h.motion)[0], stage[0]);
  });
}

test('the character stands by its head, by the tuned position, or centred without calibration', async () => {
  const h = setup({ pack: wholeImagePack });
  for (const [input, center, stage, face] of [
    [whole('a'), '1100', ['700', '-10', '800', '1600'], ['-225', '-112.5', '900', '1800']],
    [whole('f', { costume: 'tuned' }), '540', ['340', '-260', '400', '800'], ['-225', '-112.5', '900', '1800']],
    [whole('e', { costume: 'plain' }), '1100', ['830', '0', '540', '1080'], null],
  ]) {
    await h.commit(input);
    assert.deepEqual([h.spriteLayer.style['--sprite-cx'], box(h.shown(h.motion)[0])], [center, stage], input.faceUrl);
    assert.deepEqual(h.shown(h.faceSlot).map(box), face ? [face] : [], input.faceUrl);
  }
  for (const [{ commit, view, spriteLayer, fxLayer }, input] of [[h, whole('a')], [setup(), layered('smile')]]) {
    await commit(input);
    view.setStaging({ x: 2, depth: 2 });
    const [moved, marks] = [spriteLayer, fxLayer].map(layer => layer.children[0].style.transform);
    assert.deepEqual(moved.match(/[\d.]+/g).map(value => Number(value).toFixed(2)), ['328.80', '3.60', '1.12']);
    assert.equal(marks, moved, 'marks follow the character');
  }
});

test('layers are painted by height at their place, with the blush of the line face', async () => {
  const h = setup();
  for (const [face, blush, order] of [['smile', true, 'body smile blush hair'],
    ['shy', true, 'body shy strong_blush hair'], ['shy', false, 'body shy hair']]) {
    await h.commit(layered(face, { blush }));
    assert.deepEqual(h.painted(), [order, order]);
    if (order.includes(' blush')) assert.equal(h.shown(h.motion)[0].children.at(-1).style.opacity, '0.5');
  }
  const [stage] = h.shown(h.motion);
  assert.deepEqual(box(stage.children.find(image => image.src === '/shy')), ['25%', '6.25%', '50%', '18.75%']);
  assert.equal(`${box(stage)} ${stage.className}`, '700,-10,800,1600 adv-sprite-buffer adv-layer-buffer is-visible');
  assert.equal((await h.commit(layered('closed'))).stale, true, 'an animation frame is no face');
  Object.assign(h.model.looks['a/uniform'], { faceRect: null });
  await h.commit(layered('smile'));
  assert.deepEqual(h.painted(), ['body smile hair', ''], 'no face position, no face window');
});

test('motion and marks play once at the head, are paced over the lines, and react to the player', async () => {
  const h = setup({ pack: wholeImagePack });
  const acting = () => [h.motion.className.replace('adv-sprite-motion', '').trim(), h.marks().length];
  const line = async (motion, fx, costume, face = 'a') => {
    await h.commit(whole(face, { costume, fx }), { motion });
    return acting();
  };
  assert.deepEqual(await line('nod', 'heart'), ['adv-motion-nod', 1]);
  assert.match(`${h.marks()[0].style.left} ${h.marks()[0].style.top}`, /^calc\(1100 .* calc\(70 /);
  h.motion.dispatchEvent({ type: 'animationend' });
  h.clock.tick(1200);
  assert.deepEqual(acting(), ['', 0], 'over');
  assert.deepEqual(await line('bounce', 'heart'), ['', 0], 'too soon');
  assert.deepEqual(await line(null, 'sweat'), ['', 1], 'another mark may follow');
  h.clock.tick(1800);
  assert.deepEqual(await line('nod', 'heart'), ['adv-motion-nod', 1]);
  h.clock.tick(9000);
  assert.deepEqual(await line('nod'), ['', 0], 'not on two lines in a row');
  h.view.suspend();
  assert.deepEqual(await line('nod'), ['adv-motion-nod', 0], 'but again in the next reply');
  h.clock.tick(2000);
  assert.deepEqual(await line('sigh', 'heart', 'plain', 'e'), ['adv-motion-sigh', 0], 'no head position, no mark');
  h.view.listen('你好？');
  assert.equal(acting()[0], 'adv-motion-lean-in');
  const own = setup();
  for (const [face, fx, layers, marks] of [['smile', null, 'body smile hair', 0],
    ['smile', 'sweat', 'body smile hair sweat', 0], ['smile', 'sweat', 'body smile hair', 0],
    ['plain', 'sweat', 'body plain hair', 0], ['plain', 'heart', 'body plain hair', 1]]) {
    await own.commit(layered(face, { fx }));
    assert.deepEqual([own.painted()[0], own.marks().length], [layers, marks], 'the pack may bring its own mark');
    own.view.suspend();
    assert.equal(own.painted()[0], `body ${face} hair`);
  }
});

for (const flag of ['skipping', 'reducedMotion', 'suppressActing', 'hidden']) {
  test(`${flag}: running motion and marks stop at once and the next line shows without them`, async () => {
    const h = setup({ pack: wholeImagePack });
    await h.commit(whole('a', { fx: 'heart' }), { motion: 'nod' });
    h.doc.hidden = flag === 'hidden';
    const still = () => assert.deepEqual([/adv-motion/.test(h.motion.className), h.marks().length], [false, 0]);
    h.view.apply(whole('b'), { [flag]: true });
    h.view.listen('你好？', { [flag]: true });
    still();
    h.clock.tick(3000);
    h.view.apply(whole('c', { fx: 'sweat' }), { motion: 'bounce', [flag]: true });
    await microtasks();
    assert.equal(h.frames.size, flag === 'hidden' ? 0 : 1, 'a hidden page draws no frame to wait for');
    await h.settle();
    still();
    const reduced = h.spriteLayer.classList.contains('adv-reduced-motion');
    assert.deepEqual([h.painted()[0], reduced], ['c', flag === 'reducedMotion']);
  });
}

test('eyes blink every 2 to 6 s through the half frame, in stage and face window alike', async () => {
  const h = setup();
  await h.commit(layered('smile'));
  const seen = [1999, 1, 60, 90, 60, 2000].map(ms => {
    const face = h.tick(ms);
    assert.deepEqual(h.painted(), Array(2).fill(`body ${face} hair`));
    return face;
  });
  assert.deepEqual(seen, ['smile', 'half', 'closed', 'half', 'smile', 'half']);
  const late = setup({ random: () => 0.9999 });
  await late.commit(layered('shy', { blush: true }));
  assert.deepEqual([5999, 1, 89, 1].map(late.tick), ['shy', 'shy_closed', 'shy_closed', 'shy']);
  for (const face of ['sleepy', 'plain']) {
    await h.commit(layered(face));
    assert.deepEqual([h.tick(10000), h.clock.timers.size], [face, 0]);
  }
});

test('a blink ends at once for a new line, a hidden page or the settings, and starts again after', async () => {
  const visibility = (h, hidden) => { h.doc.hidden = hidden; h.doc.dispatchEvent({ type: 'visibilitychange' }); };
  const set = options => h => h.view.setAnimationOptions(options);
  const load = h => { h.manual = true; h.view.apply(layered('shy')); };
  const loaded = async (h, how) => { await microtasks(); h.decodes.forEach(how); await h.settle(); };
  for (const [name, stop, resume] of [
    ['hidden page', h => visibility(h, true), h => visibility(h, false)],
    ['setting', set({ advBlink: false }), set({ advBlink: true })],
    ['reduced motion', set({ reducedMotion: true }), set({ reducedMotion: false })],
    ['new line', h => { load(h); set({ advBlink: true })(h); }, h => loaded(h, entry => entry.resolve())],
    ['broken new line', load, h => loaded(h, entry => entry.reject(new Error('broken')))],
  ]) {
    const h = setup();
    await h.commit(layered('smile'));
    assert.equal(h.tick(2060), 'closed');
    stop(h);
    assert.deepEqual([h.view.getVisibleFace(), h.clock.timers.size], ['smile', 0], name);
    await resume(h);
    assert.equal(h.clock.timers.size, 1, name);
    assert.equal(h.tick(2000), name === 'new line' ? 'shy_closed' : 'half', name);
  }
});

test('the mouth follows the voice of the current line, ignores spikes, blinks along, and stops with it', async () => {
  const h = setup();
  await h.commit(layered('plain'));
  const voice = { rms: 0.05, getRms() { return this.rms; } };
  const old = h.view.startLipSync({ audioPlayer: voice });
  assert.equal(h.tick(200), 'plain', 'this face has no mouth frames');
  await h.commit(layered('smile'));
  assert.equal(h.view.getVisibleFace(), 'mouth_open', 'the face came after its voice');
  const say = (rms, times = 3, paused = false) => Array.from({ length: times }, () => {
    Object.assign(voice, { rms, paused });
    return h.tick(34);
  });
  assert.deepEqual(say(0.02), ['mouth_open', 'mouth_open', 'mouth_half']);
  assert.deepEqual([...say(0.05, 1), ...say(0.02)], Array(4).fill('mouth_half'));
  assert.deepEqual([0.001, 0.05].map(rms => say(rms).at(-1)), ['smile', 'mouth_open']);
  assert.equal(say(0.05, 3, true).at(-1), 'smile', 'paused is silent');
  voice.paused = false;
  h.tick(2000 - h.clock.now() + 200);
  assert.deepEqual([60, 90, 60].map(h.tick), ['closed_open', 'half', 'mouth_open']);
  await h.commit(layered('shy'));
  assert.equal(say(0.02).at(-1), 'shy_open', 'no half frame: open');
  h.view.setAnimationOptions({ advBlink: false });
  const next = { audioPlayer: { getRms: () => 0.05 } };
  const current = h.view.startLipSync(next);
  h.view.stopLipSync(old);
  assert.equal(say(0).at(-1), 'shy_open', 'only the new line is heard');
  for (const [key, on] of [['advLipSync', true], ['reducedMotion', false]]) {
    h.view.setAnimationOptions({ [key]: !on });
    assert.deepEqual([h.view.getVisibleFace(), h.clock.timers.size], ['shy', 0], key);
    h.view.setAnimationOptions({ [key]: on });
    assert.equal(h.tick(120), 'shy_open', key);
  }
  h.view.stopLipSync(current);
  assert.deepEqual([h.view.getVisibleFace(), h.clock.timers.size], ['shy', 0]);
  assert.equal(h.view.startLipSync({ ...next, characterVoice: false }), 0, 'the player own recording');
});

test('the next faces are loaded ahead, two at a time', async () => {
  const names = h => h.images.filter(image => image.src && !image.parentNode).map(image => image.src.slice(1));
  const finish = async h => {
    for (const image of h.images) {
      image.onload?.();
      await microtasks();
    }
    return names(h);
  };
  for (const [pack, input, ahead] of [[wholeImagePack, whole('d'), ['a', 'b']],
    [layeredPack(), layered('smile'), ['shy', 'shy_closed', 'shy_open', 'sleepy']]]) {
    const h = setup({ pack });
    await h.commit(input);
    assert.deepEqual((await finish(h)).sort(), ahead);
  }
  const h = setup();
  h.view.preloadState(layered('shy'));
  assert.deepEqual(names(h), ['shy', 'hair']);
  h.view.preloadState(whole('b'));
  assert.deepEqual(await finish(h), ['shy', 'hair', 'shy_closed', 'shy_open', 'body', 'b']);
});

test('chat cards show the worn costume and load it again only when stale or forgotten', async () => {
  let [now, calls, pack] = [100000, 0, { ...wholeImagePack, signed: '/a?exp=130' }];
  const load = async () => { calls++; return pack ?? Promise.reject(new Error('offline')); };
  const cache = createPortraitCache(load, () => now);
  const card = (advOutfit, voiceProfileId = 7) => cache.avatar({ settings: { voiceProfileId, advOutfit } });
  assert.deepEqual(await card('one'),
    { rect: CALIBRATED.faceRect, layers: [{ file: '/a', width: 800, height: 1600 }] });
  assert.deepEqual((await card('plain')).rect, { x: 80, y: 80, width: 640, height: 640 }, 'guessed from the size');
  assert.deepEqual([await card('one', null), calls], [null, 1]);
  [now, pack] = [120001, layeredPack()];
  assert.deepEqual((await card()).layers.map(layer => layer.file), ['/body', '/smile', '/hair'], 'signature ran out');
  cache.forget([7]);
  pack = null;
  await assert.rejects(card(), /offline/);
  pack = wholeImagePack;
  assert.deepEqual([Boolean(await card()), calls], [true, 4], 'loaded again after a failure');
});

test('a costume or place changes only while it is dark; a newer change or leaving drops the older', async () => {
  const doc = fakeDocument();
  const [stage, animations] = [doc.createElement('div'), []];
  const animate = ([from, to]) => {
    const animation = { step: `${from.opacity}>${to.opacity}` };
    animation.finished = new Promise((finish, cancel) => { Object.assign(animation, { finish, cancel }); });
    animations.push(animation);
    return animation;
  };
  const curtain = createTravelCurtain(stage, doc);
  const sprite = stage.appendChild(doc.createElement('div'));
  for (const element of stage.children) element.animate = animate;
  const costume = createSpriteTransition(sprite);
  curtain.travel(() => {}, '第二天早上');
  for (let i = 0; i < 3; i += 1) { animations.at(-1).finish(); await microtasks(); }
  assert.deepEqual([animations.map(animation => animation.step), stage.children[0].textContent], [['0>1', '1>1', '1>0'], '第二天早上']);
  for (const [change, leave, dark, light] of [[curtain.travel, curtain.destroy, '0>1', '1>0'],
    [costume.change, costume.destroy, '1>0', '0>1']]) {
    const swaps = [];
    animations.length = 0;
    for (const name of ['old', 'new']) change(() => swaps.push(name));
    assert.deepEqual([animations.map(animation => animation.step), swaps], [[dark, dark], []]);
    animations.forEach(animation => animation.finish());
    await microtasks();
    assert.deepEqual([animations.at(-1).step, swaps], [light, ['new']]);
    animations.at(-1).finish();
    await microtasks();
    change(() => swaps.push('late'));
    leave();
    await microtasks();
    assert.deepEqual(swaps, ['new']);
  }
  assert.deepEqual(stage.children, [sprite], 'no curtain is left');
  const swaps = [];
  await createSpriteTransition(sprite, { reducedMotion: () => true }).change(() => swaps.push('at once'));
  doc.hidden = true;
  assert.deepEqual([swaps.length, curtain.usable], [1, false], 'at once without motion or on a hidden page');
});

test('the edges of a picture with its own background are softened, those of a cut-out never', () => {
  let reads = 0;
  const canvas = alpha => ({ createElement: () => ({ getContext: () => ({ drawImage() {}, getImageData: (_x, _y, w, h) => {
    reads += 1;
    return { data: Uint8ClampedArray.from({ length: w * h * 4 }, (_, i) => alpha((i >> 2) % w, Math.floor((i >> 2) / w), w)) };
  } }) }) });
  const card = canvas(() => 255);
  for (let i = 0; i < 2; i++) assert.match(edgeStyle({}, 'card.png', card).maskImage, /linear-gradient/);
  assert.equal(reads, 1, 'read once');
  for (const [url, doc] of [
    ['cutout.png', canvas((x, y, w) => (y > 4 && x > 3 && x < w - 3 ? 255 : 0))], ['top.png', canvas((x, y) => (y > 0 ? 255 : 0))],
    ['far.png', { createElement: () => ({ getContext() { throw new Error('tainted'); } }) }], ['none.png', { createElement: () => ({}) }],
  ]) assert.deepEqual(edgeStyle({}, url, doc), { maskImage: '', maskComposite: '' }, url);
});

test('a point of the window is on the face, on the body or beside the character, wherever they stand', async () => {
  const h = setup();
  assert.equal(h.view.hit(500, 100), null, 'nobody is there yet');
  await h.commit(layered('smile'));
  const shown = h.shown(h.motion)[0];
  const units = Number(/^calc\((-?[\d.]+)/.exec(shown.style.width)[1]);
  // Half a pixel to a unit, and the character has walked 100 px to the right.
  h.spriteLayer.children[0].getBoundingClientRect = () => ({ left: 100, top: 0 });
  shown.getBoundingClientRect = () => ({ width: units / 2 });
  const [centerX, headY, faceBottom] = [1100, 70, 430];
  const at = (x, y) => h.view.hit(100 + (centerX + x) / 2, y / 2);
  assert.deepEqual([at(0, headY + 10), at(150, faceBottom - 10), at(0, faceBottom + 50)], ['face', 'face', 'body']);
  assert.deepEqual([at(0, headY - 20), at(220, headY + 10), at(-300, faceBottom + 50)], [null, null, null]);
});

test('two on stage: whoever speaks is lit, a phone held upright shows only them, and leaving frees the place', async () => {
  const h = setup();
  let narrow = false, light;
  const guest = createStageGuest({ layer: h.spriteLayer, host: { setLight: level => { light = level; } },
    view: { documentObj: h.doc, ImageClass: Element, clock: h.clock, now: h.clock.now, random: () => 0, raf: fn => fn(), cancelRaf() {} },
    loadPortrait: async () => layeredPack(), isNarrow: () => narrow, onChange() {} });
  const [drawn] = h.spriteLayer.querySelector('.adv-sprite-guest').children[0].children;
  const lights = line => { guest.show(line); return [light, drawn.style.opacity === '0' ? 0 : Number(drawn.style.filter.match(/[\d.]+/)?.[0] ?? 1)]; };
  const own = { emotion: 'gentle', act: {} }, theirs = { emotion: 'gentle', act: { by: '夏' } };
  guest.set({ id: 2, name: '夏' }); await microtasks();
  assert.deepEqual([lights(own), lights(theirs), lights(null)], [[1, 0.62], [0.62, 1], [1, 1]]);
  assert.ok(guest.beside({ x: 0, depth: 1 }).x < -1);
  narrow = true;
  assert.deepEqual([lights(own), lights(theirs), lights(null)], [[1, 0], [0, 1], [1, 0]]);
  guest.set(null);
  assert.deepEqual([lights(theirs), guest.mouth('夏'), guest.beside({ x: 0, depth: 1 }).x], [[1, 0], null, 0]);
});
