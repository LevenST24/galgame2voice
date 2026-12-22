import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import { Element, fakeDocument } from './helpers/adv_dom.mjs';
import { computeLayerStyle, resolveVisibleFaceId } from '../frontend/src/adv/sprite_layers.js';
import {
  buildBaseModel,
  computeTunerPreview,
  hasUnsavedOffsets,
  normalizeOffsetsMap,
} from '../frontend/src/controllers/portrait_tuner_state.js';
import { createPortraitTuner } from '../frontend/src/controllers/portrait_tuner.js';

const settle = () => new Promise((resolve) => setImmediate(resolve));
const indexHtml = fs.readFileSync(new URL('../frontend/index.html', import.meta.url), 'utf8');
const mainJs = fs.readFileSync(new URL('../frontend/src/main.js', import.meta.url), 'utf8');

function sampleV3Payload({
  writable = true,
  isBuiltin = false,
  layerOffsets = {},
} = {}) {
  const eyeOff = layerOffsets['A/eye_open'] || { dx: 0, dy: 0 };
  const blushOff = layerOffsets['A/blush'] || { dx: 0, dy: 0 };
  return {
    version: 3,
    enabled: true,
    writable,
    is_builtin: isBuiltin,
    character_name: '测试立绘角色',
    defaultOutfit: 'uniform',
    defaultPose: 'a',
    canvases: { A: { width: 1000, height: 1500 } },
    outfits: {
      uniform: { name: '校服', icon: '🎒' },
      casual: { name: '便服', icon: '👗' },
    },
    poses: {
      a: { name: '站姿1', canvas: 'A' },
    },
    faces: {
      '01': { label: '平常', primary: 'gentle', emotion: 'gentle' },
      '02': { label: '微笑', primary: 'happy', emotion: 'happy' },
      '14': { label: '闭眼', primary: 'gentle', emotion: 'gentle' },
      '16': { label: '半闭', primary: 'gentle', emotion: 'gentle' },
    },
    looks: {
      'a/uniform': {
        pose: 'a',
        outfit: 'uniform',
        crop: { left: 100, top: 100, width: 800, height: 1200 },
        faceRect: { x: 200, y: 50, width: 300, height: 300 },
        headAnchor: { x: 350, y: 60 },
        body: ['A/body'],
        blush: ['A/blush'],
        defaultFace: '01',
        faces: {
          '01': {
            layers: ['A/eye_open', 'A/mouth_closed'],
            eyesClosed: false,
            blink: { half: '16', closed: '14' },
            mouth: { closed: '01', open: '02' },
            combinedFrames: { 'closed:open': '14' },
          },
          '02': { layers: ['A/eye_open', 'A/mouth_open'], eyesClosed: false },
          '14': { layers: ['A/eye_closed', 'A/mouth_closed'], eyesClosed: true },
          '16': { layers: ['A/eye_half', 'A/mouth_closed'], eyesClosed: false },
        },
      },
      'a/casual': {
        pose: 'a',
        outfit: 'casual',
        crop: { left: 100, top: 100, width: 800, height: 1200 },
        faceRect: { x: 200, y: 50, width: 300, height: 300 },
        headAnchor: { x: 350, y: 60 },
        body: ['A/body'],
        defaultFace: '02',
        faces: {
          '02': { layers: ['A/eye_open', 'A/mouth_open'], eyesClosed: false },
        },
      },
    },
    layers: {
      'A/body': { canvas: 'A', file: '/api/layers/body.png', rect: { x: 150, y: 150, width: 600, height: 1000 }, z: 0, opacity: 1 },
      'A/eye_open': { canvas: 'A', file: '/api/layers/eye_open.png', rect: { x: 300 + eyeOff.dx, y: 250 + eyeOff.dy, width: 120, height: 60 }, z: 10, opacity: 1 },
      'A/eye_half': { canvas: 'A', file: '/api/layers/eye_half.png', rect: { x: 300, y: 250, width: 120, height: 60 }, z: 10, opacity: 1 },
      'A/eye_closed': { canvas: 'A', file: '/api/layers/eye_closed.png', rect: { x: 300, y: 250, width: 120, height: 60 }, z: 10, opacity: 1 },
      'A/mouth_closed': { canvas: 'A', file: '/api/layers/mouth_closed.png', rect: { x: 330, y: 340, width: 60, height: 30 }, z: 12, opacity: 1 },
      'A/mouth_open': { canvas: 'A', file: '/api/layers/mouth_open.png', rect: { x: 330, y: 340, width: 60, height: 40 }, z: 12, opacity: 1 },
      'A/blush': { canvas: 'A', file: '/api/layers/blush.png', rect: { x: 280 + blushOff.dx, y: 300 + blushOff.dy, width: 160, height: 40 }, z: 15, opacity: 0.8 },
    },
    layer_offsets: layerOffsets,
  };
}

