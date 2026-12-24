// The background behind the character: time of day, 自动, the story's places, the 背景 panel and expiring links.
import assert from 'node:assert/strict';
import test from 'node:test';
import { effectiveBackgroundKey, timeOfDay } from '../frontend/src/adv/background.js';
import { createStageWeather, isIndoors, WEATHERS } from '../frontend/src/adv/stage_weather.js';
import { fakeDocument, microtasks } from './helpers/adv_dom.mjs';
import { setupStage } from './helpers/stage.mjs';

const urls = (id, ...times) => Object.fromEntries(times.map(time => [time, `/bg/${id}/${time}.png`]));
const LIST = [
  { key: 'cafe/hall', work: 'cafe', id: 'hall', name: '咖啡店', variants: urls('hall', 'day', 'evening', 'night') },
  { key: 'cafe/beach', work: 'cafe', id: 'beach', name: '海边', variants: urls('beach', 'day', 'night') },
  { key: 'onsen/hot', work: 'onsen', id: 'hot', name: '温泉', variants: urls('hot', 'night') },
];
const WORKS = [{ id: 'cafe', name: '喫茶ステラ' }, { id: 'onsen', name: '温泉街' }];
const day = { advBackground: '', advBgTime: 'day' };
const withBackgrounds = (t, options = {}) => setupStage(t, { voice: false, settings: day,
  backgrounds: () => ({ works: WORKS, backgrounds: LIST }), ...options });
const bg = async h => { await h.paint(); return h.background(); };
const open = h => { h.app.action('background'); return h.app.bgPanel; };
const tiles = h => h.all('.adv-bg-tile').map(tile => tile.dataset.background);
const pressed = button => button.getAttribute('aria-pressed') === 'true';
const chosen = h => [h.all('.adv-bg-tile').find(pressed).dataset.background,
  h.all('.adv-bg-time').find(button => button.dataset.time && pressed(button)).dataset.time];
const pick = (h, key) => h.all('.adv-bg-tile').find(tile => tile.dataset.background === key).click();
const pickTime = (h, time) => h.all('.adv-bg-time').find(button => button.dataset.time === time).click();

test('the light follows the hour, and 自动 is the default of the work', () => {
  const hour = at => timeOfDay(new Date(2026, 9, 20, at, 0, 0));
  assert.deepEqual([5, 6, 15, 16, 18, 19].map(hour), ['night', 'day', 'day', 'evening', 'evening', 'night']);
  const at = (stored, work, works = [{ id: 'cafe', default: 'cafe/beach' }, { id: 'onsen' }], list = LIST) =>
    effectiveBackgroundKey(stored, { list, works, work });
  assert.deepEqual([at('', 'cafe'), at('', 'onsen'), at('', 'cafe', [{ id: 'cafe', default: 'cafe/gone' }])],
    ['cafe/beach', 'onsen/hot', 'cafe/hall']);
  assert.deepEqual([at('none', 'cafe'), at('', 'riddle'), at('onsen/hot', 'cafe')], ['', '', 'onsen/hot']);
  assert.deepEqual([at('cafe/gone', 'cafe'), at('cafe/gone', 'cafe', [], [])], ['cafe/beach', 'cafe/gone'],
    'a deleted picture is replaced, but not before the list is there');
});

test('each chat has its own background, chosen in the panel, painted at once and saved', async t => {
  const h = withBackgrounds(t);
  assert.equal(await bg(h), '/bg/hall/day.png', '自动');
  h.start(); h.line(); h.line(1);
  const button = h.q('.adv-qm-btn-background');
  button.focus(); button.click();
  assert.deepEqual([h.app.bgPanel.isOpen, chosen(h), tiles(h)],
    [true, ['', 'day'], ['', 'none', 'cafe/hall', 'cafe/beach']]);
  assert.match(h.q('.adv-bg-swatch').style.backgroundImage, /hall\/day/, '自动 shows what it stands for');
  h.key('Enter');
  assert.equal(h.app.player.currentIndex, 0, 'the reply waits behind the panel');
  pick(h, 'cafe/beach');
  assert.equal(h.background(), '/bg/hall/day.png', 'the old picture stays until the new one can be shown');
  assert.equal(await bg(h), '/bg/beach/day.png');
  pickTime(h, 'night');
  assert.equal(await bg(h), '/bg/beach/night.png');
  assert.deepEqual(h.saves.at(-1), { advBackground: 'cafe/beach', advBgTime: 'night' });
  h.app.bgPanel.dialog.dispatchEvent({ type: 'keydown', key: 'Escape' });
  assert.deepEqual([h.app.bgPanel.isOpen, h.doc.activeElement], [false, button]);
  h.app.action('advance');
  assert.equal(h.app.player.currentIndex, 1);
  open(h);
  assert.deepEqual(chosen(h), ['cafe/beach', 'night']);
  h.switchSession(1);
  assert.equal(h.app.bgPanel.isOpen, false);
  assert.equal(await bg(h), '/bg/hall/day.png');
  open(h); pick(h, 'none');
  assert.deepEqual([await bg(h), chosen(h)[0]], ['', 'none']);
  h.switchSession(0);
  assert.equal(await bg(h), '/bg/beach/night.png');
  assert.equal(h.app.backgroundUrl('onsen/hot', 'day', 'cafe'), '/bg/hot/night.png', 'pictures of the home page');
  assert.deepEqual(h.app.listBackgrounds().map(({ name }) => name), ['咖啡店', '海边', '温泉']);
});

