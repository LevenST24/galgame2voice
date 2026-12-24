import test from 'node:test';
import assert from 'node:assert/strict';
import { normalizePortrait, resolveSpriteState, storedPose } from '../frontend/src/sprite_state.js';

const parts = (...ids) => ids.map(romaji => ({ romaji }));
const pool = (...entries) => entries.map(([id, strength]) => ({ id, strength }));
const sprites = (costume, ids) => Object.fromEntries(ids.map(id => [id, { file: `/${costume}/${id}.png` }]));
const GEOMETRY = {
  faceRect: { x: 100, y: 50, width: 300, height: 320 }, headAnchor: { x: 250, y: 10 },
  crop: { left: 50, top: 20, width: 600, height: 1200 }, stage: { scale: 0.9, offset: { x: 100, y: -50 } },
};

const FACTS = {
  '01': { label: 'Smile', blush: '01h', parts: parts('brow_a', 'eye_a', 'mouth_a') },
  '02': { label: 'Grin', parts: parts('brow_a', 'eye_a', 'mouth_b') },
  '03': { label: 'Shy Look', blush: '01h', parts: parts('brow_b', 'eye_c', 'mouth_c') },
  '04': { parts: parts('brow_b', 'eye_a', 'mouth_b') },
};
const SETS = { gentle: pool(['01', 2], ['02', 1]), happy: pool(['01', 1], ['02', 3], ['04', 4]), shy: pool(['03', 2]) };
const wholeImageModel = (sets = {}) => normalizePortrait({
  enabled: true, default_costume: 'casual', costumes: [{ id: 'casual' }, { id: 'uniform' }], faces: FACTS,
  sprites: { casual: sprites('casual', ['01', '01h', '02', '03', '04']), uniform: sprites('uniform', ['01', '02']) },
  expression_sets: { ...SETS, ...sets },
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
    version: 3, enabled: true, poses: { stand: {}, cross: {} }, defaultOutfit: 'uniform',
    outfits: { casual: {}, uniform: { name: 'Uniform' } },
    layers: Object.fromEntries([layer('top', 50), layer('body', 0), layer('blush', 20), layer('sweat', 30),
      ...ids.map(id => layer(`face_${id}`, 10))]),
    faces: Object.fromEntries(ids.map(id => [id, { label: id.toUpperCase(), ...facts[id] }])),
    looks: Object.fromEntries([look('cross', 'uniform'), look('stand', 'casual'),
      look('stand', 'uniform', { blush: ['blush'], fx: { sweat: ['sweat'] } })]),
    expression_sets: sets,
  });
}
const faceOf = (model, prev, intent, ctx) => resolveSpriteState(model, prev, intent, ctx).state.face;

test('a portrait payload becomes a model only when there is art, and starts in an outfit it has', () => {
  const none = [null, { enabled: false, costumes: [{ id: 'a' }] }, { enabled: true, costumes: [{}] }];
  assert.deepEqual(none.map(payload => resolveSpriteState(normalizePortrait(payload), null, {})), [null, null, null]);
  const { defaultCostume, costumes } = layeredModel();
  assert.deepEqual([defaultCostume, costumes[1]],
    ['uniform', { id: 'uniform', name: 'Uniform', icon: '👗', ...GEOMETRY }]);
  const model = normalizePortrait({ enabled: true, defaultCostume: 'removed', costumes: {
    a: { crop: { x: 1, y: 2, width: 3, height: 4 } }, b: { crop: { x: 1, y: 2, width: 0, height: 4 },
      faceRect: { x: 0, y: 0, width: -1, height: 1 }, stage: { scale: 0, offset: { x: 0, y: 0 } } } } });
  assert.deepEqual([model.defaultCostume, model.costumes], ['a', [
    { id: 'a', name: 'a', icon: '👗', crop: { left: 1, top: 2, width: 3, height: 4 } },
    { id: 'b', name: 'b', icon: '👗' }]], 'unusable geometry is ignored');
});

const sameLayered = sets => layeredModel({ faces: { '01': {}, '02': {}, '03': {}, '04': {} }, facts: FACTS,
  sets: { ...SETS, ...sets }, defaultFace: '01' });
for (const [kind, build] of [['whole-image', wholeImageModel], ['layered', sameLayered]]) {
  test(`${kind} face: named face, strongest of the emotion, then the closest one not shown lately`, () => {
    const model = build();
    const at = (face, recentFaces = []) => ({ state: { outfit: model.defaultCostume, face }, recentFaces });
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
    const thinking = build({ gentle: [], happy: [], thinking: pool(['04', 1]) });
    assert.equal(faceOf(thinking, at('02'), { emotion: 'thinking' }), '04');
    assert.equal(faceOf(thinking, null, { emotion: 'happy' }), '01', 'no usable pool: any picture of the costume');
    assert.deepEqual(resolveSpriteState(model, at('01', ['03', '04', '02']), { emotion: 'shy' }).recentFaces,
      ['04', '02', '01']);
  });
}

