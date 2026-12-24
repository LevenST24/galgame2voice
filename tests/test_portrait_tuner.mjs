// The「编辑立绘」dialog: nudging the layers of a layered portrait and replacing whole-image pictures.
import assert from 'node:assert/strict';
import test from 'node:test';
import { createPortraitTuner } from '../frontend/src/controllers/portrait_tuner.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

const settle = async () => { for (let i = 0; i < 3; i++) await new Promise(done => setImmediate(done)); };

function layeredPayload(offsets = {}, extra = {}) {
  const layer = (id, z = 10) => [id, { file: `/${id}.png`, z,
    rect: { x: 300 + (offsets[id]?.dx || 0), y: 250 + (offsets[id]?.dy || 0), width: 120, height: 60 } }];
  const look = { pose: 'a', crop: { left: 100, top: 100, width: 800, height: 1200 }, body: ['body'], blush: ['blush'] };
  const frame = (...layers) => ({ layers, frameOnly: true });
  const faces = {
    calm: { layers: ['eye', 'lips'], blink: { half: 'half', closed: 'shut' }, mouth: { half: 'murmur', open: 'talk' } },
    half: frame('eye_half', 'lips'), shut: frame('eye_shut', 'lips'),
    murmur: frame('eye', 'lips_half'), talk: frame('eye', 'lips_open'),
  };
  return {
    version: 3, enabled: true, writable: true, character_name: '角色', defaultOutfit: 'uniform', defaultPose: 'a',
    outfits: { uniform: { name: '校服' }, casual: { name: '便服' } }, poses: { a: { name: '站姿' } },
    faces: { calm: { label: '平常' } },
    looks: { 'a/uniform': { ...look, outfit: 'uniform', defaultFace: 'calm', faces },
      'a/casual': { ...look, outfit: 'casual', blush: [], faces: { plain: { layers: ['eye'] } } } },
    layers: Object.fromEntries([layer('body', 0), layer('blush', 15),
      ...['eye', 'eye_half', 'eye_shut', 'lips', 'lips_half', 'lips_open'].map(id => layer(id))]),
    layer_offsets: offsets, ...extra,
  };
}

async function open(t, respond, characterId = 42) {
  const doc = fakeDocument();
  const h = { doc, requests: [], toasts: [], saved: [] };
  const tuner = createPortraitTuner({
    documentObj: doc, getCharacterId: () => characterId, getCharacterName: () => '角色',
    requestJson: async (url, options = {}) => {
      h.requests.push([options.method || 'GET', url, options.body]);
      return respond(options.method === 'PUT' ? options.body : null);
    },
    showToast: (message, kind) => h.toasts.push([kind, message]), onSaved: id => h.saved.push(id),
    openModalFn: overlay => { overlay.hidden = false; }, closeModalFn: overlay => { overlay.hidden = true; },
  });
  t.after(() => tuner.dispose());
  await tuner.open();
  await settle();
  const find = (name, value = '') => doc.body.querySelectorAll(`[data-${name}]`)
    .find(element => element.getAttribute(`data-${name}`) === value);
  return Object.assign(h, {
    tuner, find,
    isOpen: () => !doc.querySelector('.modal').parentNode.hidden,
    text: (name, value) => find(name, value)?.textContent,
    async click(action) { find('tuner-action', action).click(); await settle(); },
    set(field, name, value, event = 'change') {
      const element = find(`tuner-${field}`, name);
      element[typeof value === 'boolean' ? 'checked' : 'value'] = value;
      element.dispatchEvent({ type: event });
    },
    layers: () => doc.body.querySelectorAll('[data-tuner-layer]')
      .map(row => `${row.getAttribute('data-tuner-layer')} ${row.children[0].children[0].textContent}`).join(', '),
    nudge: (direction, shiftKey = false) => find('tuner-nudge', direction).dispatchEvent({ type: 'click', shiftKey }),
    at: id => ['left', 'top'].map(side => Number(parseFloat(find('tuner-preview-layer', id).style[side]).toFixed(3))),
    values: () => ['dx', 'dy'].map(axis => find('tuner-input', axis).value),
  });
}
const store = offsets => body => {
  if (!body) return layeredPayload(offsets);
  offsets = JSON.parse(body).offsets;
  return { layer_offsets: offsets };
};