function setupTuner(t, { payload = sampleV3Payload(), characterId = 42, characterName = '测试立绘角色', requestImpl = null } = {}) {
  const doc = fakeDocument();
  const prevDoc = globalThis.document;
  globalThis.document = doc;

  const requests = [];
  const toasts = [];
  const savedIds = [];
  let openedOverlay = null;
  let closedOverlay = null;

  const tuner = createPortraitTuner({
    documentObj: doc,
    getCharacterId: () => characterId,
    getCharacterName: () => characterName,
    requestJson: async (url, options = {}) => {
      requests.push({ url, options });
      if (requestImpl) return requestImpl(url, options);
      if (options.method === 'PUT') {
        const parsed = JSON.parse(options.body);
        return {
          character_id: characterId,
          character_name: characterName,
          writable: true,
          layer_offsets: parsed.offsets,
        };
      }
      return payload;
    },
    showToast: (msg, kind) => toasts.push({ msg, kind }),
    onSaved: (id) => savedIds.push(id),
    openModalFn: (el) => {
      openedOverlay = el;
      el.hidden = false;
      el.classList.remove('hidden');
      el.classList.add('active');
    },
    closeModalFn: (el) => {
      closedOverlay = el;
      el.hidden = true;
      el.classList.add('hidden');
      el.classList.remove('active');
    },
  });

  t.after(() => {
    tuner.dispose();
    globalThis.document = prevDoc;
  });

  return {
    doc,
    tuner,
    requests,
    toasts,
    savedIds,
    isOpen: () => Boolean(openedOverlay && !openedOverlay.hidden && !openedOverlay.classList.contains('hidden')),
    getClosedOverlay: () => closedOverlay,
  };
}

test('shared sprite_layers helpers resolve animated faces and compute shifted layer styles', () => {
  const payload = sampleV3Payload();
  const look = payload.looks['a/uniform'];
  assert.equal(resolveVisibleFaceId(look, '01', { blinkPhase: null, mouthLevel: null }), '01');
  assert.equal(resolveVisibleFaceId(look, '01', { blinkPhase: 'half', mouthLevel: null }), '16');
  assert.equal(resolveVisibleFaceId(look, '01', { blinkPhase: 'closed', mouthLevel: null }), '14');
  assert.equal(resolveVisibleFaceId(look, '01', { blinkPhase: null, mouthLevel: 'open' }), '02');
  assert.equal(resolveVisibleFaceId(look, '01', { blinkPhase: 'closed', mouthLevel: 'open' }), '14');

  const styleBase = computeLayerStyle(
    { rect: { x: 300, y: 250, width: 120, height: 60 }, rank: 1, opacity: 1 },
    look.crop,
  );
  assert.equal(styleBase.left, '25%');
  assert.equal(styleBase.top, '12.5%');

  const styleShifted = computeLayerStyle(
    { rect: { x: 300, y: 250, width: 120, height: 60 }, rank: 1, opacity: 0.8 },
    look.crop,
    { dx: 8, dy: -12 },
  );
  assert.equal(styleShifted.left, '26%');
  assert.equal(styleShifted.top, '11.5%');
  assert.equal(styleShifted.opacity, '0.8');
});

