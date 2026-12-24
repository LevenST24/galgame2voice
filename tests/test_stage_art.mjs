// The character on stage: face, pose, outfit and place, and the small pictures of the chat list.
import assert from 'node:assert/strict';
import test from 'node:test';
import { createListAvatar } from '../frontend/src/adv/avatar.js';
import { createListener } from '../frontend/src/adv/listening.js';
import { createStaging, stagingTransform } from '../frontend/src/adv/staging.js';
import { fakeDocument, microtasks } from './helpers/adv_dom.mjs';
import { setupStage } from './helpers/stage.mjs';

const size = { width: 800, height: 1600 };
// Poses a and b in two outfits; only pose b can wink. `query` stands for the signature of the image links.
function pack(query = '') {
  const layer = file => ({ canvas: 'base', file: `/${file}.png${query}`, rect: { x: 0, y: 0, ...size }, z: 0 });
  const box = { faceRect: { x: 200, y: 100, width: 400, height: 400 }, headAnchor: { x: 400, y: 100 } };
  const look = (pose, outfit, faces) => ({ pose, outfit, body: [`body_${pose}`], blush: ['blush'], ...box,
    defaultFace: 'smile', crop: { left: 0, top: 0, ...size },
    faces: Object.fromEntries(faces.map(id => [id, { layers: [id] }])) });
  const looks = [['a', ['smile', 'cry']], ['b', ['smile', 'cry', 'wink']]].flatMap(([pose, faces]) =>
    ['uniform', 'casual'].map(outfit => [`${pose}/${outfit}`, look(pose, outfit, faces)]));
  return { version: 3, enabled: true, defaultCostume: 'uniform', default_pose: 'a',
    canvases: { base: size }, poses: { a: {}, b: {} },
    costumes: ['uniform', 'casual'].map(id => ({ id, ...box })), outfits: { uniform: {}, casual: {} },
    layers: Object.fromEntries(['body_a', 'body_b', 'smile', 'cry', 'blush', 'wink'].map(id => [id, layer(id)])),
    faces: { smile: { primary: 'gentle' }, cry: { primary: 'sad' }, wink: { primary: 'happy' } },
    looks: Object.fromEntries(looks), expression_sets: { gentle: [{ id: 'smile' }], sad: [{ id: 'cry' }] } };
}
const look = async h => { const shown = await h.paint(); return `${shown.lookKey} ${shown.state.face}`; };
const spoke = (id, ...acts) => ({ id, role: 'assistant', content: '哼。',
  lines: acts.map((act, index) => ({ index, zh: '哼。', ja: 'ふん。', emotion: 'gentle', act })) });

test('the pose a chat ended in is there again on reload, on switching and with late history', async t => {
  const h = setupStage(t, { voice: false, portrait: pack(), messages: [[spoke('m', { pose: 'b' }, {})], []] });
  assert.equal(await look(h), 'b/uniform smile');
  h.start(); h.line(0, { act: { face: 'wink' } });
  assert.equal(await look(h), 'b/uniform wink');
  h.line(1, { act: { pose: 'a' } }); h.app.action('advance');
  const read = await look(h);
  h.app.update();
  assert.deepEqual([read, await look(h)], ['a/uniform smile', 'a/uniform smile'], 'a refresh does not go back');
  h.done(); h.switchSession(1); await microtasks();
  assert.equal(await look(h), 'a/uniform smile');
  h.sessions[1].messages = [spoke('late', { pose: 'b' })]; h.app.update();
  assert.equal(await look(h), 'b/uniform smile');
});

