// Around the stage: hands-free talk, speaking first, photos, volume, drafts, full screen and the home page list.
import assert from 'node:assert/strict';
import test from 'node:test';
import { createTitleActions, homeExcerpt } from '../frontend/src/adv/actions.js';
import { createDraftStore } from '../frontend/src/adv/draft_store.js';
import { createFullScreenButton } from '../frontend/src/adv/full_screen.js';
import { createScreenAwake, HOLD_MS } from '../frontend/src/adv/screen_awake.js';
import { createHandsFree, getHandsFree, setHandsFree, SILENCE_NOTICE } from '../frontend/src/adv/hands_free.js';
import { createKeyboardFit } from '../frontend/src/adv/keyboard_fit.js';
import { createPicturePick } from '../frontend/src/adv/picture_pick.js';
import { coverCrop, paintGradients, takeStagePhoto } from '../frontend/src/adv/stage_photo.js';
import { saveMoment } from '../frontend/src/adv/save_slots.js';
import { createTabTitle } from '../frontend/src/adv/tab_title.js';
import { createThinkingTip } from '../frontend/src/adv/thinking_tip.js';
import { createVoiceVolume } from '../frontend/src/adv/voice_volume.js';
import { GREETING } from '../frontend/src/store.js';
import { Element, fakeClock, fakeDocument, microtasks } from './helpers/adv_dom.mjs';
import { conversationHarness } from './helpers/js_a_cases.mjs';
import { setupStage } from './helpers/stage.mjs';

const MINUTE = 60000, HOUR = 60 * MINUTE;
const listen = (el, type, fn) => el.addEventListener(type, fn);
function memory() {
  const map = new Map();
  return { map, getItem: key => map.get(key) ?? null, setItem: (key, value) => map.set(key, String(value)),
    removeItem: key => map.delete(key) };
}
function globals(t, values) {
  const before = Object.fromEntries(Object.keys(values).map(key => [key, globalThis[key]]));
  Object.assign(globalThis, values);
  t.after(() => Object.assign(globalThis, before));
}

function talk({ on = true } = {}) {
  const clock = fakeClock(), input = fakeDocument().createElement('textarea');
  const world = { listening: true, busy: false, away: false, opened: 0, notices: [],
    session: { id: 's1', messages: [] } };
  const player = { state: 'input', auto: false, turned: 0, setAuto(value) { this.auto = value; this.turned += 1; } };
  const mic = createHandsFree({
    clock, player, input, isOn: () => on, getSession: () => world.session, notice: text => world.notices.push(text),
    isListening: () => world.listening, mayListen: () => !world.busy, isAway: () => world.away,
    listen: () => { world.opened += 1; world.listening = true; return true; },
  });
  mic.pressed(true);
  return { clock, input, world, player, mic };
}

test('hands-free: the reply turns its own pages, and the microphone opens again once the voice has ended', () => {
  const { clock, world, player } = talk();
  for (let turn = 1; turn <= 3; turn += 1) {
    Object.assign(world, { listening: false, busy: true });
    player.state = 'waiting_line'; clock.tick(250);
    assert.equal(player.auto, true);
    player.auto = false; clock.tick(1000);
    assert.equal(player.turned, turn, 'AUTO turned off by hand stays off');
    player.state = 'input'; clock.tick(250);
    assert.equal(world.opened, turn - 1, 'the last line is still being spoken');
    world.busy = false; clock.tick(250);
    assert.equal(world.opened, turn);
  }
});

test('hands-free ends when the player types, taps, leaves, stays silent or something goes wrong', t => {
  const silent = talk();
  for (const shown of [true, true, true, false, false]) {
    assert.equal(silent.mic.trouble('no-speech'), shown, 'no error is shown between the rounds');
    silent.world.listening = false; silent.clock.tick(250);
  }
  assert.deepEqual([silent.world.opened, silent.world.notices], [2, [SILENCE_NOTICE]]);
  for (const end of [
    ({ input }) => input.dispatchEvent({ type: 'input' }),
    ({ mic }) => mic.pressed(false),
    ({ mic, input }) => { input.value = '今天好累'; mic.pressed(false); },
    ({ world, clock }) => { world.away = true; clock.tick(250); world.away = false; },
    ({ world }) => { world.session = { id: 's2', messages: [] }; },
    ({ world }) => { world.session.messages.push({ role: 'user', failed: {} }); },
    ({ mic }) => assert.equal(mic.trouble('not-allowed'), false),
    ({ mic }) => mic.destroy(),
    null,
  ]) {
    const h = talk({ on: Boolean(end) });
    end?.(h); h.world.listening = false; h.clock.tick(5000);
    assert.equal(h.world.opened, 0, String(end));
  }
  globals(t, { localStorage: memory() });
  assert.deepEqual([getHandsFree(), setHandsFree(true), getHandsFree()], [false, undefined, true], 'off unless chosen');
});

