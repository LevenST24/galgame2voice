// P6b: stage background view, 背景 panel (per-work packs) and the adv_app wiring.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { fakeDocument, fakeClock, Element, microtasks } from './helpers/adv_dom.mjs';
import { BG_TIME_CHOICES, createBackgroundView, effectiveBackgroundKey, normalizeBackgroundSelection,
  resolveVariant, timeOfDay } from '../frontend/src/adv/background.js';
import { createBgPanel } from '../frontend/src/adv/bg_panel.js';
import { mountAdv } from '../frontend/src/adv/adv_app.js';
import { pickSettings } from '../frontend/src/session_data.js';
import { DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';

// A background is addressed by its global "<work>/<id>" key; the panel filters by
// the active character's work and can reveal every work.
const LIST = [
  { key: 'cafe/stella', work: 'cafe', id: 'stella', name: '咖啡店', variants: {
    day: '/bg/cafe/day.png', evening: '/bg/cafe/evening.png', night: '/bg/cafe/night.png' } },
  { key: 'cafe/beach', work: 'cafe', id: 'beach', name: '海边', variants: { day: '/bg/beach/day.png', night: '/bg/beach/night.png' } },
  { key: 'onsen/hot', work: 'onsen', id: 'hot', name: '温泉', variants: { night: '/bg/onsen/night.png' } },
];
const WORKS = [{ id: 'cafe', name: '喫茶ステラ' }, { id: 'onsen', name: '温泉街' }];
const ALL_KEYS = ['', 'none', 'cafe/stella', 'cafe/beach', 'onsen/hot'];
const CAFE_KEYS = ['', 'none', 'cafe/stella', 'cafe/beach'];

function imageFactory(doc, loads) {
  return class Image extends Element {
    constructor() { super('img', doc); }
    decode() {
      // Only display-buffer requests count here; P8 checks the detached variant preloads.
      if (!this.classList.contains('adv-bg-image')) return Promise.resolve();
      const load = { image: this, url: this.src, settled: false };
      load.promise = new Promise((resolve, reject) => { load.resolve = resolve; load.reject = reject; });
      loads.push(load);
      return load.promise;
    }
  };
}

// Settles every pending artwork request so a decode can finish and fade.
async function flush(loads, mode = 'resolve') {
  const pending = loads.filter(load => !load.settled && load.url.startsWith('/bg/'));
  pending.forEach(load => { load.settled = true; if (mode === 'reject') load.reject(new Error('decode failed')); else load.resolve(); });
  await microtasks();
  return pending;
}

const skyOf = layer => layer.querySelector('.adv-bg-sky');
const shownOf = layer => layer.querySelectorAll('.adv-bg-image').filter(node => node.classList.contains('is-visible'));

function setupView(t, options = {}) {
  const doc = fakeDocument(); globalThis.document = doc;
  const clock = fakeClock(), loads = [], reduced = { matches: Boolean(options.reducedMotion) };
  let wall = new Date(2026, 9, 20, options.hour ?? 10, 0, 0);
  const layer = doc.createElement('div'); layer.className = 'adv-layer adv-layer-bg';
  const view = createBackgroundView({ layer, now: () => wall, setTimer: (fn, ms) => clock.setTimeout(fn, ms),
    clearTimer: id => clock.clearTimeout(id), matchMedia: () => reduced, ImageClass: imageFactory(doc, loads), documentObj: doc });
  t.after(() => view.destroy());
  return { layer, view, clock, loads, reduced, setHour: hour => { wall = new Date(2026, 9, 20, hour, 0, 0); },
    sky: () => skyOf(layer), shown: () => shownOf(layer) };
}

function setupPanel(t, options = {}) {
  const doc = fakeDocument(); globalThis.document = doc;
  const container = doc.body.appendChild(Object.assign(doc.createElement('div'), { className: 'adv-layer adv-layer-overlay' }));
  const saves = [], previews = [], opens = [];
  let selection = options.selection || { id: '', time: 'auto' };
  const panel = createBgPanel(container, {
    getList: () => (options.list === undefined ? LIST : options.list), getWorks: () => (options.works === undefined ? WORKS : options.works),
    getWork: () => options.characterWork ?? null, getSelection: () => selection, saveSettings: patch => saves.push(patch),
    onPreview: next => { selection = next; previews.push(next); }, onOpen: () => opens.push('open'), onClose: () => opens.push('close'),
    now: () => new Date(2026, 9, 20, options.hour ?? 10, 0, 0), documentObj: doc });
  t.after(() => panel.destroy());
  const tiles = () => panel.dialog.querySelectorAll('.adv-bg-tile');
  return { doc, container, panel, saves, previews, opens, tiles,
    times: () => panel.dialog.querySelectorAll('.adv-bg-time'),
    groups: () => panel.dialog.querySelectorAll('.adv-bg-group-title').map(node => node.textContent),
    toggle: () => panel.dialog.querySelector('.adv-bg-show-others'),
    keys: () => tiles().map(tile => tile.dataset.background),
    nameOf: tile => tile.querySelector('.adv-bg-name').textContent,
    thumbOf: tile => tile.querySelector('.adv-bg-thumb'),
    swatch: i => tiles()[i].querySelector('.adv-bg-swatch') };
}

function setupApp(t, options = {}) {
  const doc = fakeDocument(); globalThis.document = doc;
  const clock = fakeClock(), loads = [], listeners = new Map(), saves = [], calls = { fetches: 0 };
  const sessions = [0, 1].map(n => ({ id: `s_${n}`, title: `对话 ${n}`, settings: { ...DEFAULT_SESSION_SETTINGS, advEnabled: true, ...options.settings }, messages: [] }));
  let active = sessions[0], subscription = null;
  const dom = Object.fromEntries(['root', 'sidebar', 'messages', 'input', 'micBtn'].map(key => [key, doc.createElement(key === 'input' ? 'textarea' : 'div')]));
  for (const node of Object.values(dom)) doc.body.appendChild(node);
  const controller = { busy: false, sent: [],
    on(type, fn) { if (!listeners.has(type)) listeners.set(type, new Set()); listeners.get(type).add(fn); return () => listeners.get(type)?.delete(fn); },
    send(text) { this.sent.push(text); return true; }, canRetry() { return false; }, retry() {}, stop() {} };
  const app = mountAdv(dom, { controller, audio: { playLine() { return new Promise(() => {}); }, stopLine() {} }, clock,
    getSession: () => active, voiceEnabled: () => false, wallNow: options.wallNow,
    getCharacter: options.getCharacter || (() => (options.characterWork ? { id: 'c', name: '角色', work: options.characterWork } : null)),
    loadPortrait: null, ImageClass: imageFactory(doc, loads), raf: () => 0, cancelRaf: () => {},
    matchMedia: () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} }), viewport: doc.createElement('div'),
    saveSettings: patch => { saves.push(patch); active.settings = pickSettings({ ...active.settings, ...patch }, DEFAULT_SESSION_SETTINGS); },
    fetchBackgrounds: async () => { calls.fetches++; return options.fetchBackgrounds ? options.fetchBackgrounds() : { works: WORKS, backgrounds: LIST }; },
    subscribe: fn => { subscription = fn; return () => { subscription = null; }; }, subscribeOverlay: () => () => {} });
  t.after(() => app.unmount());
  return { doc, dom, app, loads, saves, sessions, controller, calls,
    switchSession: index => { active = sessions[index]; subscription?.(); }, notify: () => subscription?.(),
    sky: () => skyOf(app.stage.background), shown: () => shownOf(app.stage.background),
    tiles: () => app.bgPanel.dialog.querySelectorAll('.adv-bg-tile') };
}