test('the panel lists the character\'s work first; 显示其他作品 adds the others; the keyboard stays inside', async t => {
  const h = withBackgrounds(t);
  await microtasks();
  const panel = open(h), titles = () => h.all('.adv-bg-group-title').map(node => node.textContent);
  h.q('.adv-bg-show-others').click();
  assert.deepEqual([tiles(h).length, titles(), h.saves], [5, ['喫茶ステラ', '温泉街'], []]);
  h.q('.adv-bg-close').click(); open(h);
  assert.equal(tiles(h).length, 4);
  pickTime(h, 'evening');
  assert.equal(h.all('.adv-bg-thumb').at(-1).src, '/bg/beach/day.png');
  const buttons = [h.all('.adv-bg-time')[0], ...h.all('.adv-bg-tile')];
  buttons.at(-1).focus();
  for (const [shiftKey, index] of [[false, 0], [true, -1]]) {
    panel.dialog.dispatchEvent({ type: 'keydown', key: 'Tab', shiftKey });
    assert.ok(h.doc.activeElement === buttons.at(index));
  }
  h.q('.adv-bg-backdrop').click();
  assert.equal(panel.isOpen, false);
  h.sessions[0].settings.advBackground = 'onsen/hot'; h.app.update(); open(h);
  assert.deepEqual([tiles(h).length, chosen(h)[0]], [5, 'onsen/hot'], 'a choice from another work is in view');
});

test('自动 changes with the hour; a picture that comes too late or not at all replaces nothing', async t => {
  t.mock.timers.enable({ apis: ['Date', 'setTimeout'], now: new Date(2026, 9, 20, 15, 59, 30) });
  const h = withBackgrounds(t, { settings: { advBackground: '', advBgTime: 'auto' } });
  assert.equal(await bg(h), '/bg/hall/day.png');
  t.mock.timers.tick(60000);
  assert.equal(await bg(h), '/bg/hall/evening.png');
  open(h); pickTime(h, 'day'); await bg(h);
  pick(h, 'cafe/beach'); pick(h, 'cafe/hall');
  assert.equal(await bg(h), '/bg/hall/day.png');
  pick(h, 'cafe/beach'); await h.refuse();
  assert.equal(h.background(), '/bg/hall/day.png', 'a broken picture leaves the last one');
  h.sessions[1].settings = { ...h.sessions[1].settings, advBackground: 'cafe/beach' };
  h.switchSession(1); await h.refuse();
  assert.equal(h.background(), '', 'but never the one of another chat');
});

test('自动 follows the story, also when a chat is opened again, and names places without a picture', async t => {
  const h = withBackgrounds(t);
  await bg(h);
  h.start(); h.line();
  h.line(1, { act: { scene: 'cafe/beach' } });
  h.line(2, { act: { scene: 'mars' } }); h.line(3, { act: { place: '水族馆' } });
  h.done(); h.app.update();
  assert.equal(await bg(h), '/bg/hall/day.png', 'not before its line is read');
  h.app.action('advance');
  assert.equal(await bg(h), '/bg/beach/day.png');
  h.app.action('advance'); h.app.action('advance');
  assert.equal(h.app.stageNotice.current.badge, '水族馆');
  open(h); pickTime(h, 'night');
  assert.equal(await bg(h), '/bg/beach/night.png', 'another time of day is no other place');
  h.sessions[1].messages = [{ id: 'm', role: 'assistant', lines: [{ index: 0, zh: '到了。', act: { scene: 'beach' } }] }];
  h.switchSession(1);
  assert.equal(await bg(h), '/bg/beach/day.png');
  h.sessions[1].messages = []; h.switchSession(0); h.sessions[0].messages = [];
  h.switchSession(1);
  assert.equal(await bg(h), '/bg/hall/day.png');
});

