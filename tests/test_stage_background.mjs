// The background behind the character: time of day, 自动, the story's places, the 背景 panel and expiring links.
import assert from 'node:assert/strict';
import test from 'node:test';
import { effectiveBackgroundKey, resolveVariant, timeOfDay } from '../frontend/src/adv/background.js';
import { microtasks } from './helpers/adv_dom.mjs';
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
const chosen = h => h.all('.adv-bg-tile').find(tile => tile.getAttribute('aria-pressed') === 'true').dataset.background;
const pick = (h, key) => h.all('.adv-bg-tile').find(tile => tile.dataset.background === key).click();
const pickTime = (h, time) => h.all('.adv-bg-time').find(button => button.dataset.time === time).click();

test('day, evening and night follow the clock; a missing picture uses the closest light', () => {
  const at = hour => timeOfDay(new Date(2026, 9, 20, hour, 0, 0));
  assert.deepEqual([5, 6, 15, 16, 18, 19].map(at), ['night', 'day', 'day', 'evening', 'evening', 'night']);
  const found = (times, time) => resolveVariant({ id: 'x', variants: urls('x', ...times) }, time)?.time ?? null;
  assert.equal(found(['day', 'evening'], 'night'), 'evening');
  assert.equal(found(['day', 'night'], 'evening'), 'day');
  assert.deepEqual([found(['night'], 'day'), found([], 'day')], ['night', null]);
});

test('自动 shows the default of the character\'s work, also when the chosen picture was deleted', () => {
  const at = (stored, work, works = [{ id: 'cafe', default: 'cafe/beach' }, { id: 'onsen' }], list = LIST) =>
    effectiveBackgroundKey(stored, { list, works, work });
  assert.deepEqual([at('', 'cafe'), at('', 'onsen'), at('', 'cafe', [{ id: 'cafe', default: 'cafe/gone' }])],
    ['cafe/beach', 'onsen/hot', 'cafe/hall']);
  assert.deepEqual([at('none', 'cafe'), at('', 'riddle'), at('', null)], ['', '', '']);
  assert.deepEqual([at('onsen/hot', 'cafe'), at('cafe/gone', 'cafe')], ['onsen/hot', 'cafe/beach']);
  assert.equal(at('cafe/gone', 'cafe', [], []), 'cafe/gone', 'nothing is decided before the list is there');
});

test('each chat has its own background, chosen in the panel, painted at once and saved', async t => {
  const h = withBackgrounds(t);
  assert.equal(await bg(h), '/bg/hall/day.png', '自动');
  h.start(); h.line(); h.line(1);
  h.q('.adv-qm-btn-background').click();
  assert.deepEqual([h.app.bgPanel.isOpen, chosen(h), tiles(h)], [true, '', ['', 'none', 'cafe/hall', 'cafe/beach']]);
  h.key('Enter');
  assert.equal(h.app.player.currentIndex, 0, 'the reply waits behind the panel');
  pick(h, 'cafe/beach');
  assert.equal(h.background(), '/bg/hall/day.png', 'the old picture stays until the new one can be shown');
  assert.equal(await bg(h), '/bg/beach/day.png');
  pickTime(h, 'night');
  assert.equal(await bg(h), '/bg/beach/night.png');
  assert.deepEqual(h.saves.at(-1), { advBackground: 'cafe/beach', advBgTime: 'night' });
  h.key('Escape');
  assert.equal(h.app.bgPanel.isOpen, false);
  h.app.action('advance');
  assert.equal(h.app.player.currentIndex, 1);
  open(h);
  assert.equal(chosen(h), 'cafe/beach');
  h.switchSession(1);
  assert.equal(h.app.bgPanel.isOpen, false);
  assert.equal(await bg(h), '/bg/hall/day.png');
  open(h); pick(h, 'none');
  assert.equal(await bg(h), '');
  h.switchSession(0);
  assert.equal(await bg(h), '/bg/beach/night.png');
  assert.equal(h.app.backgroundUrl('onsen/hot', 'day', 'cafe'), '/bg/hot/night.png', 'pictures of the home page');
});