test('tuner state strips saved offsets to recover base rects and classifies visible layer roles', () => {
  const payload = sampleV3Payload({ layerOffsets: { 'A/eye_open': { dx: 8, dy: -12 } } });
  const { baseModel, savedOffsets } = buildBaseModel(payload);
  assert.equal(baseModel.layers['A/eye_open'].rect.x, 300);
  assert.equal(baseModel.layers['A/eye_open'].rect.y, 250);
  assert.deepEqual(savedOffsets, { 'A/eye_open': { dx: 8, dy: -12 } });

  const basePreview = computeTunerPreview(
    baseModel,
    { lookKey: 'a/uniform', faceId: '01', eyeState: 'open', mouthState: 'closed', blush: true },
    savedOffsets,
  );
  assert.ok(basePreview);
  assert.deepEqual(
    basePreview.visibleLayers.map((l) => [l.id, l.roleLabel]),
    [
      ['A/body', '身体'],
      ['A/eye_open', '表情'],
      ['A/mouth_closed', '表情'],
      ['A/blush', '腮红'],
    ],
  );
  const eyeLayer = basePreview.visibleLayers.find((l) => l.id === 'A/eye_open');
  assert.equal(eyeLayer.style.left, '26%');
  assert.equal(eyeLayer.style.top, '11.5%');

  // Blink closed labels the swapped eye layer as 眨眼
  const blinkPreview = computeTunerPreview(
    baseModel,
    { lookKey: 'a/uniform', faceId: '01', eyeState: 'closed', mouthState: 'closed', blush: false },
    savedOffsets,
  );
  assert.deepEqual(
    blinkPreview.visibleLayers.map((l) => [l.id, l.roleLabel]),
    [
      ['A/body', '身体'],
      ['A/eye_closed', '眨眼'],
      ['A/mouth_closed', '表情'],
    ],
  );

  // Mouth open labels the swapped mouth layer as 口型
  const mouthPreview = computeTunerPreview(
    baseModel,
    { lookKey: 'a/uniform', faceId: '01', eyeState: 'open', mouthState: 'open', blush: false },
    savedOffsets,
  );
  assert.deepEqual(
    mouthPreview.visibleLayers.map((l) => [l.id, l.roleLabel]),
    [
      ['A/body', '身体'],
      ['A/eye_open', '表情'],
      ['A/mouth_open', '口型'],
    ],
  );

  assert.equal(hasUnsavedOffsets(normalizeOffsetsMap({ 'A/eye_open': { dx: 8, dy: -12 } }), savedOffsets), false);
  assert.equal(hasUnsavedOffsets(normalizeOffsetsMap({ 'A/eye_open': { dx: 9, dy: -12 } }), savedOffsets), true);
});