test('安静久了主动开口: once after the quiet time or hours away, only at an empty box, then she waits', t => {
  let recording = false;
  const chat = [{ role: 'user', content: '早' }, { role: 'assistant', content: '早安' }];
  const h = setupStage(t, { settings: { advIdleOpening: '2' }, messages: [chat],
    deps: { isMicActive: () => recording } });
  const { messages, settings } = h.sessions[0];
  const quiet = () => { h.clock.tick(2 * MINUTE); return h.controller.sent.length; };
  h.app.textbox.setDraft('写到一半'); quiet(); h.app.textbox.setDraft('');
  recording = true; quiet(); recording = false;
  h.stage.classList.add('is-home'); quiet(); h.stage.classList.remove('is-home');
  h.app.action('log'); quiet(); h.app.action('close_overlay');
  h.doc.visibilityState = 'hidden'; quiet(); h.doc.visibilityState = 'visible';
  h.clock.tick(MINUTE); h.doc.dispatchEvent({ type: 'pointerdown' }); h.clock.tick(MINUTE);
  assert.deepEqual(h.controller.sent, [], 'touching the page starts the wait over');
  quiet();
  messages.push({ role: 'user', content: '……' }, { role: 'assistant', content: '在想什么？' });
  quiet(); quiet();
  assert.deepEqual(h.controller.sent, ['……'], 'a page left open must not go on asking the model');
  messages.push(...chat);
  assert.equal(quiet(), 2);
  settings.advIdleOpening = 'off'; h.app.update();
  assert.equal(quiet(), 2);
  for (const [setting, role, hours, hello] of [
    ['2', 'assistant', 5, 1], ['2', 'assistant', 3, 0], ['2', 'user', 9, 0], ['off', 'assistant', 9, 0],
  ]) {
    const ts = Date.now() - hours * HOUR, last = [{ role: 'user', content: '……', ts }, { role, content: '在吗？', ts }];
    const back = setupStage(t, { settings: { advIdleOpening: setting }, messages: [last] });
    back.clock.tick(4999);
    assert.deepEqual(back.controller.sent, []);
    back.clock.tick(10 * MINUTE);
    assert.equal(back.controller.sent.length, hello, 'a hello that could not be sent is not tried over and over');
  }
});

const NAME = `${'a'.repeat(32)}.jpg`;

test('a pasted photo is stored first and comes off with a tap; errors or a changed chat leave nothing', async t => {
  globals(t, { document: fakeDocument() });
  let changes = 0, broken = false;
  const notices = [], uploads = [], handlers = {};
  const pick = createPicturePick({ isOpen: () => true, isAway: () => false,
    onNotice: message => notices.push(message), onChange: () => { changes += 1; },
    shrink: async () => { if (broken) throw new Error('decode'); return { type: 'image/jpeg' }; },
    listen: (target, type, run) => { handlers[`${target.type}:${type}`] = run; },
    request: (url, options) => new Promise((resolve, reject) => uploads.push({ url, options, resolve, reject })) });
  const paste = async (files, text = '') => {
    const taken = pick.paste({ clipboardData: { files, getData: () => text }, preventDefault() {} });
    await microtasks(); return Boolean(taken);
  };
  const photo = { type: 'image/png' }, state = () => [pick.name, pick.loading, changes];
  assert.deepEqual([await paste([photo], '一段文字'), await paste([{ type: 'application/pdf' }])], [false, false]);
  assert.equal(await paste([photo]), true);
  assert.deepEqual([pick.loading, uploads[0].url], [true, '/api/chat/pictures']);
  uploads[0].resolve({ name: NAME }); await microtasks();
  assert.deepEqual([state(), pick.button.title], [[NAME, false, 1], '去掉这张照片']);
  handlers['button:click']({ stopPropagation() {} });
  assert.equal(pick.name, '');
  await paste([photo]); uploads[1].reject(new Error('磁盘满了')); await microtasks();
  broken = true; await paste([photo]); broken = false;
  assert.equal(notices[0], '磁盘满了');
  assert.match(notices[1], /打不开/);
  const before = changes;
  await paste([photo]); pick.clear();
  uploads[2].resolve({ name: NAME }); await microtasks();
  assert.deepEqual(state(), ['', false, before]);
});