test('a dropped draft takes its place with it, but not a background the player chose meanwhile', async t => {
  const h = withBackgrounds(t);
  await bg(h);
  h.start(); h.line(0, { act: { scene: 'cafe/beach' } }); await bg(h);
  h.line(0, { zh: '正式回复。' });
  assert.equal(await bg(h), '/bg/hall/day.png');
  h.line(1); open(h); pick(h, 'cafe/beach');
  h.app.action('close_overlay'); await bg(h);
  h.line(0, { act: { scene: 'cafe/hall' } });
  assert.equal(await bg(h), '/bg/beach/day.png');
});

test('links that ran out are read again by the panel, the home page, a tab shown again and after an error', async t => {
  let wall = 1_800_000_000_000, round = 0, offline = false;
  const HALF_DAY = 12 * 3600 * 1000, query = () => `?exp=${(wall + HALF_DAY) / 1000}&round=${round}`;
  const h = withBackgrounds(t, { deps: { wallNow: () => wall }, backgrounds: () => {
    if (offline) throw new Error('offline');
    round += 1;
    return { works: WORKS, backgrounds: LIST.map(item => ({ ...item,
      variants: Object.fromEntries(Object.entries(item.variants).map(([time, url]) => [time, url + query()])) })) };
  } });
  assert.match(await bg(h), /hall\/day.*round=1$/);
  const later = async (round, renew) => {
    wall += HALF_DAY; renew();
    await microtasks(); await microtasks();
    assert.equal(h.calls.backgrounds, round);
    assert.match(h.app.backgroundUrl('cafe/beach', 'day', 'cafe'), new RegExp(`round=${round}$`));
  };
  await later(2, () => open(h));
  assert.match(h.all('.adv-bg-thumb').at(-1).src, /round=2$/);
  h.app.bgPanel.close();
  await later(3, () => { h.app.prepareHome(); h.app.action('background'); h.app.action('stop'); });
  assert.equal(h.app.bgPanel.isOpen, false, 'the panel does not open late over something else');
  await later(4, () => { h.doc.visibilityState = 'visible'; h.doc.dispatchEvent({ type: 'visibilitychange' }); });
  open(h); pick(h, 'cafe/beach'); await h.refuse();
  assert.equal(h.calls.backgrounds, 4, 'a picture that fails before that is not a reason');
  wall += HALF_DAY; pick(h, 'cafe/hall'); await h.refuse();
  assert.match(await bg(h), /round=5$/);
  offline = true; wall += HALF_DAY; open(h); await microtasks();
  assert.equal(tiles(h).length, 4, 'a list that cannot be renewed stays');
});

test('a new work brings its backgrounds; without the list the sky and the panel still work', async t => {
  let known = { works: [WORKS[0]], backgrounds: LIST.slice(0, 2) }, arrive;
  const h = withBackgrounds(t, { backgrounds: () => known });
  await bg(h);
  h.switchCharacter({ id: 2, name: '乙', work: 'cafe' }); await bg(h);
  assert.equal(h.calls.backgrounds, 1);
  known = { works: WORKS, backgrounds: LIST };
  h.switchCharacter({ id: 3, name: '丙', work: 'onsen' }); await microtasks();
  assert.equal(await bg(h), '/bg/hot/night.png');
  h.switchCharacter({ id: 4, name: '丁', work: 'riddle' }); await bg(h); open(h);
  assert.deepEqual([tiles(h).length, h.q('.adv-bg-show-others').hidden], [5, true], 'no pictures of the own work');
  known = { works: WORKS, backgrounds: LIST.slice(1) };
  h.app.reloadCharacters([7]); await microtasks();
  assert.equal(tiles(h).length, 4, 'a picture deleted on disk goes from the open panel');
  const slow = withBackgrounds(t, { backgrounds: () => new Promise(resolve => { arrive = resolve; }) });
  slow.start(); slow.line(0, { act: { scene: 'cafe/beach' } }); arrive({ works: WORKS, backgrounds: LIST });
  assert.equal(await bg(slow), '/bg/beach/day.png', 'a place named before the list was there');
  const shiori = withBackgrounds(t, { character: { id: 1, name: '澄川 栞', work: 'builtin_shiori' } });
  assert.match(await bg(shiori), /demo\/bg/, 'the built-in character has her own');
  // With no pictures installed anyone stands in front of hers, until the player adds some or picks another.
  known = { works: [], backgrounds: [] };
  const bare = withBackgrounds(t, { backgrounds: () => known });
  assert.match(await bg(bare), /demo\/bg/);
  open(bare);
  assert.deepEqual(tiles(bare), ['', 'none', 'builtin_shiori/seaside_sunset']);
  pick(bare, 'none');
  assert.equal(await bg(bare), '');
  pick(bare, 'builtin_shiori/seaside_sunset');
  known = { works: WORKS, backgrounds: LIST };
  bare.app.reloadCharacters([7]); await microtasks();
  assert.match(await bg(bare), /demo\/bg/, 'one picked by hand is kept');
  pick(bare, '');
  assert.equal(await bg(bare), '/bg/hall/day.png');
  const offline = withBackgrounds(t, { backgrounds: () => { throw new Error('无法连接本机服务。'); } });
  assert.equal(await bg(offline), '');
  open(offline);
  assert.deepEqual(tiles(offline), ['', 'none']);
});

