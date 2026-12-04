import test from 'node:test';
import assert from 'node:assert/strict';
import { normalizePortrait, resolveSpriteState, resolveLookLayers } from '../frontend/src/sprite_state.js';
import { StreamAudioController } from '../frontend/src/audio_player.js';
import { pickSettings, normalizeSnapshot } from '../frontend/src/session_data.js';
import { DEFAULT_SESSION_SETTINGS, DEFAULT_GLOBAL } from '../frontend/src/store.js';

// The sprite view (layered drawing, blink, lip sync) is tested in tests/test_sprite_layers.mjs.
const GEOM = { crop: { left: 100, top: 50, width: 800, height: 1600 }, faceRect: { x: 300, y: 100, width: 400, height: 400 }, headAnchor: { x: 500, y: 120 } };
const BODY = { x: 100, y: 50, width: 800, height: 1600 }, FACE = { x: 300, y: 100, width: 400, height: 400 };
const layer = (file, rect, z) => ({ canvas: 'base', file, rect, z });
const look = (pose, outfit, body, defaultFace, faces, extra = {}) => ({ pose, outfit, body, ...GEOM, defaultFace, ...extra, faces });
const FACE_LABELS = { smile: 'Smile', smile_blink_half: 'Blink Half', smile_blink_closed: 'Blink Closed', smile_mouth_half: 'Mouth Half',
  smile_mouth_open: 'Mouth Open', smile_comb_closed_open: 'Combined Closed Open', sleepy: 'Sleepy', plain: 'Plain',
  no_half: 'No Half Mouth', blink_only_closed: 'Blink Closed Only', u2_smile: 'U2 Smile', c1_smile: 'C1 Smile' };
const FACE_FILES = { face_smile: 'uniform/face_smile', face_blink_half: 'uniform/face_blink_half', face_blink_closed: 'uniform/face_blink_closed',
  face_mouth_half: 'uniform/face_mouth_half', face_mouth_open: 'uniform/face_mouth_open', face_combined_closed_open: 'uniform/face_comb',
  face_sleepy: 'uniform/face_sleepy', face_plain: 'uniform/face_plain', face_no_half_mouth: 'uniform/face_no_half',
  face_u2_smile: 'uniform/face_u2_smile', face_c1_smile: 'casual/face_c1_smile' };

function createV3TestPayload() {
  return {
    version: 3, enabled: true, defaultCostume: 'uniform', default_costume: 'uniform', defaultPose: 'pose1', default_pose: 'pose1',
    costumes: [{ id: 'uniform', name: 'School Uniform', icon: '🎒', ...GEOM }, { id: 'casual', name: 'Casual Clothes', icon: '👗', ...GEOM }],
    faces: Object.fromEntries(Object.entries(FACE_LABELS).map(([id, label]) => [id, { label, primary: 'gentle', emotion: 'gentle' }])),
    canvases: { base: { width: 1000, height: 2000 } },
    outfits: { uniform: { name: 'School Uniform' }, casual: { name: 'Casual Clothes' } },
    poses: { pose1: { name: 'Standard Pose' }, pose2: { name: 'Cross Arms Pose' } },
    layers: {
      body_u1: layer('/art/uniform/pose1_body.webp', BODY, 0), body_u2: layer('/art/uniform/pose2_body.webp', BODY, 0),
      body_c1: layer('/art/casual/pose1_body.webp', BODY, 0), under_layer: layer('/art/common/shadow.webp', BODY, -10),
      top_layer: layer('/art/common/highlight.webp', BODY, 50),
      ...Object.fromEntries(Object.entries(FACE_FILES).map(([id, file]) => [id, layer(`/art/${file}.webp`, FACE, 10)])),
      blush_l: layer('/art/common/blush.webp', { x: 350, y: 200, width: 300, height: 100 }, 20),
      fx_sweat: layer('/art/common/sweat.webp', { x: 320, y: 120, width: 80, height: 80 }, 30),
    },
    looks: {
      'pose1/uniform': look('pose1', 'uniform', ['under_layer', 'body_u1', 'top_layer'], 'smile', {
        smile: { label: 'Smile', layers: ['face_smile'], blink: { half: 'smile_blink_half', closed: 'smile_blink_closed' },
          mouth: { half: 'smile_mouth_half', open: 'smile_mouth_open' }, combinedFrames: { 'closed:open': 'smile_comb_closed_open' } },
        smile_blink_half: { label: 'Blink Half', layers: ['face_blink_half'] },
        smile_blink_closed: { label: 'Blink Closed', layers: ['face_blink_closed'] },
        smile_mouth_half: { label: 'Mouth Half', layers: ['face_mouth_half'] },
        smile_mouth_open: { label: 'Mouth Open', layers: ['face_mouth_open'] },
        smile_comb_closed_open: { label: 'Combined Closed Open', layers: ['face_combined_closed_open'] },
        sleepy: { label: 'Sleepy', layers: ['face_sleepy'], eyesClosed: true },
        plain: { label: 'Plain', layers: ['face_plain'] },
        no_half: { label: 'No Half Mouth', layers: ['face_no_half_mouth'], mouth: { open: 'smile_mouth_open' } },
        blink_only_closed: { label: 'Blink Closed Only', layers: ['face_smile'], blink: { closed: 'smile_blink_closed' } },
      }, { blush: ['blush_l'], fx: { sweat: ['fx_sweat'] } }),
      'pose2/uniform': look('pose2', 'uniform', ['body_u2'], 'u2_smile', { u2_smile: { label: 'U2 Smile', layers: ['face_u2_smile'] } }),
      'pose1/casual': look('pose1', 'casual', ['body_c1'], 'c1_smile', { c1_smile: { label: 'C1 Smile', layers: ['face_c1_smile'] } }),
    },
    expression_sets: { gentle: [{ id: 'smile', strength: 2 }], happy: [{ id: 'smile', strength: 3 }] },
  };
}
const model = () => normalizePortrait(createV3TestPayload());