test('a file dropped anywhere never takes the page away from the chat', async t => {
  globals(t, { document: fakeDocument() });
  const photo = { type: 'image/png' };
  const at = where => {
    const h = { notices: [], uploads: 0 }, handlers = {};
    createPicturePick({ isOpen: () => where === 'open', isAway: () => where === 'away', onChange() {},
      onNotice: message => h.notices.push(message), shrink: async file => file,
      listen: (target, type, run) => { if (target === document) handlers[type] = run; },
      request: async () => { h.uploads += 1; return { name: NAME }; } });
    h.drop = async (event = {}) => {
      let kept = false;
      const dragged = { target: null, dataTransfer: { types: ['Files'], files: [photo] },
        preventDefault() { kept = true; }, ...event };
      handlers.dragover(dragged);
      handlers.drop(dragged);
      await microtasks();
      return [kept, h.uploads, h.notices.length];
    };
    return h;
  };
  const open = at('open'), busy = at('busy');
  assert.deepEqual(await open.drop(), [true, 1, 0]);
  for (const other of [{ dataTransfer: { types: ['text/plain'], files: [] } }, { target: { closest: () => ({}) } }]) {
    assert.deepEqual(await open.drop(other), [false, 1, 0], 'text, and a field that takes files itself');
  }
  assert.deepEqual([await busy.drop(), busy.notices], [[true, 0, 1], ['轮到你说话时，再把照片拖进来']]);
  assert.deepEqual(await at('away').drop(), [true, 0, 0]);
});

test('the photo goes with the message and a retry, but not again once the model turned it down', async () => {
  const h = conversationHarness(), last = () => h.session.messages.at(-1);
  h.conversation.send('看', undefined, { picture: NAME }); await h.stream.requests[0].onEnd('');
  h.conversation.retry(last()); await h.stream.requests[1].onEnd('');
  last().failed = { error: '看不了图', code: 'PICTURE_UNSUPPORTED' };
  h.conversation.edit(last(), '看');
  assert.deepEqual(h.stream.requests.map(sent => JSON.parse(sent.options.body).picture), [NAME, NAME, undefined]);
  h.conversation.stop();
});

test('the photo sent stands on the stage until it is tapped; with an access token it is fetched once', async t => {
  let token = null;
  const asked = [];
  t.mock.method(URL, 'createObjectURL', () => 'blob:1');
  globals(t, { window: { sessionStorage: { getItem: () => token } }, fetch: async url => {
    asked.push(url);
    return { ok: !url.includes('gone'), blob: async () => 'jpeg' };
  } });
  const h = setupStage(t), card = () => h.q('.adv-stage-picture')?.children[0].src;
  const show = async picture => {
    h.start(picture, { picture });
    await microtasks();
    return card();
  };
  assert.equal(await show(NAME), `/audio/pictures/${NAME}`);
  token = 'token'; // An <img> cannot send it.
  assert.deepEqual([await show(NAME), await show(NAME), asked], ['blob:1', 'blob:1', [`/audio/pictures/${NAME}`]]);
  h.q('.adv-stage-picture').click();
  const tapped = card(); await show(NAME); h.switchSession(1);
  assert.deepEqual([tapped, card()], [undefined, undefined], 'nor does it come along to another chat');
  assert.equal(await show('gone.jpg'), undefined, 'no broken picture is left on the stage');
});

test('each character keeps its own voice volume; the sample plays the last line but never cuts into the chat', () => {
  const audio = { status: 'ready', chunks: [{ audio_url: '/a.wav' }] };
  const messages = [{ role: 'assistant', id: 'm', lines: [{ index: 3, zh: '你好。', ja: 'こ', audio }] }];
  const storage = memory(), played = [], voice = { volumes: [], isPlaying: false, stops: 0,
    async playLine(index, chunks, { volume }) { this.isPlaying = played.push([index, volume]) > 0; },
    stopLine() { this.stops++; this.isPlaying = false; }, setVolume(value) { this.volumes.push(value); } };
  let id = 1;
  const getSession = () => ({ messages }), getCharacter = () => ({ id });
  const open = () => createVoiceVolume({ voice, storage, getCharacter, getSession });
  const volume = open();
  volume.set(150);
  assert.deepEqual([open().get(), voice.getVolume(), voice.volumes], [150, 1.5, [1.5]]);
  id = 2;
  assert.equal(voice.getVolume(), 1);
  id = 1; volume.sample(60); volume.sample(180);
  assert.deepEqual([played, voice.stops, volume.get()], [[[3, 0.6], [3, 1.8]], 1, 150]);
  volume.stopSample(); voice.isPlaying = true;
  assert.equal(volume.sample(60), false);
  volume.stopSample();
  assert.equal(voice.stops, 2, 'a chat line is not stopped with the sample');
});