test('portrait tuner renders controls and visible layers, updates preview on nudge/input, resets, and saves', async (t) => {
  const env = setupTuner(t, { payload: sampleV3Payload({ layerOffsets: { 'A/blush': { dx: 2, dy: 0 } } }) });
  await env.tuner.open();
  await settle();

  assert.equal(env.isOpen(), true);
  assert.equal(env.requests.length, 1);
  assert.equal(env.requests[0].url, '/api/characters/42/portrait');

  // Toggle blush on so blush layer appears
  const blushInput = env.doc.querySelector('[data-tuner-control="blush"]');
  assert.ok(blushInput);
  blushInput.checked = true;
  blushInput.dispatchEvent({ type: 'change' });

  const layerItems = env.doc.body.querySelectorAll('[data-tuner-layer]');
  assert.deepEqual(
    layerItems.map((el) => el.getAttribute('data-tuner-layer')),
    ['A/body', 'A/eye_open', 'A/mouth_closed', 'A/blush'],
  );

  // Switch mouth to open -> mouth_open appears labeled 口型
  const mouthSelect = env.doc.querySelector('[data-tuner-control="mouth"]');
  assert.ok(mouthSelect);
  mouthSelect.value = 'open';
  mouthSelect.dispatchEvent({ type: 'change' });
  assert.ok(env.doc.querySelector('[data-tuner-layer="A/mouth_open"]'));

  // Select A/eye_open and nudge right (+1 px) and Shift+down (+10 px)
  const eyeBtn = env.doc.querySelector('[data-tuner-layer="A/eye_open"]');
  eyeBtn.click();

  const imgBefore = env.doc.querySelector('[data-tuner-preview-layer="A/eye_open"]');
  assert.equal(imgBefore.style.left, '25%');
  assert.equal(imgBefore.style.top, '12.5%');

  const rightBtn = env.doc.querySelector('[data-tuner-nudge="right"]');
  rightBtn.dispatchEvent({ type: 'click', button: 0, shiftKey: false });
  assert.equal(env.doc.querySelector('[data-tuner-input="dx"]').value, '1');
  assert.equal(env.doc.querySelector('[data-tuner-preview-layer="A/eye_open"]').style.left, `${((301 - 100) / 800) * 100}%`);

  const downBtn = env.doc.querySelector('[data-tuner-nudge="down"]');
  downBtn.dispatchEvent({ type: 'click', button: 0, shiftKey: true });
  assert.equal(env.doc.querySelector('[data-tuner-input="dy"]').value, '10');
  assert.equal(env.doc.querySelector('[data-tuner-preview-layer="A/eye_open"]').style.top, `${((260 - 100) / 1200) * 100}%`);

  // Direct numeric input sets dx = 8
  const dxInput = env.doc.querySelector('[data-tuner-input="dx"]');
  dxInput.value = '8';
  dxInput.dispatchEvent({ type: 'input' });
  assert.equal(env.doc.querySelector('[data-tuner-preview-layer="A/eye_open"]').style.left, '26%');

  // Save sends PUT with both existing blush offset and edited eye_open offset
  const saveBtn = env.doc.querySelector('[data-tuner-action="save"]');
  saveBtn.click();
  await settle();

  assert.equal(env.requests.length, 2);
  assert.equal(env.requests[1].url, '/api/characters/42/portrait/layer-offsets');
  assert.equal(env.requests[1].options.method, 'PUT');
  assert.deepEqual(JSON.parse(env.requests[1].options.body), {
    version: 1,
    offsets: {
      'A/blush': { dx: 2, dy: 0 },
      'A/eye_open': { dx: 8, dy: 10 },
    },
  });
  assert.deepEqual(env.savedIds, [42]);
  assert.ok(env.toasts.some((item) => item.kind === 'success'));

  // Reset single layer resets A/eye_open only; reset all clears everything
  env.doc.querySelector('[data-tuner-action="reset-layer"]').click();
  assert.equal(env.doc.querySelector('[data-tuner-input="dx"]').value, '0');
  assert.equal(env.doc.querySelector('[data-tuner-input="dy"]').value, '0');
  assert.equal(env.doc.querySelector('[data-tuner-preview-layer="A/eye_open"]').style.left, '25%');

  env.doc.querySelector('[data-tuner-action="reset-all"]').click();
  // Now dirty (since saved had blush + eye_open), attempting close shows unsaved prompt
  env.doc.querySelector('[data-tuner-action="close"]').click();
  assert.equal(env.isOpen(), true);
  assert.ok(env.doc.querySelector('[data-tuner-unsaved-prompt]'));

  // Cancel close hides prompt and keeps open
  env.doc.querySelector('[data-tuner-action="cancel-close"]').click();
  assert.equal(env.isOpen(), true);
  assert.equal(env.doc.querySelector('[data-tuner-unsaved-prompt]'), null);

  // Confirm close closes the panel
  env.doc.querySelector('[data-tuner-action="close"]').click();
  env.doc.querySelector('[data-tuner-action="confirm-close"]').click();
  assert.equal(env.isOpen(), false);
});

test('portrait tuner disables save with reason when pack is not writable', async (t) => {
  const env = setupTuner(t, { payload: sampleV3Payload({ writable: false, isBuiltin: true }) });
  await env.tuner.open();
  await settle();

  const saveBtn = env.doc.querySelector('[data-tuner-action="save"]');
  assert.equal(saveBtn.disabled, true);
  const note = env.doc.querySelector('[data-tuner-readonly-note]');
  assert.ok(note && note.textContent.includes('不可写') || note?.textContent.includes('不支持'));
});