test('timeOfDay: 06-15 day, 16-18 evening, 19-05 night', () => {
  const at = hour => timeOfDay(new Date(2026, 9, 20, hour, 0, 0));
  assert.deepEqual([0, 4, 5, 19, 23].map(at), ['night', 'night', 'night', 'night', 'night']);
  assert.deepEqual([6, 12, 15].map(at), ['day', 'day', 'day']);
  assert.deepEqual([16, 17, 18].map(at), ['evening', 'evening', 'evening']);
  assert.equal(timeOfDay(undefined), 'day', 'an unusable clock falls back to day');
});

test('resolveVariant: a missing variant uses the next closest light level', () => {
  const [cafe, beach, onsen] = LIST;
  assert.deepEqual(resolveVariant(cafe, 'day'), { time: 'day', url: '/bg/cafe/day.png' });
  // night -> evening -> day; evening -> day -> night; day -> evening -> night
  assert.deepEqual(resolveVariant(beach, 'night'), { time: 'night', url: '/bg/beach/night.png' });
  assert.deepEqual(resolveVariant({ id: 'x', variants: { day: '/d', evening: '/e' } }, 'night'), { time: 'evening', url: '/e' });
  assert.deepEqual(resolveVariant(beach, 'evening'), { time: 'day', url: '/bg/beach/day.png' });
  assert.deepEqual(resolveVariant(onsen, 'evening'), { time: 'night', url: '/bg/onsen/night.png' });
  assert.deepEqual(resolveVariant(onsen, 'day'), { time: 'night', url: '/bg/onsen/night.png' });
  assert.deepEqual(resolveVariant({ id: 'x', variants: { night: '/n' } }, 'day'), { time: 'night', url: '/n' });
  assert.equal(resolveVariant({ id: 'x', variants: {} }, 'day'), null);
  assert.equal(resolveVariant(null, 'day'), null);
});

test('normalizeBackgroundSelection: a missing stored value uses the defaults', () => {
  assert.deepEqual(normalizeBackgroundSelection(undefined), { id: '', time: 'auto' });
  assert.deepEqual(normalizeBackgroundSelection({}), { id: '', time: 'auto' });
  assert.deepEqual(normalizeBackgroundSelection({ id: 'cafe/stella', time: 'midnight' }), { id: 'cafe/stella', time: 'auto' });
  assert.deepEqual(normalizeBackgroundSelection({ id: 7, time: 'night' }), { id: '', time: 'night' });
  assert.deepEqual(BG_TIME_CHOICES, ['auto', 'day', 'evening', 'night']);
});

test('effectiveBackgroundKey: auto follows the work default, none is the sky, keys pass through', () => {
  const works = [{ id: 'cafe', name: '喫茶ステラ', default: 'cafe/beach' }, { id: 'onsen', name: '温泉街', default: null }];
  const at = (stored, work, list = LIST, workList = works) => effectiveBackgroundKey(stored, { list, works: workList, work });
  assert.equal(at('', 'cafe'), 'cafe/beach', 'the declared default');
  assert.equal(at('', 'cafe', LIST, WORKS), 'cafe/stella', 'no default: the first of the work');
  assert.equal(at('', 'cafe', LIST, [{ id: 'cafe', default: 'cafe/gone' }]), 'cafe/stella', 'a stale default: the first');
  assert.equal(at('', 'onsen'), 'onsen/hot');
  assert.equal(at('', 'riddle'), '', 'a work without a pack keeps the sky');
  assert.equal(at('', null), '', 'no character work keeps the sky');
  assert.equal(at('', 'cafe', null, null), '', 'no list yet');
  assert.equal(at('none', 'cafe'), '', 'none is the plain sky');
  assert.equal(at('onsen/hot', 'cafe'), 'onsen/hot', 'an explicit key wins over the work');
  assert.equal(at('cafe_hall', 'cafe'), 'cafe/beach', 'a bare id from before per-work packs is auto');
  assert.equal(at(undefined, 'cafe'), 'cafe/beach');
  assert.equal(at('cafe/gone', 'cafe'), 'cafe/beach', 'a deleted background follows the work default');
  assert.equal(at('lost/hall', 'onsen'), 'onsen/hot', 'a deleted pack follows the work default');
  assert.equal(at('lost/hall', null), '', 'with no character work it is the sky');
  assert.equal(at('cafe/gone', 'cafe', []), 'cafe/gone', 'before the list loads the key is kept');
});