test('unsent text comes back after a reload for every chat, not once sent, and blocked storage does no harm', () => {
  const sessionStorage = memory(); let leave, text = '写了一半';
  const open = (page = { sessionStorage }) => createDraftStore({ page, current: () => ['b', text],
    listen: (_, type, fn) => { leave = fn; } });
  open().set('a', '另一个聊天'); leave();
  assert.deepEqual([...open()], [['a', '另一个聊天'], ['b', '写了一半']]);
  text = ''; open().clear(); leave();
  open({ get sessionStorage() { throw new Error('denied'); } });
  assert.doesNotThrow(leave);
  assert.equal(sessionStorage.map.size, 0);
});

test('the browser tab says who answered while the player is elsewhere', () => {
  const page = Object.assign(fakeDocument(), { title: 'Gal2Voice', visibilityState: 'visible', focused: true });
  page.hasFocus = () => page.focused;
  const win = fakeDocument(), events = {}, controller = { on(type, fn) { events[type] = fn; } };
  createTabTitle({ doc: page, win, controller, getCharacter: () => ({ name: '菲莉' }) });
  const titles = [
    () => events.line({}), () => { page.visibilityState = 'hidden'; events.line({}); },
    () => { page.visibilityState = 'visible'; page.dispatchEvent({ type: 'visibilitychange' }); },
    () => { page.focused = false; events.error({}); }, () => win.dispatchEvent({ type: 'focus' }),
  ].map(step => { step(); return page.title; });
  assert.deepEqual(titles, ['Gal2Voice', '● 菲莉 回复了', 'Gal2Voice', '● 回复没有完成', 'Gal2Voice']);
});

test('a long think is pointed out once, with what to change', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const doc = fakeDocument(), root = doc.body.appendChild(doc.createElement('div'));
  root.id = 'toastRoot';
  globals(t, { document: doc, localStorage: memory() });
  const tip = createThinkingTip(() => {});
  for (const llm_thinking_ms of [null, 4900, 12400, 9000]) tip({ llm_thinking_ms });
  createThinkingTip(() => {})({ llm_thinking_ms: 9000, reasoning_effort: 'none' }); // The page was loaded again.
  assert.match(root.children.map(el => el.dataset.msg).join('\n'),
    /^.*思考了 12 秒.*「思考强度」设为「关闭」.*\n.*换一个不思考的模型.*$/);
});

test('the full screen button follows the browser, and is not there where the browser has none', async () => {
  const doc = Object.assign(fakeDocument(), { fullscreenEnabled: true, fullscreenElement: null }), keys = [];
  const keyboard = { lock: async list => keys.push(...list), unlock: () => keys.splice(0) };
  doc.defaultView = { navigator: { keyboard } };
  const change = element => { doc.fullscreenElement = element; doc.dispatchEvent({ type: 'fullscreenchange' }); };
  doc.documentElement = { async requestFullscreen() { change(this); } };
  doc.exitFullscreen = async () => change(null);
  const [button, icon] = [{}, { icon: true }].map(options => createFullScreenButton(doc, listen, options));
  const click = async () => { button.click(); await microtasks(); return [button.textContent, icon.title, ...keys]; };
  assert.deepEqual(await click(), ['退出全屏', '退出全屏', 'Escape'], 'Esc still closes panels first');
  assert.deepEqual(await click(), ['全屏', '全屏']);
  await click(); change(null);
  assert.equal(icon.title, '全屏', 'left with the key of the browser');
  assert.equal(createFullScreenButton(fakeDocument(), listen), null);
});

