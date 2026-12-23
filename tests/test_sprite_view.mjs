// The character on the stage. The fake DOM cannot paint, so these tests assert what decides the picture:
// which buffer is visible, which decoded images it holds, their order, place and visibility.
import assert from 'node:assert/strict';
import test from 'node:test';
import { createSpriteView } from '../frontend/src/adv/sprite.js';
import { createPortraitCache } from '../frontend/src/adv/portrait_cache.js';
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

for (const [kind, pack, input, first, second] of [
  ['whole-image', wholeImagePack, whole, ['a', 'a'], ['b', 'b']],
  ['layered', layeredPack(), id => layered({ a: 'smile', b: 'plain' }[id]),
    ['body smile hair', 'body smile hair'], ['body plain hair', 'body plain hair']],
]) {
  test(`${kind}: nothing shows until all pictures are decoded, then stage and face window change at once`, async () => {
    const h = setup({ pack });
    h.manual = true;
    const applied = h.view.apply(input('a'));
    await h.settle();
    h.decodes.slice(1).forEach(entry => entry.resolve());
    await h.settle();
    assert.deepEqual(h.painted(), ['', '']);
    h.decodes[0].resolve();
    await microtasks();
    assert.deepEqual(h.painted(), ['', ''], 'waits for the next frame');
    await h.settle();
    assert.equal((await applied).stale, false);
    assert.deepEqual(h.painted(), first);
  });

  test(`${kind}: the newest line wins whatever decodes first, and a broken picture keeps the old one`, async () => {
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
    for (const entry of [...wanted, ...stale]) entry.resolve();
    await h.settle();
    assert.equal((await latest).stale, false);
    assert.deepEqual(h.painted(), second);
    const [failed, broken] = await load('a');
    broken[0].reject(new Error('broken'));
    await h.settle();
    assert.ok((await failed).error);
    assert.deepEqual([h.status, h.painted()], [['decode-failed'], second]);
    assert.ok([...stale, ...broken].every(entry => entry.image.src === ''), 'unused pictures are released');
  });

  for (const action of ['clear', 'destroy', 'setModel']) {
    test(`${kind}: ${action} drops the character, the line being loaded and all pictures`, async () => {
      const h = setup({ pack });
      await h.commit(input('a'));
      h.manual = true;
      const waiting = h.view.apply(input('b'));
      await microtasks();
      h.decodes.forEach(entry => entry.resolve());
      await microtasks();
      assert.equal(h.frames.size, 1);
      h.view[action](null);
      assert.equal(h.frames.size, 0);
      assert.equal((await waiting).stale, true);
      assert.deepEqual(h.painted(), ['', '']);
      assert.ok([...h.images, ...h.buffers()].every(image => !image.src && !image.onload));
      assert.equal(h.view.getLastCommitted(), null);
      assert.equal(h.clock.timers.size, 0);
      if (action !== 'clear') assert.deepEqual(await h.view.apply(input('b')), { stale: true });
    });
  }

  test(`${kind}: the same picture stays put; only the face window leaves for the player and returns`, async () => {
    const h = setup({ pack });
    await h.commit(input('a'));
    const stage = h.shown(h.motion);
    await h.commit(input('a'));
    h.view.suspend();
    assert.deepEqual(h.painted(), [first[0], '']);
    await h.commit(input('a'));
    assert.deepEqual([h.painted(), h.shown(h.motion), stage[0].style.opacity], [first, stage, '']);
  });

  test(`${kind}: a new face fades in over the old one, which goes only when the fade has ended`, async () => {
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
    assert.deepEqual([leaving().length, h.shown(h.motion).map(el => el.style.transition)], [0, ['none']]);
    await h.commit(input('b'));
    h.view.clear();
    assert.equal(leaving().length, 0);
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
    assert.equal(h.spriteLayer.style['--sprite-cx'], center, 'where the home page centres it');
    assert.deepEqual(box(h.shown(h.motion)[0]), stage, input.faceUrl);
    assert.deepEqual(h.shown(h.faceSlot).map(box), face ? [face] : [], input.faceUrl);
  }
  const other = setup();
  await h.commit(whole('a'));
  await other.commit(layered('smile'));
  for (const { view, spriteLayer, fxLayer } of [h, other]) {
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
  assert.deepEqual(box(stage), ['700', '-10', '800', '1600']);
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
  const { left, top } = h.marks()[0].style;
  assert.deepEqual([left, top], ['calc(1100 * var(--u))', 'calc(70 * var(--u))']);
  h.motion.dispatchEvent({ type: 'animationend' });
  h.clock.tick(1200);
  assert.deepEqual(acting(), ['', 0], 'over');
  assert.deepEqual(await line('bounce', 'heart'), ['', 0], 'too soon');
  assert.deepEqual(await line(null, 'sweat'), ['', 1], 'another mark may follow');
  h.clock.tick(1800);
  assert.deepEqual(await line('nod', 'heart'), ['adv-motion-nod', 1]);
  h.clock.tick(9000);
  assert.deepEqual(await line('nod'), ['', 0], 'not on two lines in a row');
  assert.deepEqual(await line('sigh', 'heart', 'plain', 'e'), ['adv-motion-sigh', 0], 'no head position, no mark');
  h.view.listen('你好？');
  assert.equal(acting()[0], 'adv-motion-lean-in');
  const own = setup();
  for (const [face, fx, layers, marks] of [['smile', 'sweat', 'body smile hair sweat', 0],
    ['smile', 'sweat', 'body smile hair', 0], ['plain', 'heart', 'body plain hair', 1]]) {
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
    still();
    h.clock.tick(3000);
    await h.commit(whole('c', { fx: 'sweat' }), { motion: 'bounce', [flag]: true });
    still();
    assert.equal(h.painted()[0], 'c');
    assert.equal(h.spriteLayer.classList.contains('adv-reduced-motion'), flag === 'reducedMotion');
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
    ['new model', h => h.view.setModel(h.model, { preserveCurrent: true }), h => h.commit(layered('smile'))],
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

test('the mouth follows the voice level, ignores spikes, and a blink while speaking uses its own frame', async () => {
  const h = setup();
  await h.commit(layered('plain'));
  const voice = { rms: 0.05, getRms() { return this.rms; } };
  h.view.startLipSync({ audioPlayer: voice });
  assert.equal(h.tick(200), 'plain', 'this face has no mouth frames');
  await h.commit(layered('smile'));
  assert.equal(h.view.getVisibleFace(), 'mouth_open', 'the face came after its voice');
  const say = (rms, times = 3) => Array.from({ length: times }, () => { voice.rms = rms; return h.tick(34); });
  assert.deepEqual(say(0.02), ['mouth_open', 'mouth_open', 'mouth_half']);
  assert.deepEqual([...say(0.05, 1), ...say(0.02)], Array(4).fill('mouth_half'));
  assert.equal(say(0.001).at(-1), 'smile');
  say(0.05);
  voice.paused = true;
  assert.equal(say(0.05).at(-1), 'smile', 'paused is silent');
  voice.paused = false;
  h.tick(2000 - h.clock.now() + 200);
  assert.deepEqual([60, 90, 60].map(h.tick), ['closed_open', 'half', 'mouth_open']);
  await h.commit(layered('shy'));
  assert.equal(say(0.02).at(-1), 'shy_open', 'no half frame: open');
});

test('the mouth closes when its line stops or by setting; an old line cannot stop a new one', async () => {
  const h = setup();
  h.view.setAnimationOptions({ advBlink: false });
  await h.commit(layered('smile'));
  const voice = () => ({ calls: 0, getRms() { this.calls++; return 0.05; } });
  const [first, second] = [voice(), voice()];
  const [old, current] = [first, second].map(audioPlayer => h.view.startLipSync({ audioPlayer }));
  h.view.stopLipSync(old);
  assert.deepEqual([h.tick(120), first.calls], ['mouth_open', 1]);
  for (const key of ['advLipSync', 'reducedMotion']) {
    h.view.setAnimationOptions({ [key]: key === 'reducedMotion' });
    assert.deepEqual([h.view.getVisibleFace(), h.clock.timers.size], ['smile', 0], key);
    h.view.setAnimationOptions({ [key]: key !== 'reducedMotion' });
    assert.equal(h.tick(120), 'mouth_open', key);
  }
  h.view.stopLipSync(current);
  assert.deepEqual([h.view.getVisibleFace(), h.clock.timers.size], ['smile', 0]);
  assert.equal(h.view.startLipSync({ audioPlayer: second, characterVoice: false }), 0, 'the player own recording');
});

test('the next faces are loaded ahead, two at a time, at most six and within the memory budget', async () => {
  const loading = h => h.images.filter(image => image.src && !image.parentNode);
  const names = h => loading(h).map(image => image.src.slice(1));
  const finish = async (h, size = 100, rounds = 6) => {
    for (let round = 0; round < rounds; round++) {
      for (const image of loading(h)) {
        Object.assign(image, { naturalWidth: size, naturalHeight: size });
        image.onload?.();
      }
      await microtasks();
    }
  };
  for (const [pack, input, ahead] of [[wholeImagePack, whole('d'), ['a', 'b']],
    [layeredPack(), layered('smile'), ['shy', 'shy_closed', 'shy_open', 'sleepy']]]) {
    const h = setup({ pack });
    await h.commit(input);
    await finish(h);
    assert.deepEqual(names(h).sort(), ahead);
  }
  const h = setup();
  h.view.preloadState(layered('shy'));
  h.view.preloadState(whole('b'));
  h.view.preload(['/shy', { url: '/huge', width: 8192, height: 8192 }]);
  assert.deepEqual(names(h), ['shy', 'hair']);
  loading(h)[1].onerror();
  await finish(h);
  h.view.preload(['/c', '/d']);
  await finish(h);
  assert.deepEqual(names(h), ['shy_closed', 'shy_open', 'body', 'b', 'c', 'd'], 'the oldest makes room');
  h.view.preload(['/x', '/y']);
  await finish(h, 4096);
  assert.deepEqual(names(h), ['y'], 'only one 64 MB picture fits');
});

test('chat cards show the worn costume and load it again only when stale or forgotten', async () => {
  let [now, calls, pack] = [100000, 0, { ...wholeImagePack, signed: '/a?exp=130' }];
  const load = async () => { calls++; if (!pack) throw new Error('offline'); return pack; };
  const cache = createPortraitCache(load, () => now);
  const card = (advOutfit, voiceProfileId = 7) => cache.avatar({ settings: { voiceProfileId, advOutfit } });
  const layers = [{ file: '/a', width: 800, height: 1600 }];
  assert.deepEqual(await card('one'), { rect: CALIBRATED.faceRect, layers });
  assert.deepEqual((await card('plain')).rect, { x: 80, y: 80, width: 640, height: 640 }, 'guessed from the size');
  assert.deepEqual([await card('one', null), calls], [null, 1]);
  now = 120001;
  pack = layeredPack();
  assert.deepEqual((await card()).layers.map(layer => layer.file), ['/body', '/smile', '/hair'], 'signature ran out');
  cache.forget([7]);
  pack = null;
  await assert.rejects(card(), /offline/);
  pack = wholeImagePack;
  assert.ok(await card());
  cache.forget();
  await card();
  assert.equal(calls, 5);
});

test('a costume or place changes only while it is dark; a newer change or leaving drops the older', async () => {
  const doc = fakeDocument();
  const [stage, animations] = [doc.createElement('div'), []];
  const animate = ([from, to]) => {
    const animation = { step: `${from.opacity}>${to.opacity}` };
    animation.finished = new Promise((finish, cancel) => { Object.assign(animation, { finish, cancel }); });
    animation.finished.catch(() => {});
    animations.push(animation);
    return animation;
  };
  const curtain = createTravelCurtain(stage, doc);
  const sprite = stage.appendChild(doc.createElement('div'));
  for (const element of stage.children) element.animate = animate;
  assert.equal(curtain.usable, true);
  const costume = createSpriteTransition(sprite);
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
  let swapped = false;
  await createSpriteTransition(sprite, { reducedMotion: () => true }).change(() => { swapped = true; });
  assert.equal(swapped, true, 'reduced motion changes at once');
});