test('R12 no matching pools uses the look default face before insertion order', () => {
  const raw = createV3TestPayload(), pose2 = raw.looks['pose2/uniform'];
  pose2.faces = { plain: { layers: ['face_plain'] }, ...pose2.faces };
  const m = normalizePortrait(raw);
  for (const emotion of ['sad', 'thinking', 'happy']) assert.equal(resolveSpriteState(m, null, { emotion, act: { pose: 'pose2' } }).state.face, 'u2_smile');
  pose2.defaultFace = 'missing';
  assert.equal(resolveSpriteState(normalizePortrait(raw), null, { emotion: 'sad', act: { pose: 'pose2' } }).state.face, 'plain');
});

test('R12 empty pools retain thinking and use gentle for other emotions', () => {
  const raw = createV3TestPayload(); raw.expression_sets.thinking = []; raw.expression_sets.sad = [];
  const m = normalizePortrait(raw), previous = resolveSpriteState(m, null, { act: { face: 'plain' } });
  assert.equal(resolveSpriteState(m, previous, { emotion: 'thinking' }).state.face, 'plain');
  assert.equal(resolveSpriteState(m, previous, { emotion: 'sad' }).state.face, 'smile');
});

test('v3 normalizePortrait preserves layered structures and adds version 3 metadata', () => {
  const m = model();
  assert.equal(m.version, 3); assert.equal(m.isV3, true);
  assert.equal(m.defaultCostume, 'uniform'); assert.equal(m.defaultPose, 'pose1');
  for (const part of [m.looks['pose1/uniform'], m.poses.pose1, m.layers.body_u1, m.canvases.base, m.outfits.uniform]) assert.ok(part);
});

test('v3 resolveSpriteState: sticky pose across conversation turns', () => {
  const m = model();
  const s1 = resolveSpriteState(m, null, { emotion: 'gentle' });
  assert.deepEqual([s1.state.pose, s1.state.outfit, s1.state.face], ['pose1', 'uniform', 'smile']);
  const s2 = resolveSpriteState(m, s1, { emotion: 'happy' }); assert.equal(s2.state.pose, 'pose1');
  const s3 = resolveSpriteState(m, s2, { act: { pose: 'pose2' } });
  assert.equal(s3.state.pose, 'pose2'); assert.equal(s3.state.face, 'u2_smile');
  const s4 = resolveSpriteState(m, s3, { emotion: 'gentle' }); assert.equal(s4.state.pose, 'pose2');
  assert.equal(resolveSpriteState(m, s4, { act: { pose: 'bad_unknown_pose' } }).state.pose, 'pose2');
});

test('v3 resolveSpriteState: outfit change without current pose falls back to default pose', () => {
  const m = model();
  const s1 = resolveSpriteState(m, null, { act: { pose: 'pose2' } });
  assert.equal(s1.state.pose, 'pose2'); assert.equal(s1.state.outfit, 'uniform');
  const s2 = resolveSpriteState(m, s1, { emotion: 'gentle' }, { costume: 'casual' });
  assert.deepEqual([s2.state.outfit, s2.state.pose, s2.state.face], ['casual', 'pose1', 'c1_smile']);
});