test('on a phone the stage takes the part above the keyboard, and the whole screen after', t => {
  const view = Object.assign(new Element('view'), { height: 844, offsetTop: 0 }), field = {};
  const [shell, stage] = [new Element('div'), new Element('div')];
  const doc = { documentElement: { clientHeight: 844 }, activeElement: field };
  const root = { ownerDocument: doc, closest: selector => (selector === '.adv-shell' ? shell : stage) };
  const show = (height, { portrait = true, scale = 1, offsetTop = 0 } = {}) => {
    globalThis.window.matchMedia = () => ({ matches: portrait });
    Object.assign(view, { height, scale, offsetTop }).dispatchEvent({ type: 'resize' });
    return [shell.style.top, shell.style.height, stage.style.height, stage.style['--stage-vh']].join(' ').trim();
  };
  globals(t, { window: { visualViewport: view } });
  createKeyboardFit({ field, root, listen });
  assert.deepEqual([show(780), show(400, { scale: 2 }), show(300, { portrait: false })], ['', '', ''],
    'browser bars, pinch zoom and a phone on its side');
  assert.equal(show(500, { offsetTop: 40 }), '40px 500px 500px 5px');
  doc.activeElement = {};
  assert.equal(show(500), '0px 500px 500px 5px', 'nothing jumps under the finger that taps a button');
  assert.deepEqual([show(844), show(500)], ['', ''], 'closed, and opened for another field');
});

test('the home page lists chats newest first with the last words said, and continues the latest one', () => {
  const line = { zh: '电车已经开走了。', ja: '電車、行っちゃったね。' };
  const messages = [
    { role: 'user', content: 'u1' }, { role: 'assistant', id: 'a1', ts: 100, lines: [line, { zh: '……', ja: '……' }] },
    { role: 'user', content: 'u2' }, { role: 'assistant', id: 'a2', content: '  ', lines: [{ zh: ' ', ja: '' }] },
  ];
  assert.deepEqual(homeExcerpt(messages), { ...line, user: 'u1', messageId: 'a1', ts: 100, line });
  const only = message => homeExcerpt([{ role: 'assistant', ...message }]);
  assert.deepEqual([only({ content: GREETING, noVoice: true }).zh, only({ content: '旧', japanese: '古' }).ja],
    ['', '古'], 'the how-to text is not her words');
  const settings = { voiceProfileId: 'p1', advBackground: 'bg1', advBgTime: 'night' };
  const sessions = [{ id: 's1', title: '', updatedAt: 100, settings, messages },
    { id: 's2', title: '第二个', updatedAt: 200, settings: {}, lastLine: '服务器上的话', messages: [] }];
  const alice = { id: 'p1', name: 'Alice', work: 'W' };
  const actions = createTitleActions({ getSessions: () => sessions, startNew: options => options ?? 'new',
    getProfiles: () => [{ ...alice, is_builtin: true }], loadSession: id => id,
    getBackgroundUrl: (...parts) => parts.join(':'), isBehindServer: id => id === 's2' });
  assert.deepEqual(actions.listSessions().map(s => [s.id, s.title, s.characterName, s.lastLine, s.excerpt.zh,
    s.background, s.hasUserMessages]), [['s2', '第二个', '', '服务器上的话', '服务器上的话', '::', false],
    ['s1', '新对话', 'Alice', line.zh, line.zh, 'bg1:night:W', true]]);
  assert.deepEqual(actions.listCharacters(), [{ ...alice, isBuiltin: true, textOnly: true }]);
  assert.deepEqual([actions.continueLatest(), actions.startNewWith({ ...settings, extra: 1 })], ['s2', settings]);
  sessions.length = 0;
  assert.equal(actions.continueLatest(), 'new');
});

test('a stage photo is cut and shaded as the browser shows the stage', () => {
  assert.deepEqual(coverCrop({ naturalWidth: 2000, naturalHeight: 1000 }, { width: 500, height: 500 }), [500, 0, 1000, 1000]);
  const drawn = [], gradient = kind => (...at) => ({ addColorStop: (...stop) => drawn.push([kind, at.map(Math.round), ...stop]) });
  paintGradients({ createLinearGradient: gradient('line'), createRadialGradient: gradient('circle'), fillRect() {} },
    'radial-gradient(circle at 75% 20%, rgba(1, 2, 3, 0.5) 0px, rgba(1, 2, 3, 0) 34%), linear-gradient(rgb(4, 5, 6), rgb(7, 8, 9))',
    { x: 0, y: 10, width: 400, height: 500 });
  assert.deepEqual(drawn, [
    ['line', [0, 10, 0, 510], 0, 'rgb(4, 5, 6)'], ['line', [0, 10, 0, 510], 1, 'rgb(7, 8, 9)'],
    ['circle', [300, 110, 0, 300, 110, 500], 0, 'rgba(1, 2, 3, 0.5)'], ['circle', [300, 110, 0, 300, 110, 500], 0.34, 'rgba(1, 2, 3, 0)'],
  ]);
});

