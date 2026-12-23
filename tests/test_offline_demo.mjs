// 「体验 30 秒演示」: plays without a server, says so when the voice is blocked, and never touches the real chats.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { startOfflineDemo } from '../frontend/src/adv/demo_runner.js';
import { setup as setupMain } from './helpers/adv_main.mjs';
import { fakeClock, fakeDocument, Element, microtasks } from './helpers/adv_dom.mjs';

const SCRIPT = JSON.parse(readFileSync(new URL('../frontend/public/demo/script.json', import.meta.url), 'utf8'));

const starts = async opts => { opts.onStart(); return 'ended'; };

async function demo(t, { voice = starts, auto = true, status = 200, leave = false } = {}) {
  const doc = fakeDocument(), clock = fakeClock();
  const before = { document: globalThis.document, localStorage: globalThis.localStorage };
  globalThis.document = doc;
  const writes = [], fetched = [], events = [], played = [];
  globalThis.localStorage = { getItem: () => null, setItem: (...entry) => writes.push(entry), removeItem: () => {} };
  const [root, trigger] = ['div', 'button'].map(tag => doc.body.appendChild(doc.createElement(tag)));
  const realOnError = () => {};
  const audio = { onError: realOnError, supportsStartNotification: true, stopped: 0, unlocked: 0,
    ensureContext() { this.unlocked++; }, stopLine() { this.stopped++; },
    playLine(index, chunks, opts) { played.push([index, opts.cacheResult]); return voice(opts); } };
  class Image extends Element { constructor() { super('img', doc); } decode() { return Promise.resolve(); } }
  const handle = startOfflineDemo({ root, audio, documentObj: doc, clock, auto, triggerElement: trigger,
    ImageClass: Image, raf: () => 1, cancelRaf() {}, viewport: doc.createElement('div'),
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
    fetchImpl: async url => { fetched.push(url); return Response.json(structuredClone(SCRIPT), { status }); },
    onImportCharacter: () => events.push('import'), onExit: () => events.push('exit'),
    onError: message => events.push(message) });
  t.after(() => { handle.stop(); Object.assign(globalThis, before); });
  const unlocked = audio.unlocked;
  if (leave) handle.stop();
  await handle.ready; await microtasks();
  const button = action => root.querySelectorAll('button').find(item => item.dataset.action === action);
  const run = async () => {
    for (const _ of SCRIPT.lines) { clock.tick(6000); await microtasks(); }
  };
  return { doc, clock, root, trigger, audio, unlocked, writes, fetched, events, played, handle, button, run,
    end: () => root.querySelector('.adv-demo-end'), log: () => root.querySelectorAll('.adv-log-entry').length,
    left: () => [root.hidden, root.children.length, audio.onError === realOnError] };
}
test('the demo plays every line by itself, can be seen again, and leaves server and storage alone', async t => {
  const h = await demo(t);
  assert.equal(h.unlocked, 1, 'the sound is unlocked inside the click');
  assert.equal(h.end()?.classList.contains('is-hidden') ?? true, true);
  await h.run();
  assert.deepEqual(h.played, SCRIPT.lines.map((_, index) => [index, false]));
  assert.equal(h.end().classList.contains('is-hidden'), false);
  assert.equal(h.root.querySelector('.adv-player-input-wrap').classList.contains('is-hidden'), true);
  const buttons = h.end().querySelectorAll('button');
  assert.deepEqual(buttons.map(b => b.textContent), ['和栞继续聊天', '再看一遍', '导入我的角色', '返回首页']);
  buttons[1].click(); await microtasks();
  assert.equal(h.end().classList.contains('is-hidden'), true);
  h.button('log').click(); await microtasks();
  assert.equal(h.log(), 1, 'a second run does not double the log');
  h.root.querySelector('.adv-log-fav').click();
  h.root.querySelector('.adv-log-close-btn').click();
  assert.equal(h.root.querySelector('[data-log-filter="global"]'), null);
  assert.deepEqual([h.fetched, h.writes], [['/static/demo/script.json'], []]);
  await h.run();
  h.end().querySelectorAll('button')[2].click();
  assert.deepEqual([h.events, h.left()], [['import'], [true, 0, true]]);
});

test('from the home page: the real stage is locked, no request is sent, and leaving gives it back', async t => {
  const script = structuredClone(SCRIPT), asked = [];
  let home, left = 0;
  const ask = async url => { asked.push(url); return Response.json(url.startsWith('/static/demo') ? script : {}); };
  const h = setupMain(t, { callbacks: { showTitle: actions => { home = actions; }, fetch: ask } });
  h.app.returnHome(); await microtasks();
  asked.length = 0;
  h.audio.playLine = () => new Promise(() => {});
  const handle = home.startDemo({ onExit: () => { left++; } });
  assert.equal(home.startDemo(), handle, 'a double click starts it once');
  await handle.ready;
  assert.deepEqual([h.dom.advRoot.inert, asked], [true, ['/static/demo/script.json']]);
  handle.exit();
  assert.deepEqual([h.dom.advRoot.inert, left], [false, 1]);
});

test('without sound the subtitles go on and the player is told once', async t => {
  const h = await demo(t, { voice: async () => 'blocked' });
  h.audio.onError(new Error('浏览器尚未允许')); h.audio.onError(new Error('again'));
  assert.equal(h.events.length, 1);
  assert.match(h.events[0], /浏览器尚未允许自动播放演示语音/);
  await h.run();
  assert.equal(h.end().classList.contains('is-hidden'), false);
});

test('the player can read back, replay, skip and leave; Esc ends the log or the hidden window first', async t => {
  const h = await demo(t, { auto: false });
  const esc = () => h.doc.dispatchEvent({ type: 'keydown', key: 'Escape' });
  h.clock.tick(3000);
  h.root.querySelector('.adv-stage').dispatchEvent({ type: 'keydown', key: 'F9' }); await microtasks();
  assert.deepEqual(h.played.map(([index]) => index), [0, 0]);
  h.button('log').click(); await microtasks();
  assert.equal(h.log(), 1, 'later lines are not given away');
  esc();
  assert.equal(h.log(), 0);
  h.button('hide').click(); esc();
  assert.deepEqual([h.handle.adv.player.hidden, h.events], [false, []]);
  h.button('skip').click(); h.clock.tick(3000); await microtasks();
  assert.equal(h.end().classList.contains('is-hidden'), false);
  esc();
  assert.deepEqual([h.events, h.left(), h.doc.activeElement], [['exit'], [true, 0, true], h.trigger]);
  const again = await demo(t);
  again.button('demo_exit').click();
  assert.deepEqual([again.events, again.left()], [['exit'], [true, 0, true]]);
});

test('a demo that cannot be loaded says so and leaves; one left while loading says nothing', async t => {
  const broken = await demo(t, { status: 404 });
  assert.deepEqual([broken.events, broken.left()], [['离线体验素材加载失败，请刷新页面后重试。', 'exit'], [true, 0, true]]);
  const left = await demo(t, { leave: true });
  assert.deepEqual([left.events, left.left()], [[], [true, 0, true]]);
});
