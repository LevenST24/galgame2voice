import test from 'node:test';
import assert from 'node:assert/strict';
import { normalizePortrait, resolveLookLayers, resolveSpriteState, storedPose } from '../frontend/src/sprite_state.js';

const parts = (...ids) => ids.map(romaji => ({ romaji }));
const pool = (...entries) => entries.map(([id, strength]) => ({ id, strength }));
const sprites = (costume, ids) => Object.fromEntries(ids.map(id => [id, { file: `/${costume}/${id}.png` }]));
const GEOMETRY = {
  faceRect: { x: 100, y: 50, width: 300, height: 320 }, headAnchor: { x: 250, y: 10 },
  crop: { left: 50, top: 20, width: 600, height: 1200 }, stage: { scale: 0.9, offset: { x: 100, y: -50 } },
};

const wholeImageModel = (expressions = {}) => normalizePortrait({
  enabled: true,
  default_costume: 'casual',
  costumes: [{ id: 'casual' }, { id: 'uniform' }],
  sprites: { casual: sprites('casual', ['01', '01h', '02', '03', '04']), uniform: sprites('uniform', ['01', '02']) },
  faces: {
    '01': { label: 'Smile', blush: '01h', parts: parts('brow_a', 'eye_a', 'mouth_a') },
    '02': { label: 'Grin', parts: parts('brow_a', 'eye_a', 'mouth_b') },
    '03': { label: 'Shy Look', blush: '01h', parts: parts('brow_b', 'eye_c', 'mouth_c') },
    '04': { label: 'Surprised', parts: parts('brow_b', 'eye_a', 'mouth_b') },
  },
  expression_sets: { gentle: pool(['01', 2], ['02', 1]), happy: pool(['01', 1], ['02', 3], ['04', 4]),
    shy: pool(['03', 2]), ...expressions },
});

const FACES = { smile: {}, plain: {}, shut: { frameOnly: true } };
const GENTLE = { gentle: pool(['smile', 2]) };
function layeredModel({ faces = FACES, sets = GENTLE, defaultFace = 'smile', facts = {} } = {}) {
  const ids = Object.keys(faces);
  const layer = (id, z) => [id, { file: `/${id}`, rect: { x: 0, y: 0, width: 10, height: 20 }, z }];
  const look = (pose, outfit, extra) => [`${pose}/${outfit}`, {
    pose, outfit, body: ['top', 'body'], defaultFace, ...GEOMETRY, ...extra,
    faces: Object.fromEntries(ids.map(id => [id, { layers: [`face_${id}`], ...faces[id] }])),
  }];
  return normalizePortrait({
    version: 3, enabled: true, default_pose: 'stand', outfits: { uniform: { name: 'Uniform' }, casual: {} },
    layers: Object.fromEntries([layer('top', 50), layer('body', 0), layer('blush', 20), layer('sweat', 30),
      ...ids.map(id => layer(`face_${id}`, 10))]),
    faces: Object.fromEntries(ids.map(id => [id, { label: id.toUpperCase(), ...facts[id] }])),
    looks: Object.fromEntries([look('stand', 'uniform', { blush: ['blush'], fx: { sweat: ['sweat'] } }),
      look('cross', 'uniform'), look('stand', 'casual')]),
    expression_sets: sets,
  });
}
const faceOf = (model, prev, intent, ctx) => resolveSpriteState(model, prev, intent, ctx).state.face;

test('a portrait payload becomes a model only when there is art, and broken geometry is dropped', () => {
  for (const payload of [null, { enabled: false, costumes: [{ id: 'a' }] }, { enabled: true, costumes: [{}] }]) {
    assert.equal(normalizePortrait(payload), null);
  }
  assert.equal(resolveSpriteState(null, null, { emotion: 'gentle' }), null);
  const model = normalizePortrait({ enabled: true, defaultCostume: 'removed', costumes: {
    casual: { ...GEOMETRY, crop: { x: 1, y: 2, width: 3, height: 4 } },
    broken: { faceRect: { x: 0, y: 0, width: -1, height: 1 }, headAnchor: { x: 'bad', y: 0 },
      crop: { width: 0, height: 10 }, stage: { scale: 0, offset: { x: 0, y: 0 } } },
  } });
  assert.equal(model.defaultCostume, 'casual');
  assert.deepEqual(model.costumes, [
    { id: 'casual', name: 'casual', icon: '👗', ...GEOMETRY, crop: { left: 1, top: 2, width: 3, height: 4 } },
    { id: 'broken', name: 'broken', icon: '👗' },
  ]);
  const layered = layeredModel();
  assert.deepEqual([layered.defaultCostume, layered.costumes[0]],
    ['uniform', { id: 'uniform', name: 'Uniform', icon: '👗', ...GEOMETRY }]);
});