test('a chat whose background was deleted shows its character default, on stage and as a thumbnail', async t => {
  const h = setupApp(t, { characterWork: 'cafe', settings: { advBackground: 'cafe/gone', advBgTime: 'day' } });
  await microtasks(); await flush(h.loads);
  assert.equal(h.shown()[0]?.src, '/bg/cafe/day.png', 'not the bare sky');
  assert.equal(h.app.backgroundUrl('cafe/gone', 'day', 'cafe'), '/bg/cafe/day.png');
});

test('background view: waits for decode, then crossfades between two buffers', async t => {
  const h = setupView(t);
  h.view.setList(LIST); h.view.setSelection({ id: 'cafe/stella', time: 'day' });
  assert.equal(h.loads.length, 1); assert.equal(h.shown().length, 0);
  await flush(h.loads);
  assert.equal(h.shown().length, 1); assert.equal(h.shown()[0].src, '/bg/cafe/day.png');
  assert.equal(h.sky().dataset.time, 'day'); assert.equal(h.layer.children.length, 3, 'one sky plus two image buffers');
  h.view.setSelection({ id: 'cafe/stella', time: 'evening' });
  assert.equal(h.loads.length, 2); assert.equal(h.loads[1].url, '/bg/cafe/evening.png');
  assert.equal(h.shown().length, 1, 'the previous artwork stays until the new one decodes');
  const incoming = h.loads[1].image;
  await flush(h.loads);
  assert.deepEqual(h.shown(), [incoming]); assert.equal(h.layer.children.at(-1), incoming, 'the incoming buffer paints on top');
  assert.equal(h.sky().dataset.time, 'evening'); assert.equal(h.clock.timers.size, 0, 'a fixed time never arms the auto re-check');
});

test('background view: looks a background up by its global key, not by id alone', async t => {
  const h = setupView(t);
  h.view.setList(LIST); h.view.setSelection({ id: 'beach', time: 'day' });
  await microtasks();
  assert.equal(h.loads.length, 0, 'a bare id is not a key and never matches');
  h.view.setSelection({ id: 'cafe/beach', time: 'night' }); await flush(h.loads);
  assert.equal(h.shown()[0].src, '/bg/beach/night.png');
});

test('background view: auto re-checks every 60s and swaps the variant after 16:00', async t => {
  const h = setupView(t, { hour: 15 });
  h.view.setList(LIST); h.view.setSelection({ id: 'cafe/stella', time: 'auto' });
  assert.equal(h.clock.timers.size, 1);
  await flush(h.loads); assert.equal(h.shown()[0].src, '/bg/cafe/day.png');
  h.clock.tick(59999); assert.equal(h.loads.length, 1, 'the variant is stable inside the same hour band');
  h.setHour(16); h.clock.tick(1);
  assert.equal(h.loads.length, 2); assert.equal(h.sky().dataset.time, 'evening');
  await flush(h.loads);
  assert.equal(h.shown()[0].src, '/bg/cafe/evening.png'); assert.equal(h.clock.timers.size, 1, 'the re-check arms itself again');
  h.view.destroy();
  assert.equal(h.clock.timers.size, 0); assert.equal(h.layer.children.length, 0, 'destroy removes every owned node');
});

test('background view: no selection, unknown key and empty list all keep the sky', async t => {
  const h = setupView(t);
  assert.equal(h.sky().dataset.time, 'day', 'the sky follows the clock from the first paint');
  h.view.setList(LIST);
  assert.equal(h.shown().length, 0); assert.equal(h.loads.length, 0);
  h.view.setSelection({ id: 'cafe/stella', time: 'night' }); await flush(h.loads);
  assert.equal(h.shown()[0].src, '/bg/cafe/night.png'); assert.equal(h.sky().dataset.time, 'night');
  h.view.setSelection({ id: 'cafe/unknown', time: 'night' });
  assert.equal(h.shown().length, 0, 'an unknown key drops back to the sky'); assert.equal(h.sky().dataset.time, 'night');
  h.view.setSelection({ id: 'cafe/stella', time: 'midnight' });
  assert.equal(h.loads.length, 2, 'an invalid time is treated as the auto default');
  await flush(h.loads); assert.equal(h.shown()[0].src, '/bg/cafe/day.png', 'auto is day at 10:00');
  h.view.setList([]);
  assert.equal(h.shown().length, 0); assert.equal(h.layer.querySelectorAll('.adv-bg-image').length, 2, 'the buffers stay for the next fade');
});

test('background view: a failed decode keeps the previous artwork', async t => {
  const h = setupView(t);
  h.view.setList(LIST); h.view.setSelection({ id: 'cafe/stella', time: 'day' }); await flush(h.loads);
  const first = h.shown()[0];
  h.view.setSelection({ id: 'cafe/beach', time: 'day' });
  assert.equal(h.loads.length, 2);
  await flush(h.loads, 'reject'); assert.deepEqual(h.shown(), [first]);
  h.view.setSelection({ id: '', time: 'day' }); assert.equal(h.shown().length, 0, 'an explicit sky choice still takes over');
});