test('portrait tuner shows a clear message without error when a portrait cannot be edited here', async (t) => {
  const v2Payload = {
    enabled: true,
    writable: true,
    costumes: [{ id: 'uniform', name: '校服' }, { id: 'casual', name: '便服' }],
    sprites: { uniform: { '01': { file: '/api/sprite/01.png' } } },
    faces: { '01': { label: '平常' } },
  };
  const envV2 = setupTuner(t, { payload: v2Payload });
  await envV2.tuner.open();
  await settle();
  const noticeV2 = envV2.doc.querySelector('[data-tuner-notice]');
  assert.ok(noticeV2);
  assert.match(noticeV2.textContent, /分层立绘/);
  assert.equal(envV2.doc.querySelector('[data-tuner-action="save"]').disabled, true);

  const envNone = setupTuner(t, { payload: { enabled: false, writable: false } });
  await envNone.tuner.open();
  await settle();
  const noticeNone = envNone.doc.querySelector('[data-tuner-notice]');
  assert.ok(noticeNone);
  assert.match(noticeNone.textContent, /没有立绘|暂无立绘/);
});

function wholeImagePayload() {
  return {
    enabled: true,
    writable: true,
    default_costume: 'default',
    costumes: [{ id: 'default' }],
    sprites: { default: { default: { file: '/m/default.png' }, happy: { file: '/m/happy.png' } } },
    faces: { default: {}, happy: {} },
    expression_sets: {
      gentle: [{ id: 'default', strength: 1 }],
      happy: [{ id: 'default', strength: 1 }, { id: 'happy', strength: 2 }],
    },
  };
}

function pickImage(env, card, file) {
  const input = env.doc.querySelector(`[data-portrait-card="${card}"]`).querySelector('input');
  input.files = [file];
  input.dispatchEvent({ type: 'change', target: input });
}

test('a whole-image character shows its pictures and replaces one', async (t) => {
  const calls = [];
  let failNext = false;
  const env = setupTuner(t, {
    requestImpl: async (url, options = {}) => {
      calls.push([url, options.method || 'GET', options.body]);
      if (options.method === 'PUT' && failNext) throw new Error('立绘太大');
      return wholeImagePayload();
    },
  });
  await env.tuner.open();
  await settle();
  const srcOf = (card) => env.doc.querySelector(`[data-portrait-card="${card}"]`).querySelector('img')?.src;
  assert.equal(srcOf('default'), '/m/default.png');
  assert.equal(srcOf('happy'), '/m/happy.png');
  assert.equal(srcOf('sad'), undefined);
  assert.equal(env.doc.querySelector('[data-tuner-action="save"]').hidden, true);

  pickImage(env, 'sad', new File(['x'], 'sad.png'));
  await settle(); await settle();
  const [url, method, body] = calls[1];
  assert.deepEqual([url, method, body.get('emotion'), body.get('image').name], ['/api/characters/42/portrait/image', 'PUT', 'sad', 'sad.png']);
  assert.deepEqual(env.savedIds, [42]);

  pickImage(env, 'default', new File(['x'], 'a.gif'));
  assert.match(env.doc.querySelector('[data-tuner-error]').textContent, /仅支持 PNG/);
  failNext = true;
  pickImage(env, 'default', new File(['x'], 'a.png'));
  await settle(); await settle();
  assert.match(env.doc.querySelector('[data-tuner-error]').textContent, /立绘太大/);
  assert.equal(env.doc.querySelector('[data-portrait-pick="default"]').disabled, false);
});

test('a package without art starts with the default picture', async (t) => {
  const env = setupTuner(t, { payload: { enabled: false, writable: true } });
  await env.tuner.open();
  await settle();
  assert.equal(env.doc.querySelector('[data-portrait-pick="default"]').disabled, false);
  assert.equal(env.doc.querySelector('[data-portrait-pick="happy"]').disabled, true);
});

test('index.html exposes portrait tuner entry in 角色与会话 and main.js stays within line budget', () => {
  assert.match(indexHtml, /id="sPortraitTuner"/);
  const mainLines = mainJs.replace(/\r?\n$/, '').split(/\r?\n/).length;
  assert.ok(mainLines < 1250, `expected main.js < 1250 lines, got ${mainLines}`);
});