test('天气 is saved with the chat, shown on the stage and chosen in the panel', async t => {
  const h = withBackgrounds(t); await bg(h);
  open(h);
  const press = label => h.all('.adv-bg-time').find(button => button.textContent === label);
  press('下雪').click();
  assert.deepEqual([h.saves.at(-1), pressed(press('下雪')), h.q('.adv-weather') !== null], [{ advWeather: 'snow' }, true, false], 'the café has a roof');
  pick(h, 'cafe/beach');
  assert.ok(h.q('.adv-weather'), 'outside it snows');
  h.app.action('close_overlay'); h.switchSession(1);
  assert.equal(h.q('.adv-weather'), null, 'another chat has its own weather');
});

test('the panel has a page for pictures and one for sounds, and opens on the pictures', async t => {
  const h = withBackgrounds(t); await bg(h);
  const panel = open(h);
  const press = label => h.all('.adv-bg-time').find(button => button.textContent === label);
  const page = node => { let at = node; while (at.parentNode.className !== 'adv-bg-body') at = at.parentNode; return at.style.display; };
  const shown = () => [page(h.q('.adv-bg-grid')), page(press('雨声'))];
  assert.deepEqual(shown(), ['contents', 'none']);
  press('声音').click();
  assert.deepEqual([shown(), pressed(press('声音'))], [['none', 'contents'], true]);
  press('画面').focus();
  panel.dialog.dispatchEvent({ type: 'keydown', key: 'Tab', shiftKey: true });
  assert.equal(h.doc.activeElement.textContent, '炉火', 'Tab stays on what is shown');
  h.app.action('close_overlay'); open(h);
  assert.deepEqual(shown(), ['contents', 'none']);
});

test('天气: everything stays around the stage, at rest away from it, and still for those who want no motion', () => {
  assert.deepEqual([['w/a', '教室'], ['w/library', 'bg'], ['w/a', '海边'], ['classroom/beach', '海边']]
    .map(([id, name]) => isIndoors({ id, name })), [true, true, false, false]);
  for (const [kind] of WEATHERS.slice(1)) {
    const doc = Object.assign(fakeDocument(), { visibilityState: 'visible' }), stage = doc.body.appendChild(doc.createElement('div'));
    const world = { home: false, still: false, weather: kind, next: null, points: [], cleared: 0 };
    const at = (x, y) => world.points.push([x, y]);
    const ctx = new Proxy({}, { get: (_, name) => ({ moveTo: (x, y) => { if (kind === 'rain') at(x, y); }, arc: at, translate: at, clearRect: () => { world.cleared += 1; },
      createRadialGradient: (x, y) => { at(x, y); return { addColorStop() {} }; } })[name] || (() => {}), set: () => true });
    const make = doc.createElement;
    doc.createElement = tag => Object.assign(make.call(doc, tag), tag === 'canvas' && { clientWidth: 1280, clientHeight: 720, getContext: () => ctx });
    let value = 0.31;
    const weather = createStageWeather({ stage, doc, getWeather: () => world.weather, atHome: () => world.home, matchMedia: () => ({ matches: world.still }),
      frame: run => { world.next = run; return 1; }, cancel: () => { world.next = null; }, random: () => (value = (value * 7.13 + 0.17) % 1) });
    weather.sync();
    for (let now = 1000; now < 21000; now += 40) world.next(now);
    assert.ok(world.points.length > 1000 && world.cleared === 500, kind);
    assert.ok(world.points.every(([x, y]) => (x >= -60 && x <= 1340 && y >= -80 && y <= 780)), kind);
    world.home = true; world.next(30000);
    assert.deepEqual([world.cleared, stage.querySelector('canvas').style.visibility], [500, 'hidden'], 'the home page has no weather');
    world.home = false; world.still = true; world.next(31000); world.next = null;
    assert.equal(world.cleared, 501);
    world.weather = 'none'; weather.sync();
    assert.equal(stage.querySelector('canvas'), null);
  }
});