test('the preview shows the chosen outfit, eyes, mouth and blush with every layer named by what it is', async t => {
  const h = await open(t, store({ eye: { dx: 8, dy: -12 } }));
  const options = name => h.find('tuner-control', name).children.map(option => option.textContent);
  assert.deepEqual([options('look'), options('face')], [['站姿 · 校服', '站姿 · 便服'], ['平常 (calm)']]);
  assert.equal(h.layers(), 'body 身体, eye 表情, lips 表情');
  assert.deepEqual([h.at('eye'), h.values()], [[26, 11.5], ['8', '-12']], 'the saved offset is applied once');
  for (const [control, value, layers] of [['blush', true, 'body 身体, eye 表情, lips 表情, blush 腮红'],
    ['blush', false, 'body 身体, eye 表情, lips 表情'], ['eye', 'closed', 'body 身体, eye_shut 眨眼, lips 表情'],
    ['eye', 'half', 'body 身体, eye_half 眨眼, lips 表情'], ['eye', 'open', 'body 身体, eye 表情, lips 表情'],
    ['mouth', 'half', 'body 身体, eye 表情, lips_half 口型'], ['mouth', 'open', 'body 身体, eye 表情, lips_open 口型'],
    ['look', 'a/casual', 'body 身体, eye 表情']]) {
    h.set('control', control, value);
    assert.equal(h.layers(), layers, `${control} ${value}`);
  }
  assert.equal(h.find('tuner-control', 'blush').disabled, true, 'this outfit has no blush');
});

test('nudges and typed offsets move the layer at once, are saved, come back, and can be reset', async t => {
  const server = store({ blush: { dx: 2, dy: 0 } });
  const h = await open(t, server);
  h.find('tuner-layer', 'eye').click();
  h.nudge('right');
  assert.equal(h.text('tuner-layer-badge', 'eye'), 'dx +1, dy +0');
  h.nudge('down', true);
  assert.deepEqual([h.values(), h.at('eye')], [['1', '10'], [25.125, 13.333]]);
  h.set('input', 'dy', '10');
  for (const [typed, dx, event] of [['', '0', 'change'], ['999', '200', 'input'], ['8', '8', 'input']]) {
    h.set('input', 'dx', typed, event);
    assert.deepEqual(h.values(), [dx, '10'], 'at most 200 px');
  }
  assert.match(h.text('tuner-status'), /未保存/);
  await h.click('save');
  const [method, url, body] = h.requests[1];
  assert.deepEqual([method, url, JSON.parse(body).offsets], ['PUT', '/api/characters/42/portrait/layer-offsets',
    { blush: { dx: 2, dy: 0 }, eye: { dx: 8, dy: 10 } }]);
  assert.deepEqual([h.saved, h.toasts[0][0], h.text('tuner-status')], [[42], 'success', '已生效 2 个图层偏移']);
  const again = await open(t, server);
  again.find('tuner-layer', 'eye').click();
  assert.deepEqual([again.values(), again.at('eye')], [['8', '10'], [26, 13.333]]);
  again.click('reset-layer');
  assert.deepEqual([again.values(), again.at('eye')], [['0', '0'], [25, 12.5]]);
  again.click('reset-all');
  await again.click('save');
  assert.deepEqual(JSON.parse(again.requests[1][2]).offsets, {});
});