test('whole-image face: named face, strongest of the emotion, then the closest one not shown lately', () => {
  const model = wholeImageModel();
  const at = (face, recentFaces = []) => ({ state: { outfit: 'casual', face }, recentFaces });
  for (const [label, prev, intent, expected] of [
    ['by id', null, { emotion: 'gentle', act: { face: '02' } }, '02'],
    ['by label', null, { emotion: 'gentle', act: { face: 'Shy Look' } }, '03'],
    ['unknown face uses the emotion', null, { emotion: 'shy', act: { face: 'nope' } }, '03'],
    ['strongest, not first', at('03'), { emotion: 'happy' }, '04'],
    ['emotion without faces uses gentle', null, { emotion: 'sad' }, '01'],
    ['shared parts win', at('01'), { emotion: 'happy' }, '02'],
    ['recent face skipped', at('01', ['02']), { emotion: 'happy' }, '04'],
    ['all recent: best again', at('01', ['02', '04']), { emotion: 'happy' }, '02'],
    ['thinking keeps the face', at('04'), { emotion: 'thinking' }, '04'],
  ]) assert.equal(faceOf(model, prev, intent), expected, label);
  const thinking = wholeImageModel({ gentle: [], happy: [], thinking: pool(['04', 1]) });
  assert.equal(faceOf(thinking, at('02'), { emotion: 'thinking' }), '04');
  assert.equal(faceOf(thinking, null, { emotion: 'happy' }), '01', 'no usable pool: any picture of the costume');
  assert.deepEqual(resolveSpriteState(model, at('01', ['03', '04', '02']), { emotion: 'shy' }).recentFaces,
    ['04', '02', '01']);
});

test('a costume switch keeps the face when the new costume has it, else picks one it has', () => {
  const model = wholeImageModel();
  const wear = (face, costume, emotion = 'happy') =>
    resolveSpriteState(model, { state: { outfit: 'casual', face }, recentFaces: ['04'] }, { emotion }, { costume });
  const kept = wear('02', 'uniform', 'gentle');
  assert.deepEqual([kept.state.outfit, kept.faceUrl, kept.recentFaces], ['uniform', '/uniform/02.png', []]);
  assert.equal(wear('03', 'uniform').faceUrl, '/uniform/02.png');
  assert.equal(wear('02', 'removed costume').state.outfit, 'casual');
  const layered = layeredModel();
  const crossed = resolveSpriteState(layered, null, { act: { pose: 'cross', face: 'plain' } });
  const changed = resolveSpriteState(layered, crossed, { emotion: 'gentle' }, { costume: 'casual' });
  assert.deepEqual([changed.lookKey, changed.state.face], ['stand/casual', 'plain'], 'no such pose in this outfit');
});

test('blush follows the line first, then affection, and only shows where there is art for it', () => {
  const model = wholeImageModel();
  const layered = layeredModel();
  for (const [emotion, blush, affectionLevel, expected] of [
    ['gentle', true, 1, true],
    ['shy', false, 5, false],
    ['shy', undefined, 1, false],
    ['shy', undefined, 2, true],
    ['gentle', undefined, 2, false],
    ['gentle', undefined, 3, true],
  ]) {
    const label = `${emotion} ${blush} at ${affectionLevel}`;
    const flat = resolveSpriteState(model, null, { emotion, act: { face: '01', blush } }, { affectionLevel });
    assert.deepEqual([flat.state.blush, flat.state.face, flat.faceUrl],
      [expected, '01', expected ? '/casual/01h.png' : '/casual/01.png'], label);
    const stacked = resolveSpriteState(layered, null, { emotion, act: { blush } }, { affectionLevel });
    assert.equal(stacked.state.blush, expected, label);
    assert.equal(stacked.activeLayers.some(layer => layer.id === 'blush'), expected, label);
  }
  assert.equal(resolveSpriteState(model, null, { act: { face: '02', blush: true } }).faceUrl, '/casual/02.png');
  assert.equal(resolveSpriteState(layered, null, { act: { pose: 'cross', blush: true } }).state.blush, false);
  const pale = layeredModel({ faces: { smile: { blush: [] } } });
  assert.equal(resolveSpriteState(pale, null, { act: { blush: true } }).state.blush, false, 'this face never blushes');
});