test('the panel lists the character\'s work first; 显示其他作品 adds the others; the keyboard stays inside', async t => {
  const h = withBackgrounds(t);
  await microtasks();
  const panel = open(h), titles = () => h.all('.adv-bg-group-title').map(node => node.textContent);
  h.q('.adv-bg-show-others').click();
  assert.deepEqual([tiles(h).length, titles(), h.saves], [5, ['喫茶ステラ', '温泉街'], []]);
  h.q('.adv-bg-close').click(); open(h);
  assert.equal(tiles(h).length, 4);
  pick(h, 'cafe/beach'); pickTime(h, 'evening');
  assert.equal(h.all('.adv-bg-thumb').at(-1).src, '/bg/beach/day.png');
  const buttons = () => panel.dialog.querySelectorAll('button').filter(node => !node.disabled && node.tabIndex >= 0);
  const tab = shiftKey => panel.dialog.dispatchEvent({ type: 'keydown', key: 'Tab', shiftKey });
  buttons().at(-1).focus(); tab(false);
  assert.equal(h.doc.activeElement, buttons()[0]);
  tab(true);
  assert.equal(h.doc.activeElement, buttons().at(-1));
  h.q('.adv-bg-backdrop').click();
  assert.equal(panel.isOpen, false);
  h.sessions[0].settings.advBackground = 'onsen/hot'; h.app.update(); open(h);
  assert.deepEqual([tiles(h).length, chosen(h)], [5, 'onsen/hot'], 'a choice from another work is in view');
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
  h.start(); h.line(0, { act: { scene: 'cafe/beach' } });
  assert.equal(await bg(h), '/bg/beach/day.png');
  h.line(1, { act: { scene: 'mars' } }); h.line(2, { act: { place: '水族馆' } });
  h.app.action('advance'); h.app.action('advance');
  assert.equal(await bg(h), '/bg/beach/day.png');
  assert.equal(h.app.stageNotice.current.badge, '水族馆');
  h.done();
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
  const HALF_DAY = 12 * 3600 * 1000;
  const h = withBackgrounds(t, { deps: { wallNow: () => wall }, backgrounds: () => {
    if (offline) throw new Error('offline');
    round += 1;
    const link = url => `${url}?exp=${(wall + HALF_DAY) / 1000}&round=${round}`;
    return { works: WORKS, backgrounds: LIST.map(item => ({ ...item,
      variants: Object.fromEntries(Object.entries(item.variants).map(([time, url]) => [time, link(url)])) })) };
  } });
  assert.match(await bg(h), /hall\/day.*round=1$/);
  open(h).close();
  assert.equal(h.calls.backgrounds, 1);
  const later = async (round, renew) => {
    wall += HALF_DAY; renew();
    await microtasks(); await microtasks();
    assert.equal(h.calls.backgrounds, round);
    assert.match(h.app.backgroundUrl('cafe/beach', 'day', 'cafe'), new RegExp(`round=${round}$`));
  };
  await later(2, () => open(h));
  assert.match(h.all('.adv-bg-thumb').at(-1).src, /round=2$/);
  h.app.bgPanel.close();
  await later(3, () => h.app.prepareHome());
  await later(4, () => { h.doc.visibilityState = 'visible'; h.doc.dispatchEvent({ type: 'visibilitychange' }); });
  open(h); pick(h, 'cafe/beach'); await h.refuse();
  assert.equal(h.calls.backgrounds, 4, 'a picture that fails before that is not a reason');
  wall += HALF_DAY; pick(h, 'cafe/hall'); await h.refuse();
  assert.equal(h.calls.backgrounds, 5);
  assert.match(await bg(h), /round=5$/);
  offline = true; wall += HALF_DAY; open(h); await microtasks();
  assert.equal(tiles(h).length, 4, 'a list that cannot be renewed stays');
});

test('a new work brings its backgrounds; without the list the sky and the panel still work', async t => {
  let known = { works: [WORKS[0]], backgrounds: LIST.slice(0, 2) };
  const h = withBackgrounds(t, { backgrounds: () => known });
  await bg(h);
  h.switchCharacter({ id: 2, name: '乙', work: 'cafe' }); await bg(h);
  assert.equal(h.calls.backgrounds, 1);
  known = { works: WORKS, backgrounds: LIST };
  h.switchCharacter({ id: 3, name: '丙', work: 'onsen' });
  await microtasks(); await microtasks();
  assert.equal(await bg(h), '/bg/hot/night.png');
  let arrive;
  const slow = withBackgrounds(t, { backgrounds: () => new Promise(resolve => { arrive = resolve; }) });
  slow.start(); slow.line(0, { act: { scene: 'cafe/beach' } }); arrive(known);
  assert.equal(await bg(slow), '/bg/beach/day.png', 'a place named before the list was there');
  const shiori = withBackgrounds(t, { character: { id: 1, name: '澄川 栞', work: 'builtin_shiori' } });
  assert.match(await bg(shiori), /demo\/bg/, 'the built-in character has her own');
  const offline = withBackgrounds(t, { backgrounds: () => { throw new Error('无法连接本机服务。'); } });
  assert.equal(await bg(offline), '');
  open(offline);
  assert.deepEqual(tiles(offline), ['', 'none']);
});