test('background view: reverting to the shown background or time variant cancels a slow decode', async t => {
  const h = setupView(t);
  h.view.setList(LIST); h.view.setSelection({ id: 'cafe/stella', time: 'day' }); await flush(h.loads);
  const first = h.shown()[0];
  assert.equal(first.src, '/bg/cafe/day.png');
  for (const [detour, url] of [[{ id: 'cafe/beach', time: 'day' }, '/bg/beach/day.png'], [{ id: 'cafe/stella', time: 'night' }, '/bg/cafe/night.png']]) {
    const before = h.loads.length;
    h.view.setSelection(detour);
    assert.equal(h.loads.length, before + 1); assert.equal(h.loads.at(-1).url, url);
    h.view.setSelection({ id: 'cafe/stella', time: 'day' }); await flush(h.loads);
    assert.deepEqual(h.shown(), [first], `late decode of ${url} must not overwrite the reverted choice`);
    assert.equal(h.shown()[0].src, '/bg/cafe/day.png');
  }
});

test('background view: reverting to sky cancels a slow decode', async t => {
  const h = setupView(t);
  h.view.setList(LIST); assert.equal(h.shown().length, 0);
  h.view.setSelection({ id: 'cafe/stella', time: 'day' }); assert.equal(h.loads.length, 1);
  h.view.setSelection({ id: '', time: 'day' }); await flush(h.loads);
  assert.equal(h.shown().length, 0);
});

test('background view: prefers-reduced-motion shows artwork without a crossfade', async t => {
  const h = setupView(t, { reducedMotion: true });
  h.view.setList(LIST);
  for (const [reduced, time] of [[true, 'day'], [false, 'night'], [true, 'day']]) {
    h.reduced.matches = reduced; h.view.setSelection({ id: 'cafe/stella', time }); await flush(h.loads);
    assert.equal(h.shown()[0].classList.contains('is-instant'), reduced);
    if (reduced) assert.equal(h.shown()[0].classList.contains('is-visible'), true);
  }
});