test('a dropped draft takes its pose with it, a stopped reply leaves the pose of its unread lines', async t => {
  const h = setupStage(t, { voice: false, portrait: pack() });
  await h.paint();
  h.start(); h.line(0, { act: { pose: 'b' } });
  assert.equal(await look(h), 'b/uniform smile');
  h.line(1); h.line(0, { zh: '正式回复。' });
  assert.equal(await look(h), 'a/uniform smile');
  h.line(1, { act: { pose: 'b' } });
  h.app.action('stop'); h.store(); h.emit('cancelled', { originId: 's_0' });
  h.start('turn_1'); h.line(0, { act: { face: 'wink' } });
  assert.equal(await look(h), 'b/uniform wink');
});

test('an outfit tried in the settings keeps the face; saving keeps it on, cancelling and 默认 take it off', async t => {
  const h = setupStage(t, { portrait: pack() });
  await h.paint(); h.start(); h.line(0, { emotion: 'sad' });
  const preview = outfit => {
    h.app.action('settings');
    const select = h.app.configPanel.controls.advOutfit;
    select.value = outfit; select.dispatchEvent({ type: 'change' });
    return look(h);
  };
  assert.equal(await preview('casual'), 'a/casual cry');
  h.q('.adv-config-btn-cancel').click();
  assert.equal(await look(h), 'a/uniform cry');
  await preview('casual'); h.q('.adv-config-btn-save').click();
  assert.deepEqual([await look(h), h.saves.at(-1).advOutfit], ['a/casual cry', 'casual']);
  h.sessions[0].settings.advOutfit = ''; h.app.update();
  assert.equal(await look(h), 'a/uniform cry');
});

test('the character blushes more readily as affection grows, from the saved level and after each reply', async t => {
  let saved;
  const h = setupStage(t, { voice: false, portrait: pack(),
    deps: { loadAffection: () => new Promise(resolve => { saved = resolve; }) } });
  const blushes = async (index, emotion) => {
    if (index !== undefined) h.line(index, { emotion });
    if (index) h.app.action('advance');
    return (await h.paint()).state.blush;
  };
  await h.paint(); h.start();
  assert.equal(await blushes(0, 'shy'), false);
  saved(2);
  assert.deepEqual([await blushes(), await blushes(1, 'gentle')], [true, false], 'level 2 blushes on a shy line');
  h.done({ affection: { score: 45, level: 3, points_earned: 2 } });
  h.start(); h.done({ affection: { score: 0, level: 1, points_earned: 0 } }); // An update that failed.
  h.start();
  assert.equal(await blushes(0, 'gentle'), true);
});

test('image links are renewed before they run out and each morning; if that fails, the picture stays', async t => {
  let wall = 1_800_000_000_000, asked = 0;
  const h = setupStage(t, { deps: { wallNow: () => wall, loadPortrait: async () => {
    asked++;
    return pack(`?exp=${wall / 1000 + 3600}&round=${asked}`);
  } } });
  const now = () => [asked, h.q('.adv-art-status').hidden];
  await h.paint(); h.start(); h.line(0, { emotion: 'sad' }); await h.paint();
  wall += 3539_000; h.clock.tick(3539_000);
  assert.equal(asked, 1);
  wall += 1000; h.clock.tick(1000);
  assert.deepEqual([await look(h), asked], ['a/uniform cry', 2], 'nothing changes on stage');
  h.done(); h.app.action('advance');
  // The timer does not run while the computer sleeps: in the morning the next picture is refused.
  const morning = async emotion => {
    wall += 12 * 3600_000; h.start(); h.line(0, { emotion });
    await h.refuse();
  };
  for (const emotion of ['gentle', 'sad']) {
    await morning(emotion); await h.paint(); h.done(); h.app.action('advance');
  }
  assert.deepEqual(now(), [4, true]);
  await morning('gentle'); await h.refuse(); await h.paint();
  assert.deepEqual(now(), [5, false], 'no loop of requests');
  assert.ok(h.app.sprite.getLastCommitted());
  h.q('.adv-art-status').click(); await h.paint();
  assert.deepEqual(now(), [6, true]);
  // A pack that changed on disk is read again when its character is on stage.
  const reads = [[7], [1], undefined].map(ids => { h.app.reloadCharacters(ids); return asked; });
  assert.deepEqual(reads, [6, 7, 8]);
});