test('a costume switch keeps the face when the new costume has it, else picks one it has', () => {
  const model = wholeImageModel();
  const wear = (face, costume, emotion = 'happy') =>
    resolveSpriteState(model, { state: { outfit: 'casual', face }, recentFaces: ['04'] }, { emotion }, { costume });
  const kept = wear('02', 'uniform', 'gentle');
  assert.deepEqual([kept.state.outfit, kept.faceUrl, kept.recentFaces], ['uniform', '/uniform/02.png', []]);
  assert.deepEqual([wear('03', 'uniform').faceUrl, wear('02', 'removed costume').state.outfit],
    ['/uniform/02.png', 'casual']);
  const layered = layeredModel();
  const crossed = resolveSpriteState(layered, null, { act: { pose: 'cross', face: 'plain' } });
  const changed = resolveSpriteState(layered, crossed, { emotion: 'gentle' }, { costume: 'casual' });
  assert.deepEqual([changed.lookKey, changed.state.face], ['stand/casual', 'plain'], 'no such pose in this outfit');
});

test('blush follows the line first, then affection, and only shows where there is art for it', () => {
  const model = wholeImageModel();
  const layered = layeredModel();
  for (const [emotion, blush, affectionLevel, expected] of [['gentle', true, 1, true], ['shy', false, 5, false],
    ['shy', undefined, 1, false], ['shy', undefined, 2, true], ['gentle', undefined, 2, false],
    ['gentle', undefined, 3, true]]) {
    const label = `${emotion} ${blush} at ${affectionLevel}`;
    const act = { face: '01', blush, fx: 'sweat' };
    const flat = resolveSpriteState(model, null, { emotion, act }, { affectionLevel });
    assert.deepEqual([flat.state, flat.faceUrl], [{ outfit: 'casual', pose: 'default', face: '01', blush: expected,
      fx: 'sweat' }, `/casual/${expected ? '01h' : '01'}.png`], label);
    const { state, activeLayers } = resolveSpriteState(layered, null, { emotion, act }, { affectionLevel });
    assert.deepEqual([state.blush, state.fx], [expected, 'sweat'], label);
    assert.equal(activeLayers.map(layer => layer.id).join(' '), `body face_smile ${expected ? 'blush ' : ''}sweat top`);
  }
  assert.equal(resolveSpriteState(model, null, { act: { face: '02', blush: true } }).faceUrl, '/casual/02.png');
  assert.equal(resolveSpriteState(layered, null, { act: { pose: 'cross', blush: true } }).state.blush, false);
  const pale = layeredModel({ faces: { smile: { blush: [] } } });
  assert.equal(resolveSpriteState(pale, null, { act: { blush: true } }).state.blush, false, 'this face never blushes');
});

test('animation frames are never picked as a face, and a face that can move wins only a tie', () => {
  const framed = layeredModel({ sets: { gentle: pool(['shut', 9], ['smile', 2]) } });
  for (const act of [{}, { face: 'shut' }, { face: 'SHUT' }]) assert.equal(faceOf(framed, null, { act }), 'smile');
  const faces = { shut: { frameOnly: true }, plain: {}, smile: {} };
  assert.equal(faceOf(layeredModel({ faces, sets: {} }), null, { emotion: 'sad' }), 'smile');
  assert.equal(faceOf(layeredModel({ faces, sets: {}, defaultFace: 'shut' }), null, { emotion: 'sad' }), 'plain');
  const [mouth, blink] = [{ mouth: { open: 'o' } }, { blink: { closed: 'c' } }];
  const facts = { still: { label: 'Happy' }, lively: { label: 'Happy' } };
  for (const [lively, strengths, expected, face, prev = null] of [[blink, [2, 2], 'lively'], [mouth, [3, 1], 'still'],
    [mouth, [2, 2], 'lively', 'Happy'], [mouth, [3, 1], 'still', 'Happy'],
    [mouth, [2, 2], 'lively', undefined, { state: { outfit: 'uniform', face: 'base' } }]]) {
    const sets = { gentle: pool(['base', 0], ['still', strengths[0]], ['lively', strengths[1]]) };
    const model = layeredModel({ faces: { base: {}, still: {}, lively }, sets, facts });
    assert.equal(faceOf(model, prev, { emotion: 'gentle', act: { face } }), expected, `${strengths} ${face}`);
  }
});

test('the pose stays between lines, starts from the stored reply, and an unknown pose is ignored', () => {
  const model = layeredModel();
  const poseOf = (prev, act, ctx) => resolveSpriteState(model, prev, { act }, ctx).state.pose;
  const crossed = resolveSpriteState(model, null, { act: { pose: 'cross' } });
  assert.deepEqual([crossed.lookKey, poseOf(crossed, {}), poseOf(crossed, { pose: 'unknown' }), poseOf(null, {})],
    ['cross/uniform', 'cross', 'cross', 'stand']);
  assert.deepEqual([poseOf(null, {}, { pose: 'cross' }), poseOf(null, {}, { pose: 'retired' }),
    poseOf({ ...crossed.state, pose: 'stand' }, {}, { pose: 'cross' })], ['cross', 'stand', 'stand']);
  const messages = [{ role: 'assistant', lines: [{ act: { pose: 'old' } }] },
    ...Array.from({ length: 20 }, () => ({ role: 'user', lines: [{ act: { pose: 'mine' } }] }))];
  assert.equal(storedPose(messages), null, 'only the 20 latest messages count, as on the server');
  assert.equal(storedPose([...messages, { role: 'assistant', lines: [{ act: { pose: 'sit' } }, {}] }]), 'sit');
});