test('background.css: cover fit, 400ms crossfade, sky gradient per time, no backdrop-filter', () => {
  const css = readFileSync(new URL('../frontend/src/adv/background.css', import.meta.url), 'utf8');
  assert.match(css, /object-fit:\s*cover/);
  assert.match(css, /transition:\s*opacity\s+400ms/);
  for (const time of ['day', 'evening', 'night']) assert.match(css, new RegExp(`\\.adv-bg-sky\\[data-time="${time}"\\][^{]*\\{[^}]*linear-gradient`));
  assert.match(css, /\.is-instant[^{]*\{[^}]*transition:\s*none/);
  assert.match(css, /@media \(prefers-reduced-motion: reduce\)/);
  assert.equal(/backdrop-filter\s*:/.test(css), false);
});

test('bg panel: a tile click previews at once and saves both settings', t => {
  const h = setupPanel(t); h.panel.open();
  assert.equal(h.panel.isOpen, true);
  assert.equal(h.container.querySelector('.adv-bg-overlay'), h.panel.element); assert.equal(h.panel.element.getAttribute('hidden'), null);
  const tiles = h.tiles(), pressed = () => h.tiles().map(tile => tile.getAttribute('aria-pressed'));
  assert.equal(tiles.length, LIST.length + 2); assert.ok(tiles.every(tile => tile.tagName === 'BUTTON'));
  assert.deepEqual(tiles.slice(0, 3).map(tile => [tile.dataset.background, h.nameOf(tile)]),
    [['', '自动（当前角色默认）'], ['none', '无（天空）'], ['cafe/stella', '咖啡店']]);
  assert.equal(tiles[0].getAttribute('aria-pressed'), 'true', 'an unset session is on 自动');
  tiles[2].click();
  assert.deepEqual(h.saves.at(-1), { advBackground: 'cafe/stella', advBgTime: 'auto' });
  assert.deepEqual(h.previews.at(-1), { id: 'cafe/stella', time: 'auto' });
  assert.deepEqual([2, 0, 3].map(i => tiles[i].getAttribute('aria-pressed')), ['true', 'false', 'false']);
  assert.equal(h.thumbOf(tiles[2]).src, '/bg/cafe/day.png', 'the thumb uses the live variant');
  const evening = h.times().find(button => button.dataset.time === 'evening');
  evening.click();
  assert.deepEqual(h.saves.at(-1), { advBackground: 'cafe/stella', advBgTime: 'evening' });
  assert.equal(evening.getAttribute('aria-pressed'), 'true');
  assert.equal(h.times().find(button => button.dataset.time === 'auto').getAttribute('aria-pressed'), 'false');
  assert.equal(h.thumbOf(h.tiles()[2]).src, '/bg/cafe/evening.png'); assert.equal(pressed()[2], 'true', 'the tile stays selected');
  const onsen = h.tiles()[4];
  assert.equal(onsen.dataset.background, 'onsen/hot'); assert.equal(h.thumbOf(onsen).src, '/bg/onsen/night.png', 'the only variant wins after fallback');
  onsen.click(); assert.deepEqual(h.saves.at(-1), { advBackground: 'onsen/hot', advBgTime: 'evening' });
  for (const [index, id] of [[1, 'none'], [0, '']]) {
    h.tiles()[index].click();
    assert.deepEqual(h.saves.at(-1), { advBackground: id, advBgTime: 'evening' });
    assert.equal(pressed()[index], 'true'); assert.equal(h.panel.selection.id, id);
  }
});

test('bg panel: labels, time choices and the stored key when it opens', t => {
  const h = setupPanel(t, { selection: { id: 'cafe/beach', time: 'night' } }); h.panel.open();
  assert.deepEqual(h.times().map(button => button.textContent), ['自动（跟随时间）', '白天', '傍晚', '夜晚']);
  assert.deepEqual(h.times().map(button => button.dataset.time), BG_TIME_CHOICES);
  assert.equal(h.times()[3].getAttribute('aria-pressed'), 'true'); assert.equal(h.tiles()[3].getAttribute('aria-pressed'), 'true');
  assert.equal(h.thumbOf(h.tiles()[3]).src, '/bg/beach/night.png');
  assert.equal(h.swatch(1).dataset.time, 'night'); assert.equal(h.swatch(0).dataset.time, 'night');
  assert.equal(h.panel.element.getAttribute('aria-label'), '舞台背景');
  assert.equal(h.panel.dialog.querySelector('.adv-bg-title').textContent, '背景');
  assert.equal(h.panel.dialog.querySelector('.adv-bg-close').getAttribute('aria-label'), '关闭背景设置');
  assert.equal(h.doc.activeElement, h.tiles()[3], 'focus starts on the selected tile');
});

test('bg panel: filters to the active work and 显示其他作品 reveals every work grouped', t => {
  const h = setupPanel(t, { characterWork: 'cafe' }); h.panel.open();
  assert.deepEqual(h.keys(), CAFE_KEYS);
  assert.equal(h.swatch(0).style.backgroundImage, 'url("/bg/cafe/day.png")', '自动 previews the work default');
  assert.equal(h.swatch(0).classList.contains('has-image'), true);
  assert.equal(h.swatch(1).style.backgroundImage ?? '', '', 'the sky has no image');
  assert.equal(h.groups().length, 0);
  const toggle = h.toggle();
  assert.equal(toggle.textContent, '显示其他作品'); assert.equal(toggle.getAttribute('aria-pressed'), 'false'); assert.equal(h.saves.length, 0);
  toggle.click();
  assert.equal(toggle.getAttribute('aria-pressed'), 'true'); assert.deepEqual(h.keys(), ALL_KEYS);
  assert.deepEqual(h.groups(), ['喫茶ステラ', '温泉街']); assert.equal(h.saves.length, 0, 'revealing other works never saves');
});

test('bg panel: a character with no work, or a work without a pack, lists every background', t => {
  const h = setupPanel(t); h.panel.open();
  assert.deepEqual(h.keys(), ALL_KEYS); assert.deepEqual(h.groups(), ['喫茶ステラ', '温泉街']);
  assert.equal(h.toggle().hidden, true, 'nothing else to reveal');
  assert.equal(h.swatch(0).classList.contains('has-image'), false, '自动 without a character work is the sky');
  const riddle = setupPanel(t, { characterWork: 'riddle' }); riddle.panel.open();
  assert.deepEqual(riddle.keys(), ALL_KEYS); assert.equal(riddle.toggle().hidden, true);
});

test('bg panel: a stored background of another work opens with every work shown', t => {
  const h = setupPanel(t, { characterWork: 'cafe', selection: { id: 'onsen/hot', time: 'auto' } }); h.panel.open();
  assert.equal(h.toggle().getAttribute('aria-pressed'), 'true'); assert.equal(h.toggle().hidden, false);
  assert.equal(h.tiles().find(tile => tile.dataset.background === 'onsen/hot').getAttribute('aria-pressed'), 'true');
});

test('bg panel: a stored background the list no longer has marks 自动, as the stage shows it', async t => {
  const h = setupPanel(t, { characterWork: 'cafe', selection: { id: 'onsen/gone', time: 'night' } }); h.panel.open();
  assert.deepEqual(h.keys(), CAFE_KEYS, 'opens on the character work, not every work');
  assert.deepEqual(h.tiles().map(tile => tile.getAttribute('aria-pressed')), ['true', 'false', 'false', 'false']);
  assert.equal(h.doc.activeElement, h.tiles()[0], 'focus starts on 自动');
  assert.equal(h.times()[3].getAttribute('aria-pressed'), 'true', 'the stored time is kept');
  const app = setupApp(t, { characterWork: 'cafe', settings: { advBackground: 'cafe/gone', advBgTime: 'day' } });
  await microtasks(); await flush(app.loads);
  app.app.action('background');
  assert.equal(app.tiles().find(tile => tile.getAttribute('aria-pressed') === 'true')?.dataset.background, '');
  assert.equal(app.shown()[0]?.src, '/bg/cafe/day.png');
});

test('bg panel: one work in the list never shows group headings', t => {
  const h = setupPanel(t, { list: [LIST[0]], works: [{ id: 'cafe', name: '喫茶ステラ' }] }); h.panel.open();
  assert.deepEqual(h.keys(), ['', 'none', 'cafe/stella']); assert.equal(h.groups().length, 0);
});

test('bg panel: reopening resets 显示其他作品 to the character work', t => {
  const h = setupPanel(t, { characterWork: 'cafe' }); h.panel.open();
  h.toggle().click(); assert.equal(h.tiles().length, LIST.length + 2);
  h.panel.close(); h.panel.open();
  assert.equal(h.toggle().getAttribute('aria-pressed'), 'false'); assert.deepEqual(h.keys(), CAFE_KEYS);
});

test('bg panel: Esc, the close button and the backdrop all end the panel', t => {
  const h = setupPanel(t); h.panel.open();
  h.panel.dialog.dispatchEvent({ type: 'keydown', key: 'Escape' });
  assert.equal(h.panel.isOpen, false); assert.equal(h.panel.element.getAttribute('hidden'), ''); assert.deepEqual(h.opens, ['open', 'close']);
  h.panel.open(); h.panel.dialog.querySelector('.adv-bg-close').click(); assert.equal(h.panel.isOpen, false);
  h.panel.open(); h.panel.element.querySelector('.adv-bg-backdrop').click(); assert.equal(h.panel.isOpen, false);
  assert.equal(h.saves.length, 0, 'closing without choosing saves nothing');
});

test('bg panel: Tab and Shift+Tab trap focus across buttons when querySelectorAll returns a DOM NodeList', t => {
  class FakeNodeList {
    constructor(elements) { this.elements = elements; this.length = elements.length; elements.forEach((el, i) => { this[i] = el; }); }
    item(index) { return this.elements[index] ?? null; }
    forEach(cb, thisArg) { this.elements.forEach(cb, thisArg); }
    [Symbol.iterator]() { return this.elements[Symbol.iterator](); }
  }
  const h = setupPanel(t), doc = h.doc, dialog = h.panel.dialog, origQSA = dialog.querySelectorAll;
  dialog.querySelectorAll = function(selector) { return new FakeNodeList(origQSA.call(this, selector)); };
  h.panel.open();
  const focusable = () => [...dialog.querySelectorAll('button')].filter(node => !node.disabled && node.tabIndex >= 0);
  const press = (key, shiftKey = false) => {
    const e = { type: 'keydown', key, shiftKey, preventDefault() { this.defaultPrevented = true; }, stopPropagation() { this.stopped = true; } };
    dialog.dispatchEvent(e); return e.defaultPrevented ?? false;
  };
  const buttons = focusable();
  assert.ok(buttons.length >= 2);
  const first = buttons[0], last = buttons.at(-1), middle = buttons[1];
  // Focus at an edge, or outside the dialog, wraps; anything else is left to the browser.
  for (const [from, shift, to] of [[last, false, first], [first, true, last], [doc.body, false, first], [doc.body, true, last]]) {
    if (from === doc.body) doc.activeElement = doc.body; else { from.focus(); assert.equal(doc.activeElement, from); }
    assert.equal(press('Tab', shift), true); assert.equal(doc.activeElement, to);
  }
  middle.focus();
  assert.equal(press('Tab'), false); assert.equal(doc.activeElement, middle);
  assert.equal(press('Tab', true), false);
  first.focus(); assert.equal(press('Tab'), false);
  last.focus(); assert.equal(press('Tab', true), false);
  first.disabled = true; last.tabIndex = -1;
  const now = focusable(), newFirst = now[0], newLast = now.at(-1);
  assert.notEqual(newFirst, first, 'a disabled button is excluded'); assert.notEqual(newLast, last, 'tabIndex=-1 is excluded');
  newLast.focus(); assert.equal(press('Tab'), true); assert.equal(doc.activeElement, newFirst);
  newFirst.focus(); assert.equal(press('Tab', true), true); assert.equal(doc.activeElement, newLast);
  first.disabled = false; last.tabIndex = 0;
  assert.equal(press('ArrowDown'), false);
});

test('bg panel: an empty or failed list still offers 自动 and the sky', t => {
  const h = setupPanel(t, { list: [] }); h.panel.open();
  assert.deepEqual(h.keys(), ['', 'none']);
  h.tiles()[1].click(); assert.deepEqual(h.saves.at(-1), { advBackground: 'none', advBgTime: 'auto' });
});

test('bg panel: destroy drops its listeners and its node', t => {
  const h = setupPanel(t); h.panel.open();
  const tiles = h.tiles();
  h.panel.destroy();
  assert.equal(h.container.querySelector('.adv-bg-overlay'), null); assert.equal(h.panel.isOpen, false);
  assert.ok(tiles.every(tile => tile.onclick === null));
  for (const node of [h.panel.element, ...h.panel.element.querySelectorAll('button')]) {
    assert.ok([...node.listeners.values()].every(set => set.size === 0), `${node.className} leaked listeners`);
  }
});

test('bg panel releases thumbnail images on close and rebuilds them on reopen', t => {
  const h = setupPanel(t, { characterWork: 'cafe' }); h.panel.open();
  const thumbs = () => h.panel.dialog.querySelectorAll('.adv-bg-thumb');
  const opened = thumbs(), autoSwatch = h.swatch(0);
  assert.ok(opened.length > 0 && opened.every(img => Boolean(img.src))); assert.ok(autoSwatch.style.backgroundImage.includes('url('));
  h.panel.close();
  assert.equal(thumbs().length, 0); assert.ok(opened.every(img => !img.src), 'detached thumbs drop src on close');
  assert.equal(autoSwatch.style.backgroundImage, '');
  h.panel.open();
  assert.equal(thumbs().length, opened.length); assert.ok(thumbs().every(img => Boolean(img.src)));
});

test('adv wiring: quick menu 背景 opens the panel and paints the picked artwork', async t => {
  const h = setupApp(t); await microtasks();
  assert.equal(h.calls.fetches, 1, 'the list is requested once when ADV mode opens');
  const expected = resolveVariant(LIST[0], timeOfDay(new Date()));
  const button = h.app.stage.quickmenu.querySelector('.adv-qm-btn-background');
  assert.equal(button.querySelector('.adv-qm-text').textContent, '背景'); assert.equal(button.dataset.action, 'background');
  assert.equal(h.shown().length, 0, 'no selection means the gradient sky');
  button.click();
  assert.equal(h.app.bgPanel.isOpen, true); assert.equal(h.app.stage.textbox.inert, true, 'the panel suspends the dialogue layer');
  assert.equal(h.tiles().length, LIST.length + 2);
  h.tiles()[2].click(); await flush(h.loads);
  assert.deepEqual(h.saves.at(-1), { advBackground: 'cafe/stella', advBgTime: 'auto' });
  assert.equal(h.shown().length, 1); assert.equal(h.shown()[0].src, expected.url); assert.equal(h.sky().dataset.time, expected.time);
  let advances = 0;
  const realAdvance = h.app.player.advance;
  h.app.player.advance = (...args) => { advances++; return realAdvance(...args); };
  h.app.stage.stage.dispatchEvent({ type: 'click', button: 0, target: h.app.stage.background });
  h.app.stage.stage.dispatchEvent({ type: 'keydown', key: 'Enter' });
  assert.deepEqual([advances, h.controller.sent.length], [0, 0], 'stage gestures stay dead while the panel is open');
  h.app.player.advance = realAdvance;
  h.app.stage.stage.dispatchEvent({ type: 'keydown', key: 'Escape' });
  assert.equal(h.app.bgPanel.isOpen, false); assert.equal(h.app.stage.textbox.inert, false);
  button.click();
  assert.equal(h.calls.fetches, 1, 'a later open reuses the cached list');
  assert.equal(h.tiles().length, LIST.length + 2); assert.equal(h.app.bgPanel.isOpen, true);
});

test('adv wiring: the 背景 panel reopens on the saved choice and a time keeps it', async t => {
  const h = setupApp(t); await microtasks();
  const button = h.app.stage.quickmenu.querySelector('.adv-qm-btn-background');
  button.click(); h.tiles()[2].click();
  assert.deepEqual(h.saves.at(-1), { advBackground: 'cafe/stella', advBgTime: 'auto' });
  h.app.stage.stage.dispatchEvent({ type: 'keydown', key: 'Escape' });
  // No session notification arrives between saving and reopening, as in main.js.
  button.click();
  assert.equal(h.tiles()[2].getAttribute('aria-pressed'), 'true'); assert.equal(h.tiles()[0].getAttribute('aria-pressed'), 'false');
  h.app.bgPanel.dialog.querySelectorAll('.adv-bg-time').find(node => node.dataset.time === 'night').click();
  assert.deepEqual(h.saves.at(-1), { advBackground: 'cafe/stella', advBgTime: 'night' });
});

test('adv wiring: the 背景 panel follows the active character work', async t => {
  const h = setupApp(t, { characterWork: 'cafe' }); await microtasks();
  h.app.action('background');
  assert.deepEqual(h.tiles().map(tile => tile.dataset.background), CAFE_KEYS);
  h.app.bgPanel.dialog.querySelector('.adv-bg-show-others').click();
  assert.equal(h.tiles().length, LIST.length + 2);
});

test('adv wiring: an unset background shows the work default once the list arrives', async t => {
  const works = [{ ...WORKS[0], default: 'cafe/beach' }, WORKS[1]];
  const h = setupApp(t, { characterWork: 'cafe', fetchBackgrounds: async () => ({ works, backgrounds: LIST }) });
  await microtasks(); await flush(h.loads);
  const beachNow = resolveVariant(LIST[1], timeOfDay(new Date())).url;
  assert.equal(h.shown().length, 1); assert.equal(h.shown()[0].src, beachNow);
  assert.equal(h.saves.length, 0, 'auto never writes a background into the session');
  assert.equal(h.app.backgroundUrl('', 'night', 'cafe'), '/bg/beach/night.png', 'title thumbnails resolve auto too');
  assert.equal(h.app.backgroundUrl('none', 'night', 'cafe'), '');
  assert.equal(h.app.backgroundUrl('onsen/hot', 'night', 'cafe'), '/bg/onsen/night.png');
  h.app.action('background');
  const tiles = h.tiles();
  assert.equal(tiles[0].getAttribute('aria-pressed'), 'true', '自动 is the stored choice');
  tiles[1].click();
  assert.deepEqual(h.saves.at(-1), { advBackground: 'none', advBgTime: 'auto' }); assert.equal(h.shown().length, 0);
  tiles[0].click(); await flush(h.loads);
  assert.equal(h.shown()[0].src, beachNow, '自动 brings the default back');
});

test('adv wiring: a character from a work the list lacks reloads the backgrounds', async t => {
  let character = { id: 'a', name: '甲', work: 'cafe' }, data = { works: [WORKS[0]], backgrounds: LIST.slice(0, 2) };
  const h = setupApp(t, { getCharacter: () => character, fetchBackgrounds: async () => data });
  await microtasks();
  character = { id: 'b', name: '乙', work: 'cafe' }; h.notify(); await microtasks();
  assert.equal(h.calls.fetches, 1, 'a listed work keeps the list');
  data = { works: WORKS, backgrounds: LIST };
  character = { id: 'c', name: '丙', work: 'onsen' }; h.notify(); await microtasks(); await flush(h.loads);
  assert.equal(h.calls.fetches, 2); assert.equal(h.shown().at(-1).src, '/bg/onsen/night.png');
});

test('adv wiring: a failed background fetch leaves the sky and still offers the panel', async t => {
  const h = setupApp(t, { fetchBackgrounds: async () => { throw new Error('无法连接本机服务。'); } });
  await microtasks();
  assert.equal(h.calls.fetches, 1); assert.equal(h.sky().dataset.time, timeOfDay(new Date())); assert.equal(h.shown().length, 0);
  h.app.action('background');
  assert.equal(h.app.bgPanel.isOpen, true); assert.equal(h.tiles().length, 2);
  h.tiles()[1].click();
  assert.deepEqual(h.saves.at(-1), { advBackground: 'none', advBgTime: 'auto' }); assert.equal(h.shown().length, 0);
});

test('adv wiring: switching sessions closes the panel and re-applies per session', async t => {
  const h = setupApp(t); await microtasks();
  h.app.action('background'); h.tiles()[2].click(); await flush(h.loads);
  assert.equal(h.shown().length, 1);
  h.app.action('settings');
  assert.equal(h.app.bgPanel.isOpen, false, 'settings takes the overlay slot'); assert.equal(h.app.configPanel.isOpen, true);
  h.app.action('background'); h.switchSession(1);
  assert.equal(h.app.bgPanel.isOpen, false, 'a session change ends the panel');
  assert.equal(h.shown().length, 0); assert.equal(h.sky().dataset.time, timeOfDay(new Date()));
  h.app.action('background');
  assert.equal(h.tiles()[2].getAttribute('aria-pressed'), 'false');
  h.app.bgPanel.close(); h.app.unmount();
  assert.equal(h.dom.root.children.length, 0, 'unmount removes the background layer');
  assert.equal(h.doc.body.querySelector('.adv-bg-overlay'), null);
});

test('adv wiring: a failed background after a session switch hides the previous session artwork', async t => {
  const h = setupApp(t, { settings: { advBackground: 'cafe/stella', advBgTime: 'day' } });
  await microtasks(); await flush(h.loads);
  assert.equal(h.shown()[0].src, '/bg/cafe/day.png');
  h.sessions[1].settings = { ...h.sessions[1].settings, advBackground: 'cafe/beach' };
  h.switchSession(1);
  assert.equal(h.loads.at(-1).url, '/bg/beach/day.png');
  await flush(h.loads, 'reject'); assert.equal(h.shown().length, 0);
});

// r67: background URLs are signed for ~12 h and must be read again once they expire.
function expiringApp(t, settings = {}) {
  const issuedAt = 1_800_000_000_000, clock = { wall: issuedAt }, exp = Math.floor(issuedAt / 1000) + 12 * 3600;
  let round = 0, gate = null;
  const signed = (until, r) => LIST.map(item => ({ ...item,
    variants: Object.fromEntries(Object.entries(item.variants).map(([time, url]) => [time, `${url}?exp=${until}&sig=r${r}`])) }));
  const h = setupApp(t, { settings, wallNow: () => clock.wall,
    fetchBackgrounds: async () => { if (gate) await gate; return { works: WORKS, backgrounds: signed(exp + round * 12 * 3600, ++round) }; } });
  const holdFetch = () => { let r; gate = new Promise(f => { r = f; }); return () => { gate = null; r(); }; };
  const visible = state => { h.doc.visibilityState = state; h.doc.dispatchEvent({ type: 'visibilitychange' }); };
  return { h, clock, expiresAtMs: exp * 1000, holdFetch, visible };
}
const HALF_DAY = 12 * 3600 * 1000;

test('adv wiring: expiring background URLs are read again before the panel opens', async t => {
  const { h, clock, expiresAtMs } = expiringApp(t); await microtasks();
  h.app.action('background'); assert.equal(h.calls.fetches, 1, 'fresh URLs are not read again');
  h.app.bgPanel.close();
  clock.wall = expiresAtMs - 30_000; // the laptop slept for 12 hours
  h.app.action('background'); assert.equal(h.calls.fetches, 2);
  await microtasks();
  assert.equal(h.app.bgPanel.isOpen, true);
  const thumbs = h.app.bgPanel.dialog.querySelectorAll('.adv-bg-thumb');
  assert.ok(thumbs.length > 0);
  for (const thumb of thumbs) assert.match(thumb.src, /sig=r2$/);
  h.app.bgPanel.close(); h.app.action('background');
  assert.equal(h.calls.fetches, 2, 'renewed URLs are good for another 12 hours');
});

test('adv wiring: a background that fails to load after expiry is read again and shown', async t => {
  const { h, clock, expiresAtMs, visible } = expiringApp(t, { advBackground: 'cafe/stella', advBgTime: 'day' });
  await microtasks(); await flush(h.loads);
  assert.match(h.shown()[0].src, /cafe\/day\.png\?.*sig=r1$/);
  h.app.action('background');
  const pick = (sel, val) => h.app.bgPanel.dialog.querySelectorAll(sel).find(n => n.dataset.background === val || n.dataset.time === val).click();
  pick('.adv-bg-tile', 'cafe/beach'); await flush(h.loads, 'reject');
  assert.equal(h.calls.fetches, 1, 'before expiry a failed image does not reload');
  clock.wall = expiresAtMs + 1000;
  pick('.adv-bg-time', 'night'); await flush(h.loads, 'reject');
  assert.equal(h.calls.fetches, 2);
  await microtasks(); await flush(h.loads);
  assert.match(h.shown()[0].src, /beach\/night\.png\?.*sig=r2$/);
  for (const thumb of h.app.bgPanel.dialog.querySelectorAll('.adv-bg-thumb')) assert.match(thumb.src, /sig=r2$/);
  h.app.bgPanel.close();
  clock.wall += HALF_DAY; visible('visible');
  await microtasks(); await flush(h.loads);
  assert.match(h.shown()[0].src, /beach\/night\.png\?.*sig=r3$/);
});

test('adv wiring: returning home reads expiring background URLs again', async t => {
  const { h, clock, expiresAtMs } = expiringApp(t); await microtasks();
  h.app.prepareHome(); assert.equal(h.calls.fetches, 1);
  clock.wall = expiresAtMs; h.app.prepareHome(); await microtasks();
  assert.equal(h.calls.fetches, 2); assert.match(h.app.backgroundUrl('cafe/stella', 'day'), /sig=r2$/);
  clock.wall += HALF_DAY; h.app.backgroundUrl('cafe/stella', 'day');
  assert.equal(h.calls.fetches, 3, 'reading a thumbnail URL renews expired URLs');
  await microtasks(); assert.match(h.app.backgroundUrl('cafe/stella', 'day'), /sig=r3$/);
});

test('adv wiring: the page becoming visible again reads expiring background URLs again', async t => {
  const { h, clock, expiresAtMs, visible } = expiringApp(t); await microtasks();
  visible('visible'); assert.equal(h.calls.fetches, 1);
  clock.wall = expiresAtMs;
  visible('hidden'); assert.equal(h.calls.fetches, 1, 'a hidden page waits');
  visible('visible'); await microtasks(); assert.equal(h.calls.fetches, 2);
});

test('adv wiring: leaving during background renewal cancels opening the panel', async t => {
  const { h, clock, expiresAtMs, holdFetch } = expiringApp(t); await microtasks();
  clock.wall = expiresAtMs;
  let release = holdFetch();
  h.app.action('background'); h.app.prepareHome(); release(); await microtasks();
  assert.equal(h.app.bgPanel.isOpen, false);
  clock.wall += HALF_DAY;
  release = holdFetch();
  h.app.action('background'); h.app.action('settings'); release(); await microtasks();
  assert.deepEqual([h.app.bgPanel.isOpen, h.app.configPanel.isOpen], [false, true]);
});