test('layered face: named face, emotion, gentle, then the default face; animation frames are never picked', () => {
  const sets = { gentle: pool(['shut', 9], ['smile', 2]), angry: pool(['plain', 1]), sad: [], thinking: [] };
  const model = layeredModel({ sets });
  const prev = resolveSpriteState(model, null, { act: { face: 'plain' } });
  for (const [label, before, intent, expected] of [
    ['by id', null, { act: { face: 'plain' } }, 'plain'],
    ['by label', null, { act: { face: 'PLAIN' } }, 'plain'],
    ['unknown face uses the emotion', null, { emotion: 'angry', act: { face: 'pout' } }, 'plain'],
    ['a frame named by id', null, { act: { face: 'shut' } }, 'smile'],
    ['a frame named by label', null, { act: { face: 'SHUT' } }, 'smile'],
    ['empty pool uses gentle', prev, { emotion: 'sad' }, 'smile'],
    ['thinking keeps the face', prev, { emotion: 'thinking' }, 'plain'],
  ]) assert.equal(faceOf(model, before, intent), expected, label);
  const faces = { shut: { frameOnly: true }, plain: {}, smile: {} };
  assert.equal(faceOf(layeredModel({ faces, sets: {} }), null, { emotion: 'sad' }), 'smile');
  assert.equal(faceOf(layeredModel({ faces, sets: {}, defaultFace: 'shut' }), null, { emotion: 'sad' }), 'plain');
});

test('layered face: a face that can move wins a tie, but not over a stronger, closer or fresher one', () => {
  const [mouth, blink] = [{ mouth: { open: 'o' } }, { blink: { closed: 'c' } }];
  const [near, prev] = [{ parts: parts('eye_a', 'mouth_a') }, { state: { outfit: 'uniform', face: 'base' } }];
  const same = { still: { label: 'Happy' }, lively: { label: 'Happy' } };
  for (const [lively, entries, expected, facts, act, before = null] of [
    [mouth, [['still', 2], ['lively', 2]], 'lively'],
    [{ ...mouth, ...blink }, [['lively', 1], ['still', 3]], 'still'],
    [mouth, [['still', 2], ['lively', 2]], 'lively', same, { face: 'Happy' }],
    [blink, [['still', 0]], 'lively', same, { face: 'Happy' }],
    [mouth, [['still', 3], ['lively', 1]], 'still', same, { face: 'Happy' }],
    [mouth, [['base', 0], ['lively', 3], ['still', 1]], 'still', { base: near, still: near }, {}, prev],
    [mouth, [['base', 0], ['still', 2], ['lively', 2]], 'lively', { base: near, still: near, lively: near }, {}, prev],
    [{}, [['base', 0], ['still', 1], ['lively', 2]], 'still', {}, {}, { ...prev, recentFaces: ['lively'] }],
    [{}, [['base', 0], ['still', 1], ['lively', 2]], 'lively', {}, {}, { ...prev, recentFaces: ['lively', 'still'] }],
  ]) {
    const model = layeredModel({ faces: { base: {}, still: {}, lively }, sets: { gentle: pool(...entries) }, facts });
    assert.equal(faceOf(model, before, { emotion: 'gentle', act }), expected, JSON.stringify([lively, entries]));
  }
});

test('the pose stays between lines, starts from the stored reply, and an unknown pose is ignored', () => {
  const model = layeredModel();
  const poseOf = (prev, act, ctx) => resolveSpriteState(model, prev, { act }, ctx).state.pose;
  const crossed = resolveSpriteState(model, null, { act: { pose: 'cross' } });
  assert.deepEqual([crossed.lookKey, poseOf(crossed, {}), poseOf(crossed, { pose: 'unknown' })],
    ['cross/uniform', 'cross', 'cross']);
  assert.deepEqual([poseOf(null, {}), poseOf(null, {}, { pose: 'cross' }), poseOf(null, {}, { pose: 'retired' })],
    ['stand', 'cross', 'stand']);
  assert.equal(poseOf({ state: { ...crossed.state, pose: 'stand' } }, {}, { pose: 'cross' }), 'stand');
  const messages = [{ role: 'assistant', lines: [{ act: { pose: 'old' } }] },
    ...Array.from({ length: 20 }, () => ({ role: 'user', lines: [{ act: { pose: 'mine' } }] }))];
  assert.equal(storedPose(messages), null, 'only the 20 latest messages count, as on the server');
  assert.equal(storedPose([...messages, { role: 'assistant', lines: [{ act: { pose: 'sit' } }, {}] }]), 'sit');
});

test('layers are stacked by height, ties keep their order, and effects only draw where the look has them', () => {
  const model = layeredModel();
  const ids = (look, face, blush, fx) => resolveLookLayers(model, look, face, blush, fx).map(layer => layer.id);
  assert.deepEqual(ids('stand/uniform', 'smile', true, 'sweat'), ['body', 'face_smile', 'blush', 'sweat', 'top']);
  assert.deepEqual(ids('cross/uniform', 'missing', true, 'sweat'), ['body', 'face_smile', 'top']);
  assert.deepEqual(ids('no/look', 'smile'), []);
  model.layers.top.z = 0;
  assert.deepEqual(ids('stand/uniform', 'plain'), ['top', 'body', 'face_plain']);
  assert.equal(resolveSpriteState(model, null, { act: { fx: 'sweat' } }).state.fx, 'sweat');
});