test('portrait tuner preserves edits made while save is in flight and keeps dirty flag', async (t) => {
  let putCount = 0;
  let resolveFirstPut;
  const firstPutPromise = new Promise((resolve) => {
    resolveFirstPut = resolve;
  });

  const env = setupTuner(t, {
    requestImpl: async (_url, options = {}) => {
      if (options.method === 'PUT') {
        putCount += 1;
        const parsed = JSON.parse(options.body);
        if (putCount === 1) {
          await firstPutPromise;
        }
        return {
          character_id: 42,
          character_name: '测试立绘角色',
          writable: true,
          layer_offsets: parsed.offsets,
        };
      }
      return sampleV3Payload();
    },
  });

  await env.tuner.open();
  await settle();

  env.doc.querySelector('[data-tuner-layer="A/eye_open"]').click();
  const rightBtn = env.doc.querySelector('[data-tuner-nudge="right"]');
  rightBtn.dispatchEvent({ type: 'click', button: 0, shiftKey: false });
  assert.equal(env.doc.querySelector('[data-tuner-input="dx"]').value, '1');

  // Trigger save (PUT #1 stays pending)
  env.doc.querySelector('[data-tuner-action="save"]').click();
  await settle();
  assert.equal(putCount, 1);

  // Edit again while PUT #1 is still in flight
  rightBtn.dispatchEvent({ type: 'click', button: 0, shiftKey: false });
  assert.equal(env.doc.querySelector('[data-tuner-input="dx"]').value, '2');

  // Complete PUT #1 returning old dx=1
  resolveFirstPut();
  await settle();
  await settle();

  assert.equal(env.doc.querySelector('[data-tuner-input="dx"]').value, '2');
  assert.equal(env.doc.querySelector('[data-tuner-preview-layer="A/eye_open"]').style.left, `${((302 - 100) / 800) * 100}%`);
  const badge = env.doc.body
    .querySelectorAll('[data-tuner-layer-badge]')
    .find((el) => el.getAttribute('data-tuner-layer-badge') === 'A/eye_open');
  assert.equal(badge?.textContent, 'dx +2, dy +0');
  assert.equal(env.tuner.hasUnsavedChanges(), true);
  assert.match(env.doc.querySelector('[data-tuner-status]').textContent, /未保存/);

  // Save again sends dx=2 and clears dirty flag
  env.doc.querySelector('[data-tuner-action="save"]').click();
  await settle();
  assert.equal(putCount, 2);
  assert.deepEqual(JSON.parse(env.requests[2].options.body), {
    version: 1,
    offsets: { 'A/eye_open': { dx: 2, dy: 0 } },
  });
  assert.equal(env.tuner.hasUnsavedChanges(), false);
});