test('a stage photo is saved under the line said, shared on an iPhone, and a failure is told', async () => {
  const doc = fakeDocument(), stage = doc.body.appendChild(doc.createElement('div')), toasts = [], shared = [], saved = [], kept = [];
  for (const [name, text] of [['adv-speech-view', ''], ['adv-name-text', '菲莉'], ['adv-primary-text', '「早上好？」']]) {
    Object.assign(stage.appendChild(doc.createElement('div')), { className: name, textContent: text });
  }
  const view = { navigator: { userAgent: 'Windows' }, setTimeout() {}, File: class { constructor(parts, name) { this.name = name; } },
    URL: { createObjectURL: () => 'blob:1', revokeObjectURL() {} } };
  doc.defaultView = view;
  const create = doc.createElement.bind(doc);
  doc.createElement = tag => { const el = create(tag); if (tag === 'a') el.click = () => saved.push(el.download); return el; };
  const take = (blob = {}) => takeStagePhoto(stage, { onToast: text => toasts.push(text), draw: () => ({ toBlob: (done, type) => done(blob && { type }) }),
    keep: async photo => { kept.push(photo.type); throw new Error('no room'); } });
  await take();
  view.navigator = { userAgent: 'iPhone', canShare: () => true, share: async ({ files }) => { shared.push(files[0].name); } };
  await take();
  view.navigator.share = async () => { throw Object.assign(new Error(), { name: 'AbortError' }); };
  await take(); await take(null);
  assert.deepEqual([saved, shared], [['菲莉 早上好？.png'], ['菲莉 早上好？.png']]);
  assert.deepEqual(kept, Array(3).fill('image/jpeg'), 'the album gets a copy, and its failure stops nothing');
  assert.deepEqual(toasts, ['这一幕已存成图片', '这一幕没有存成图片，请再试一次'], 'closing the share sheet is no failure');
});

test('每次给我选项 asks after each finished reply only when it is on and the reply brought no choices of its own', async t => {
  const asked = [];
  globals(t, { fetch: async url => { if (String(url).includes('/reply-ideas')) asked.push(url); return new Response('{"ideas":["好啊","不要"]}', { headers: { 'Content-Type': 'application/json' } }); } });
  for (const [on, meta, requests] of [[false, {}, 0], [true, {}, 1], [true, { choices: ['去', '不去'] }, 0], [true, { truncated: true }, 0]]) {
    asked.length = 0;
    const h = setupStage(t, { settings: { advOfferIdeas: on } });
    h.reply(1); h.done(meta); await microtasks();
    assert.equal(asked.length, requests, JSON.stringify([on, meta]));
  }
});

test('「存档」 on the stage stores the chat once per press, and not while a reply is being written', async () => {
  const sent = [], toasts = [];
  let answer = async () => ({ id: 1 });
  const press = (busy = false) => saveMoment({ stage: null, session: { id: 's' }, busy, onToast: text => toasts.push(text.slice(0, 4)),
    request: (url, { body }) => { sent.push(JSON.parse(body).session_id); return answer(); } });
  await Promise.all([press(), press()]); await press(true);
  answer = async () => { throw new Error('满了'); };
  await press();
  assert.deepEqual([sent, toasts], [['s', 's'], ['存好了，', '角色还在', '没有存好']]);
});

test('the screen stays on while the talk goes on, and may sleep once nothing happens', async () => {
  const timers = [], held = [];
  const clock = { setTimeout: (run, ms) => { timers.push({ run, ms }); return timers.length - 1; }, clearTimeout: id => { timers[id].run = null; } };
  const wakeLock = { request: async () => { const lock = { released: false, release: async () => { lock.released = true; } }; held.push(lock); return lock; } };
  const screen = createScreenAwake({ clock, wakeLock });
  await screen.hold();
  await screen.hold();
  assert.deepEqual([held.length, timers.filter(timer => timer.run).map(timer => timer.ms)], [1, [HOLD_MS]]);
  held[0].released = true; // the browser let go while the page was hidden
  await screen.hold();
  assert.deepEqual([held.length, held[1].released], [2, false]);
  timers.at(-1).run();
  assert.equal(held[1].released, true);
  const late = screen.hold();
  screen.release();
  await late;
  assert.equal(held[2].released, true, 'left while the browser was still deciding');
  await createScreenAwake({ clock, wakeLock: undefined }).hold();
});
