// 「体验 30 秒演示」: plays without a server, says so when the voice is blocked, and never touches the real chats.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { startOfflineDemo } from '../frontend/src/adv/demo_runner.js';
import { createAppDemoLauncher, createShioriChatStarter } from '../frontend/src/adv/shiori_chat.js';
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
    onChatWithShiori: () => events.push('chat'), onImportCharacter: () => events.push('import'),
    onExit: () => events.push('exit'),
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
  const h = await demo(t), hidden = selector => h.root.querySelector(selector)?.classList.contains('is-hidden') ?? true;
  const ended = () => !hidden('.adv-demo-end');
  assert.deepEqual([h.unlocked, ended()], [1, false], 'the sound is unlocked inside the click');
  assert.deepEqual(['background', 'config', 'home'].map(h.button), [undefined, undefined, undefined]);
  await h.run();
  assert.deepEqual(h.played, SCRIPT.lines.map((_, index) => [index, false]));
  assert.deepEqual([ended(), hidden('.adv-player-input-wrap')], [true, true]);
  const buttons = h.end().querySelectorAll('button');
  assert.deepEqual(buttons.map(b => b.textContent), ['和栞继续聊天', '再看一遍', '导入我的角色', '返回首页']);
  buttons[1].click(); await microtasks();
  h.button('log').click(); await microtasks();
  assert.deepEqual([ended(), h.log()], [false, 1], 'a second run does not double the log');
  h.root.querySelector('.adv-log-fav').click();
  assert.equal(h.root.querySelector('[data-log-filter="global"]'), null);
  h.root.querySelector('.adv-log-close-btn').click();
  assert.deepEqual([h.fetched, h.writes], [['/static/demo/script.json'], []]);
  await h.run();
  h.end().querySelectorAll('button')[2].click();
  assert.deepEqual([h.events, h.left()], [['import'], [true, 0, true]]);
});

test('from the home page: the real stage is locked, no request is sent, and leaving gives it back', async t => {
  const asked = [], count = { left: 0, silenced: 0 };
  let home;
  const h = setupMain(t, { callbacks: { showTitle: actions => { home = actions; },
    stopCurrentVoice: () => { count.silenced++; },
    fetch: async url => { asked.push(url); return Response.json(url.startsWith('/static/demo') ? SCRIPT : {}); } } });
  h.app.returnHome(); await microtasks();
  asked.length = count.silenced = 0;
  h.audio.playLine = () => new Promise(() => {});
  const handle = home.startDemo({ onExit: () => { count.left++; } });
  assert.equal(home.startDemo(), handle, 'a double click starts it once');
  await handle.ready;
  assert.deepEqual([h.dom.advRoot.inert, asked, count], [true, ['/static/demo/script.json'], { left: 0, silenced: 1 }]);
  handle.exit();
  assert.deepEqual([h.dom.advRoot.inert, count.left], [false, 1]);
  const again = home.startDemo();
  assert.notEqual(again, handle, 'it can be watched again');
  again.exit();
});

test('without sound the subtitles go on and the player is told once', async t => {
  const h = await demo(t, { voice: async () => 'blocked' });
  h.audio.onError(new Error('浏览器尚未允许')); h.audio.onError(new Error('again'));
  await h.run();
  assert.deepEqual([h.events.length, h.end().classList.contains('is-hidden')], [1, false]);
  assert.match(h.events[0], /浏览器尚未允许自动播放演示语音/);
  h.end().querySelectorAll('button')[0].click();
  assert.deepEqual([h.events[1], h.left()], ['chat', [true, 0, true]]);
});

test('the player can read back, replay, skip and leave; Esc ends the log or the hidden window first', async t => {
  const h = await demo(t, { auto: false });
  const esc = () => h.doc.dispatchEvent({ type: 'keydown', key: 'Escape' });
  const press = async action => { h.button(action).click(); await microtasks(); };
  h.clock.tick(3000);
  h.root.querySelector('.adv-stage').dispatchEvent({ type: 'keydown', key: 'F9' }); await microtasks();
  assert.deepEqual(h.played.map(([index]) => index), [0, 0]);
  await press('log');
  assert.equal(h.log(), 1, 'later lines are not given away');
  esc(); await press('hide'); esc();
  assert.deepEqual([h.log(), h.handle.adv.player.hidden, h.events], [0, false, []]);
  await press('skip'); h.clock.tick(3000); await microtasks();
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

test('和栞继续聊天 asks for a chat model first, and starts the chat as soon as one works', async t => {
  globalThis.document = fakeDocument();
  t.after(() => { delete globalThis.document; });
  const log = [], names = () => log.splice(0).map(([name]) => name);
  const note = name => (...args) => { log.push([name, ...args]); };
  let state = 'error', profiles = [], demo;
  const chat = createShioriChatStarter({ getModelStatus: () => ({ state }), haveProvidersLoaded: () => true,
    getVoiceProfiles: () => profiles, startNew: note('new'), openModelSettings: note('models'),
    fetchVoiceProfiles: async () => { profiles = [{ id: 7, package_id: 'builtin_shiori' }]; },
    closeSettings: note('close'), showToast: note('toast') });
  createAppDemoLauncher({ startOfflineDemo: options => { demo = options; }, chatWithShiori: chat,
    openSessionSettings: note('import'), getActiveDemo: () => null, setActiveDemo() {}, getAdvRoot: () => null,
    getOrCreateDemoRoot: () => null })({ onEnterChat: note('enter') });
  demo.onImportCharacter(); demo.onChatWithShiori(); await microtasks();
  assert.deepEqual(names(), ['import', 'models', 'toast']);
  state = 'ok'; await chat.resume();
  assert.deepEqual(log.at(-1), ['new', { voiceProfileId: 7, advBackground: '', advBgTime: 'auto' }]);
  assert.deepEqual(names(), ['close', 'enter', 'new']);
  state = 'error'; await chat(); chat.cancel(); names();
  state = 'ok'; await chat.resume();
  assert.deepEqual(names(), [], 'settings left without a model: saving one later opens no chat');
});