test('portrait tuner handles layer ids containing quotes and backslashes without invalid CSS selectors', async (t) => {
  const trickyId = 'A/eye"open\\1';
  const payload = sampleV3Payload();
  payload.looks['a/uniform'].faces['01'].layers = [trickyId, 'A/mouth_closed'];
  payload.layers[trickyId] = {
    canvas: 'A',
    file: '/api/layers/eye_open.png',
    rect: { x: 300, y: 250, width: 120, height: 60 },
    z: 10,
    opacity: 1,
  };
  delete payload.layers['A/eye_open'];

  // Simulate strict browser CSS selector parsing for [attr="..."]
  const origQuerySelector = Element.prototype.querySelector;
  Element.prototype.querySelector = function strictQuerySelector(selector) {
    if (typeof selector === 'string') {
      const m = selector.match(/^\[([^=]+)="(.*)"\]$/s);
      if (m) {
        const value = m[2];
        // Any unescaped quote or trailing/unescaped backslash inside "..." is a SyntaxError in CSS
        if (/(?<!\\)"/.test(value) || /\\(?![\\"])/.test(value) || value.endsWith('\\')) {
          throw new SyntaxError(`Failed to execute 'querySelector': '${selector}' is not a valid selector.`);
        }
      }
    }
    return origQuerySelector.call(this, selector);
  };
  t.after(() => {
    Element.prototype.querySelector = origQuerySelector;
  });

  const env = setupTuner(t, { payload });
  await env.tuner.open();
  await settle();

  const layerBtn = env.doc.body
    .querySelectorAll('[data-tuner-layer]')
    .find((el) => el.getAttribute('data-tuner-layer') === trickyId);
  assert.ok(layerBtn, 'expected layer button for tricky id');
  layerBtn.click();

  const rightBtn = env.doc.querySelector('[data-tuner-nudge="right"]');
  assert.doesNotThrow(() => {
    rightBtn.dispatchEvent({ type: 'click', button: 0, shiftKey: false });
  });

  assert.equal(env.doc.querySelector('[data-tuner-input="dx"]').value, '1');
  const previewImg = env.doc.body
    .querySelectorAll('[data-tuner-preview-layer]')
    .find((el) => el.getAttribute('data-tuner-preview-layer') === trickyId);
  assert.equal(previewImg?.style.left, `${((301 - 100) / 800) * 100}%`);

  const badge = env.doc.body
    .querySelectorAll('[data-tuner-layer-badge]')
    .find((el) => el.getAttribute('data-tuner-layer-badge') === trickyId);
  assert.equal(badge?.textContent, 'dx +1, dy +0');
});

test('portrait tuner clears unsaved prompt and error banner after failed save -> close -> retry succeeds', async (t) => {
  let shouldFail = true;
  const env = setupTuner(t, {
    requestImpl: async (_url, options = {}) => {
      if (options.method === 'PUT') {
        if (shouldFail) throw new Error('模拟保存失败');
        const parsed = JSON.parse(options.body);
        return {
          character_id: 42,
          character_name: '测试立绘角色',
          writable: true,
          layer_offsets: parsed.offsets,
        };
      }
      return sampleV3Payload();
    },
  });

  await env.tuner.open();
  await settle();

  env.doc.querySelector('[data-tuner-layer="A/eye_open"]').click();
  env.doc.querySelector('[data-tuner-nudge="right"]').dispatchEvent({ type: 'click', button: 0, shiftKey: false });

  env.doc.querySelector('[data-tuner-action="save"]').click();
  await settle();
  assert.ok(env.doc.querySelector('[data-tuner-error]'));
  assert.equal(env.tuner.hasUnsavedChanges(), true);

  env.doc.querySelector('[data-tuner-action="close"]').click();
  assert.ok(env.doc.querySelector('[data-tuner-unsaved-prompt]'));
  assert.ok(env.doc.querySelector('[data-tuner-error]'));

  shouldFail = false;
  env.doc.querySelector('[data-tuner-action="save"]').click();
  await settle();

  assert.equal(env.tuner.hasUnsavedChanges(), false);
  assert.equal(env.doc.querySelector('[data-tuner-unsaved-prompt]') === null, true, 'unsaved prompt should be removed after save');
  assert.equal(env.doc.querySelector('[data-tuner-error]') === null, true, 'error banner should be removed after save');
  assert.equal(env.doc.querySelector('[data-tuner-status]').textContent, '已生效 1 个图层偏移');
});

test('portrait tuner clears unsaved prompt after direct close -> save succeeds', async (t) => {
  const env = setupTuner(t);
  await env.tuner.open();
  await settle();

  env.doc.querySelector('[data-tuner-layer="A/eye_open"]').click();
  env.doc.querySelector('[data-tuner-nudge="right"]').dispatchEvent({ type: 'click', button: 0, shiftKey: false });

  env.doc.querySelector('[data-tuner-action="close"]').click();
  assert.equal(env.isOpen(), true);
  assert.ok(env.doc.querySelector('[data-tuner-unsaved-prompt]'));

  env.doc.querySelector('[data-tuner-action="save"]').click();
  await settle();

  assert.equal(env.tuner.hasUnsavedChanges(), false);
  assert.equal(env.doc.querySelector('[data-tuner-unsaved-prompt]') === null, true, 'unsaved prompt should be removed after save');
  assert.equal(env.doc.querySelector('[data-tuner-error]') === null, true, 'error banner should be absent after save');
  assert.equal(env.doc.querySelector('[data-tuner-status]').textContent, '已生效 1 个图层偏移');
});