test('v3 resolveSpriteState: missing face falls back to look defaultFace keeping pose', () => {
  const s1 = resolveSpriteState(model(), null, { act: { face: 'non_existent_face_xyz' } });
  assert.equal(s1.state.pose, 'pose1'); assert.equal(s1.state.face, 'smile');
});

test('v3 resolveSpriteState: blush and fx per look', () => {
  const m = model(), hasLayer = (s, id) => s.activeLayers.some(l => l.id === id);
  const blush = resolveSpriteState(m, null, { act: { blush: true } });
  assert.equal(blush.state.blush, true); assert.ok(hasLayer(blush, 'blush_l'));
  const noBlush = resolveSpriteState(m, null, { act: { blush: false } }, { affectionLevel: 5 });
  assert.equal(noBlush.state.blush, false); assert.equal(hasLayer(noBlush, 'blush_l'), false);
  assert.equal(resolveSpriteState(m, null, { emotion: 'gentle' }, { affectionLevel: 3 }).state.blush, true);
  assert.equal(resolveSpriteState(m, null, { emotion: 'gentle' }, { affectionLevel: 1 }).state.blush, false);
  const fx = resolveSpriteState(m, null, { act: { fx: 'sweat' } });
  assert.equal(fx.state.fx, 'sweat'); assert.ok(hasLayer(fx, 'fx_sweat'));
});

test('resolveLookLayers sorts layers by ascending z and preserves order on tie', () => {
  const layers = resolveLookLayers(model(), 'pose1/uniform', 'smile', true, 'sweat');
  for (let i = 1; i < layers.length; i++) assert.ok(layers[i].z >= layers[i - 1].z, `z order violation at index ${i}`);
  assert.equal(layers[0].id, 'under_layer'); assert.equal(layers.at(-1).id, 'top_layer');
});

test('lip sync: AudioPlayer node routing and RMS calculation', async () => {
  class Node { constructor() { this.connections = []; } connect(target) { this.connections.push(target); } disconnect() {} }
  class Gain extends Node { gain = { value: 1, setValueAtTime() {}, linearRampToValueAtTime() {}, cancelScheduledValues() {} }; }
  class Analyser extends Node {
    fftSize = 2048; smoothingTimeConstant = 0.8;
    getFloatTimeDomainData(buffer) { for (let i = 0; i < buffer.length; i++) buffer[i] = i % 2 === 0 ? 0.5 : -0.5; }
  }
  class AudioContext {
    state = 'running'; currentTime = 0; destination = new Node();
    createGain() { return new Gain(); } createAnalyser() { return new Analyser(); }
    resume() { return Promise.resolve(); } close() { return Promise.resolve(); }
  }
  const prevWindow = globalThis.window;
  globalThis.window = { AudioContext };
  let controller = null;
  try {
    controller = new StreamAudioController();
    const ctx = controller.ensureContext();
    assert.ok(ctx);
    // masterGain -> analyser -> destination, with no second direct path.
    assert.ok(controller.masterGain.connections.includes(controller.analyser));
    assert.equal(controller.masterGain.connections.includes(ctx.destination), false);
    assert.ok(controller.analyser.connections.includes(ctx.destination));
    assert.equal(controller.analyser.fftSize, 256); assert.equal(controller.analyser.smoothingTimeConstant, 0.6);
    const rms = controller.getRms();
    assert.ok(Math.abs(rms - 0.5) < 0.001, `expected 0.5, got ${rms}`);
  } finally {
    if (controller) await controller.close();
    globalThis.window = prevWindow;
  }
});

test('advBlink and advLipSync: store defaults, pickSettings whitelist, and snapshot normalization', () => {
  assert.equal(DEFAULT_SESSION_SETTINGS.advBlink, true); assert.equal(DEFAULT_SESSION_SETTINGS.advLipSync, true);
  const picked = pickSettings({ advBlink: false, advLipSync: false }, DEFAULT_SESSION_SETTINGS);
  assert.equal(picked.advBlink, false); assert.equal(picked.advLipSync, false);
  for (const input of [{ advBlink: 'false', advLipSync: 0 }, { advBlink: null, advLipSync: undefined }, { advBlink: 1, advLipSync: 'true' }]) {
    const res = pickSettings(input, DEFAULT_SESSION_SETTINGS);
    assert.equal(res.advBlink, true); assert.equal(res.advLipSync, true);
  }
  const normalized = normalizeSnapshot({ sessions: [{ id: 's1', title: 'Test', messages: [], settings: { advBlink: false, advLipSync: false } }] },
    DEFAULT_SESSION_SETTINGS, DEFAULT_GLOBAL);
  assert.equal(normalized.sessions[0].settings.advBlink, false); assert.equal(normalized.sessions[0].settings.advLipSync, false);
});