test('without art the stage says so, and leads to the characters when none is chosen', async t => {
  let load = async () => null;
  const h = setupStage(t, { deps: { loadPortrait: id => load(id) } });
  await microtasks();
  const status = h.q('.adv-art-status');
  assert.deepEqual([status.hidden, status.textContent], [false, '此角色暂无立绘']);
  load = async () => { throw new Error('offline'); };
  status.click(); await microtasks();
  assert.deepEqual([h.calls.settings, status.textContent], [0, '立绘暂时无法加载，点击重试']);
  load = async id => { if (id !== 2) throw new Error('offline'); return pack(); };
  h.switchCharacter({ id: 2, name: '有立绘' });
  assert.equal(await look(h), 'a/uniform smile');
  h.switchCharacter({ id: 3, name: '没读到' });
  assert.equal(await h.paint(), null, 'the art of the one before does not stay');
  h.switchCharacter({ name: '角色' }); await h.paint();
  const hint = status.textContent; status.click();
  assert.deepEqual([hint, h.calls.settings], ['还没有选角色，点这里选择', 1]);
});

test('she leans in to a question or a worry and nods to the rest, never the same twice in a row', () => {
  assert.deepEqual(['早安', '晚安', '在吗？', '好累', '明天见', ''].map(createListener()),
    ['nod', null, 'lean-in', null, 'nod', null]);
});

test('moves on stage have limits, wear off by themselves and never cut off the face', () => {
  const s = createStaging({ random: () => 1 });
  const go = (move, times = 1) => {
    for (let i = 0; i < times; i++) s.next({ move });
    return Object.values(s.current());
  };
  assert.deepEqual([go('left', 4), go('right', 8), go('center'), go('approach'), go('closeup')],
    [[-2, 1], [2, 1], [0, 1], [0, 2], [0, 3]]);
  assert.deepEqual([go(undefined, 14), go('retreat', 5)], [[0, 1], [0, 0]]);
  for (let depth = 0; depth < 4; depth++) for (let x = -2; x <= 2; x++) {
    const at = stagingTransform({ x, depth }, { centerX: 1100, headY: 70, faceBottom: 500 });
    assert.ok(at.y + 70 * at.scale >= 20 && at.y + 500 * at.scale <= 680);
    assert.ok(at.x + 1100 * at.scale >= 220 && at.x + 1100 * at.scale <= 1700);
  }
});

test('a chat in the list shows the first letter, then the head; failed pictures keep the letter', async t => {
  const doc = globalThis.document = fakeDocument();
  t.after(() => { delete globalThis.document; delete globalThis.IntersectionObserver; });
  let show;
  globalThis.IntersectionObserver = class { constructor(fn) { show = fn; } observe() {} unobserve() {} };
  const rect = { x: 10, y: 0, width: 100, height: 100 }, layers = [{ file: '/a.png', width: 200, height: 400 }];
  const shiori = { initial: '栞', who: 'a', load: async () => ({ rect, layers }) };
  const row = doc.body.appendChild(createListAvatar(shiori));
  const broken = createListAvatar({ initial: '琉', who: 'b', load: async () => { throw new Error('offline'); } });
  await microtasks();
  assert.deepEqual([row.textContent, row.children.length], ['栞', 0], 'not asked for while out of sight');
  show([row, broken].map(target => ({ target, isIntersecting: true }))); await microtasks();
  assert.deepEqual([row.children[0].src, row.children[0].style.left, broken.textContent], ['/a.png', '-10%', '琉']);
  const same = ['a', 'b'].map(who => createListAvatar({ ...shiori, who, previous: row }) === row);
  assert.deepEqual(same, [true, false], 'redrawing the list keeps the picture');
  row.children[0].onerror();
  assert.deepEqual([row.textContent, row.children.length], ['栞', 0]);
});