test('closing with unsaved offsets asks first; a failed save keeps them and can be repeated', async t => {
  const server = store({});
  let release;
  let answer = async body => { await new Promise(done => { release = done; }); return server(body); };
  const h = await open(t, body => (body ? answer(body) : server()));
  h.nudge('right');
  h.find('close').click();
  h.click('cancel-close');
  assert.deepEqual([h.isOpen(), h.find('tuner-unsaved-prompt'), h.values()], [true, undefined, ['1', '0']]);
  h.click('save');
  h.nudge('right');
  h.click('close');
  assert.deepEqual([h.isOpen(), h.find('tuner-unsaved-prompt')], [true, undefined], 'not while it is being saved');
  release();
  await settle();
  assert.deepEqual([h.values()[0], h.tuner.hasUnsavedChanges()], ['2', true], 'an edit made meanwhile is kept');
  answer = async () => { throw new Error('磁盘已满'); };
  await h.click('save');
  assert.deepEqual([h.text('tuner-error'), h.tuner.hasUnsavedChanges(), h.toasts.at(-1)[0]], ['磁盘已满', true, 'error']);
  h.click('close');
  answer = server;
  await h.click('save');
  assert.deepEqual([JSON.parse(h.requests.at(-1)[2]).offsets.eye.dx, h.tuner.hasUnsavedChanges(),
    h.find('tuner-error'), h.find('tuner-unsaved-prompt')], [2, false, undefined, undefined]);
  h.nudge('up');
  h.click('close');
  h.click('confirm-close');
  assert.equal(h.isOpen(), false);
});

test('a portrait that cannot be tuned here says why and offers no save', async t => {
  for (const [payload, name, hint, id] of [
    [layeredPayload({}, { writable: false, is_builtin: true }), 'tuner-readonly-note', /内置角色不可写/],
    [layeredPayload({}, { writable: false }), 'tuner-readonly-note', /该角色包不可写/],
    [{ enabled: true, writable: true, costumes: [{ id: 'a' }, { id: 'b' }] }, 'tuner-notice', /多套服装/],
    [{ enabled: true, writable: false, costumes: [] }, 'tuner-notice', /整图立绘/],
    [layeredPayload({}, { outfits: null }), 'tuner-notice', /无效/], [{ enabled: false }, 'tuner-notice', /暂无立绘/],
    [null, 'tuner-notice', /先选择一个角色/, null], [new Error('断开'), 'tuner-error', /断开/],
  ]) {
    const h = await open(t, () => { if (payload instanceof Error) throw payload; return payload; }, id);
    assert.match(h.text(name), hint);
    assert.equal(h.find('tuner-action', 'save').disabled, true, `${hint}`);
  }
});

test('a whole-image character shows its pictures and replaces one; without art the default comes first', async t => {
  const payload = { enabled: true, writable: true, default_costume: 'default', costumes: [{ id: 'default' }],
    sprites: { default: { default: { file: '/default.png' }, happy: { file: '/happy.png' } } },
    faces: { default: {}, happy: {} }, expression_sets: { gentle: [{ id: 'default' }], happy: [{ id: 'happy' }] } };
  let fail = false;
  const h = await open(t, body => (body && fail ? Promise.reject(new Error('立绘太大')) : payload));
  const card = name => h.find('portrait-card', name);
  const pick = async (name, file) => {
    const target = card(name).querySelector('input');
    target.files = [new File(['x'], file)];
    target.dispatchEvent({ type: 'change', target });
    await settle();
  };
  assert.deepEqual(['default', 'happy', 'sad'].map(name => card(name).querySelector('img')?.src),
    ['/default.png', '/happy.png', undefined]);
  await pick('sad', 'sad.png');
  const [method, url, body] = h.requests[1];
  assert.deepEqual([method, url, body.get('emotion'), body.get('image').name, h.saved],
    ['PUT', '/api/characters/42/portrait/image', 'sad', 'sad.png', [42]]);
  await pick('default', 'a.gif');
  assert.match(h.text('tuner-error'), /仅支持 PNG/);
  fail = true;
  await pick('default', 'a.png');
  assert.match(`${h.find('portrait-pick', 'default').disabled} ${h.text('tuner-error')}`, /^false 立绘太大/);
  const empty = await open(t, () => ({ enabled: false, writable: true }));
  assert.deepEqual(['default', 'happy'].map(name => empty.find('portrait-pick', name).disabled), [false, true]);
});