test('portrait tuner shows unsaved prompt on first Esc/close even if detached dx input fires change, and focuses keep-editing button', async (t) => {
  const env = setupTuner(t);
  await env.tuner.open();
  await settle();

  env.doc.querySelector('[data-tuner-layer="A/eye_open"]').click();
  const bodyEl = env.doc.querySelector('.modal-body');
  const dxInput = env.doc.querySelector('[data-tuner-input="dx"]');
  dxInput.focus();
  dxInput.value = '5';
  dxInput.dispatchEvent({ type: 'input' });
  assert.equal(env.tuner.hasUnsavedChanges(), true);
  bodyEl.scrollTop = 240;

  let scrolledIntoView = false;
  const origInnerHtmlDesc = Object.getOwnPropertyDescriptor(Element.prototype, 'innerHTML');
  Object.defineProperty(bodyEl, 'innerHTML', {
    configurable: true,
    get() { return origInnerHtmlDesc.get.call(this); },
    set(val) {
      // Simulate Chromium firing a synthetic `change` event when the focused dx input is detached during re-render.
      const detachedInput = bodyEl.querySelector('[data-tuner-input="dx"]');
      if (detachedInput && env.doc.activeElement === detachedInput) {
        detachedInput.dispatchEvent({ type: 'change' });
      }
      origInnerHtmlDesc.set.call(this, val);
    },
  });

  const origCreateElement = env.doc.createElement.bind(env.doc);
  env.doc.createElement = (tag) => {
    const el = origCreateElement(tag);
    el.scrollIntoView = () => {
      if (el.getAttribute('data-tuner-unsaved-prompt') !== null) scrolledIntoView = true;
    };
    return el;
  };

  // First close (same handler triggered by Esc -> [data-close].click())
  env.doc.querySelector('[data-close]').click();

  const promptEl = env.doc.querySelector('[data-tuner-unsaved-prompt]');
  assert.ok(promptEl, 'unsaved prompt must appear on first close/Esc');
  assert.equal(env.isOpen(), true);
  assert.equal(env.doc.activeElement?.getAttribute?.('data-tuner-action'), 'cancel-close');
  assert.equal(bodyEl.scrollTop, 0);
  assert.equal(scrolledIntoView, true);

  // Clicking 继续编辑 dismisses prompt and keeps edits
  env.doc.querySelector('[data-tuner-action="cancel-close"]').click();
  assert.equal(env.doc.querySelector('[data-tuner-unsaved-prompt]'), null);
  assert.equal(env.tuner.hasUnsavedChanges(), true);

  // Clicking footer 关闭 and header ✕ still prompt when dirty
  env.doc.querySelector('[data-tuner-action="close"]').click();
  assert.ok(env.doc.querySelector('[data-tuner-unsaved-prompt]'));
  env.doc.querySelector('[data-tuner-action="cancel-close"]').click();
  env.doc.querySelector('[data-tuner-action="close-icon"]').click();
  assert.ok(env.doc.querySelector('[data-tuner-unsaved-prompt]'));

  // Discarding closes the dialog
  env.doc.querySelector('[data-tuner-action="confirm-close"]').click();
  assert.equal(env.isOpen(), false);
});

// On a 390 px wide phone the two inline grid columns needed 540 px, so the controls were cut off.
test('portrait tuner stacks its preview and controls on a phone', () => {
  const css = fs.readFileSync(new URL('../frontend/src/styles.css', import.meta.url), 'utf8');
  const js = fs.readFileSync(new URL('../frontend/src/controllers/portrait_tuner.js', import.meta.url), 'utf8');
  assert.match(js, /className: 'tuner-layout'/);
  const phone = css.slice(css.lastIndexOf('@media (max-width: 720px)'));
  assert.match(phone, /\.tuner-layout \{ grid-template-columns: minmax\(0, 1fr\); \}/);
});
