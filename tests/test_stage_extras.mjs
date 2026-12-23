// Around the stage: hands-free talk, speaking first, photos, volume, drafts, full screen and the home page list.
import assert from 'node:assert/strict';
import test from 'node:test';
import { createTitleActions, homeExcerpt } from '../frontend/src/adv/actions.js';
import { createDraftStore } from '../frontend/src/adv/draft_store.js';
import { createFullScreenButton } from '../frontend/src/adv/full_screen.js';
import { createHandsFree, getHandsFree, setHandsFree, SILENCE_NOTICE } from '../frontend/src/adv/hands_free.js';
import { createIdleOpening } from '../frontend/src/adv/idle_opening.js';
import { createKeyboardFit } from '../frontend/src/adv/keyboard_fit.js';
import { createPicturePick, showStoredPicture } from '../frontend/src/adv/picture_pick.js';
import { createTabTitle } from '../frontend/src/adv/tab_title.js';
import { createThinkingTip } from '../frontend/src/adv/thinking_tip.js';
import { createVoiceVolume } from '../frontend/src/adv/voice_volume.js';
import { GREETING } from '../frontend/src/store.js';
import { Element, fakeClock, fakeDocument, microtasks } from './helpers/adv_dom.mjs';
import { conversationHarness } from './helpers/js_a_cases.mjs';
import { setupStage } from './helpers/stage.mjs';

const MINUTE = 60000, HOUR = 60 * MINUTE;
const listen = (el, type, fn) => el.addEventListener(type, fn);
function memory(entries = []) {
  const map = new Map(entries);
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
  const session = { id: 's1', messages: [] };
  const world = { listening: true, busy: false, away: false, opened: 0, notices: [], session };
  const player = { state: 'input', auto: false, turned: 0, setAuto(value) { this.auto = value; this.turned += 1; } };
  const mic = createHandsFree({
    clock, player, input, isOn: () => on, getSession: () => world.session, notice: text => world.notices.push(text),
    isListening: () => world.listening, mayListen: () => !world.busy, isAway: () => world.away,
    listen: () => { world.opened += 1; world.listening = true; return true; },
  });
  const say = () => {
    Object.assign(world, { listening: false, busy: true });
    player.state = 'waiting_line';
    clock.tick(250);
  };
  mic.pressed(true);
  return { clock, input, world, player, mic, say };
}

test('hands-free: the reply turns its own pages, and the microphone opens again once the voice has ended', () => {
  const { clock, world, player, say } = talk();
  for (let turn = 1; turn <= 3; turn += 1) {
    say();
    assert.equal(player.auto, true);
    player.auto = false; clock.tick(1000);
    assert.equal(player.turned, turn, 'AUTO turned off by hand stays off');
    player.state = 'input'; clock.tick(250);
    assert.equal(world.opened, turn - 1, 'the last line is still being spoken');
    world.busy = false; clock.tick(250);
    assert.equal(world.opened, turn);
  }
});

test('hands-free: silence is waited out three times, and then the microphone stays closed', () => {
  const { clock, world, mic } = talk();
  for (let round = 0; round < 6; round += 1) {
    if (round < 3) assert.equal(mic.trouble('no-speech'), true, 'no error is shown between the rounds');
    world.listening = false; clock.tick(250);
  }
  assert.deepEqual([world.opened, world.notices, mic.trouble('no-speech')], [2, [SILENCE_NOTICE], false]);
});

test('hands-free ends when the player types, taps, leaves or something goes wrong, and is off unless chosen', t => {
  for (const end of [
    ({ input }) => input.dispatchEvent({ type: 'input' }),
    ({ mic }) => mic.pressed(false),
    ({ world, clock }) => { world.away = true; clock.tick(250); world.away = false; },
    ({ world }) => { world.session = { id: 's2', messages: [] }; },
    ({ world }) => { world.session.messages.push({ role: 'user', failed: {} }); },
    ({ mic }) => assert.equal(mic.trouble('not-allowed'), false),
    ({ mic }) => mic.destroy(),
  ]) {
    const h = talk();
    end(h); h.world.listening = false; h.clock.tick(5000);
    assert.equal(h.world.opened, 0, String(end));
  }
  const off = talk({ on: false }), dictated = talk();
  dictated.input.value = '今天好累'; dictated.mic.pressed(false);
  for (const h of [off, dictated]) {
    h.world.listening = false; h.clock.tick(1000);
    assert.equal(h.world.opened, 0, 'words waiting in the box are left alone');
  }
  globals(t, { localStorage: memory() });
  assert.equal(getHandsFree(), false);
  setHandsFree(true);
  assert.equal(getHandsFree(), true);
});

test('安静久了主动开口: only at an empty input box, not while typing, recording, reading the log or at home', t => {
  let recording = false;
  const h = setupStage(t, { settings: { advIdleOpening: '2' }, deps: { isMicActive: () => recording },
    messages: [[{ id: 'm', role: 'assistant', content: '早安' }]] });
  const quiet = () => h.clock.tick(2 * MINUTE);
  h.app.textbox.setDraft('写到一半'); quiet(); h.app.textbox.setDraft('');
  recording = true; quiet(); recording = false;
  h.stage.classList.add('is-home'); quiet(); h.stage.classList.remove('is-home');
  h.app.action('log'); quiet();
  assert.deepEqual(h.controller.sent, []);
  h.app.action('close_overlay'); quiet();
  assert.deepEqual(h.controller.sent, ['……']);
});

test('speaking first happens once after the quiet time or hours away, then waits for the player', () => {
  const quiet = (setting, messages) => {
    const doc = fakeDocument(), clock = fakeClock(), said = [];
    const speak = text => {
      said.push(text);
      messages.push({ role: 'user', content: text }, { role: 'assistant', content: '在想什么？' });
    };
    const idle = createIdleOpening({ doc, clock, speak, now: clock.now,
      isReady: () => true, getMessages: () => messages });
    idle.configure(setting);
    return { doc, clock, said, messages, idle, touch: () => doc.dispatchEvent({ type: 'pointerdown' }) };
  };
  const chat = [{ role: 'user', content: '早' }, { role: 'assistant', content: '早安' }];
  const h = quiet('2', [...chat]);
  h.clock.tick(MINUTE); h.touch(); h.clock.tick(MINUTE);
  assert.deepEqual(h.said, [], 'touching the page starts the wait over');
  h.clock.tick(HOUR);
  assert.deepEqual(h.said, ['……'], 'a page left open must not go on asking the model');
  h.messages.push(...chat);
  h.doc.visibilityState = 'hidden'; h.clock.tick(HOUR);
  assert.equal(h.said.length, 1);
  h.doc.visibilityState = 'visible'; h.clock.tick(2 * MINUTE);
  assert.equal(h.said.length, 2);
  h.messages.push(...chat); h.idle.configure('off'); h.clock.tick(HOUR);
  assert.equal(h.said.length, 2);
  for (const [setting, role, hours, hello] of [
    ['2', 'assistant', 5, 1], ['2', 'assistant', 3, 0], ['2', 'user', 9, 0], ['off', 'assistant', 9, 0],
  ]) {
    const ts = -hours * HOUR, last = [{ role: 'user', content: '……', ts }, { role, content: '在吗？', ts }];
    const back = quiet(setting, [...last]);
    back.touch(); back.clock.tick(4999);
    assert.deepEqual(back.said, []);
    back.clock.tick(1);
    back.messages.splice(0, Infinity, ...last); back.clock.tick(10 * MINUTE);
    assert.equal(back.said.length, hello, 'a hello that could not be sent is not tried over and over');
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

test('the photo goes with the message, a retry and an edit, but not once the model turned it down', async () => {
  const h = conversationHarness(), sent = i => JSON.parse(h.stream.requests[i].options.body).picture;
  const last = () => h.session.messages.at(-1);
  h.conversation.send('看', undefined, { picture: NAME }); await h.stream.requests[0].onEnd('');
  h.conversation.retry(last()); await h.stream.requests[1].onEnd('');
  h.conversation.edit(last(), '看这张'); await h.stream.requests[2].onEnd('');
  last().failed = { error: '看不了图', code: 'PICTURE_UNSUPPORTED' };
  h.conversation.edit(last(), '看');
  assert.deepEqual([0, 1, 2, 3].map(sent), [NAME, NAME, NAME, undefined]);
  h.conversation.stop();
});

test('with an access token a stored photo is fetched once, since an <img> cannot send the token', async t => {
  const asked = [], create = URL.createObjectURL, doc = fakeDocument();
  URL.createObjectURL = () => 'blob:1';
  t.after(() => { URL.createObjectURL = create; });
  globals(t, { window: { sessionStorage: { getItem: () => 'token' } },
    fetch: async url => {
      asked.push(url);
      return new Response('jpeg', { status: url.includes('gone') ? 404 : 200 });
    } });
  const show = async name => {
    const image = doc.createElement('img'), link = doc.createElement('a');
    let gone = false;
    showStoredPicture(image, name, { link, onGone: () => { gone = true; } });
    await new Promise(resolve => { setTimeout(resolve, 5); });
    return [image.src, link.href, gone];
  };
  assert.deepEqual(await show(NAME), ['blob:1', 'blob:1', false]);
  await show(NAME);
  assert.deepEqual(asked, [`/audio/pictures/${NAME}`]);
  assert.equal((await show('gone.jpg'))[2], true);
});

test('each character keeps its own voice volume; the sample plays the last line but never cuts into the chat', () => {
  const audio = { status: 'ready', chunks: [{ audio_url: '/a.wav' }] };
  const messages = [{ role: 'assistant', id: 'm', lines: [{ index: 3, zh: '你好。', ja: 'こ', audio }] }];
  const storage = memory(), voice = { played: [], volumes: [], isPlaying: false, stops: 0,
    async playLine(index, chunks, { volume }) {
      this.played.push([index, volume]);
      this.isPlaying = true;
    },
    stopLine() { this.stops++; this.isPlaying = false; }, setVolume(value) { this.volumes.push(value); } };
  let id = 1;
  const open = (saved = storage) => createVoiceVolume({ voice, storage: saved,
    getCharacter: () => ({ id }), getSession: () => ({ messages }) });
  const volume = open();
  volume.set(150);
  assert.deepEqual([volume.get(), voice.getVolume(), voice.volumes], [150, 1.5, [1.5]]);
  id = 2;
  assert.equal(voice.getVolume(), 1);
  id = 1;
  assert.equal(open().get(), 150);
  assert.deepEqual([volume.sample(60), volume.sample(180), voice.played, voice.stops, volume.get()],
    [true, true, [[3, 0.6], [3, 1.8]], 1, 150]);
  volume.stopSample(); voice.isPlaying = true;
  assert.equal(volume.sample(60), false);
  volume.stopSample();
  assert.equal(voice.stops, 2, 'a chat line is not stopped with the sample');
  volume.set(100);
  const [[key, kept]] = storage.map, read = saved => open(memory([[key, saved]])).get();
  assert.equal(kept, '{}');
  assert.deepEqual(['not json', '{"1":9999}', '{"1":"loud"}'].map(read), [100, 200, 100]);
});

test('unsent text comes back after a reload for every chat, not once sent, and blocked storage does no harm', () => {
  const sessionStorage = memory(); let leave, text = '写了一半';
  const open = (page = { sessionStorage }) => createDraftStore({ page, current: () => ['b', text],
    listen: (_, type, fn) => { leave = fn; } });
  open().set('a', '另一个聊天'); leave();
  assert.deepEqual([...open()], [['a', '另一个聊天'], ['b', '写了一半']]);
  text = '';
  open().clear(); leave();
  assert.equal(sessionStorage.map.size, 0);
  sessionStorage.setItem('g2v_adv_drafts', '{oops');
  assert.equal(open().size, 0);
  open({ get sessionStorage() { throw new Error('denied'); } });
  assert.doesNotThrow(leave);
});

test('the browser tab says who answered while the player is elsewhere', () => {
  const page = Object.assign(fakeDocument(), { title: 'Gal2Voice', visibilityState: 'visible', focused: true });
  page.hasFocus = () => page.focused;
  const win = fakeDocument(), events = {}, controller = { on(type, fn) { events[type] = fn; } };
  createTabTitle({ doc: page, win, controller, getCharacter: () => ({ name: '菲莉' }) });
  events.line({});
  assert.equal(page.title, 'Gal2Voice');
  page.visibilityState = 'hidden'; events.line({});
  assert.equal(page.title, '● 菲莉 回复了');
  page.visibilityState = 'visible'; page.dispatchEvent({ type: 'visibilitychange' });
  assert.equal(page.title, 'Gal2Voice');
  page.focused = false; events.error({});
  assert.equal(page.title, '● 回复没有完成');
  win.dispatchEvent({ type: 'focus' });
  assert.equal(page.title, 'Gal2Voice');
});

test('a long think is pointed out once with what to change, also after a reload and with blocked storage', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const doc = fakeDocument(), root = doc.body.appendChild(doc.createElement('div'));
  root.id = 'toastRoot';
  globals(t, { document: doc, localStorage: memory() });
  const said = (tip, ...turns) => {
    for (const [ms, effort = null] of turns) tip({ llm_thinking_ms: ms, reasoning_effort: effort });
    return root.children.splice(0).map(el => el.dataset.msg).join('\n');
  };
  const reload = () => createThinkingTip(() => {});
  assert.equal(said(reload(), [null], [4900]), '');
  assert.match(said(reload(), [12400], [9000]), /^.*思考了 12 秒.*「思考强度」设为「关闭」.*$/);
  assert.equal(said(reload(), [9000, 'high']), '');
  assert.match(said(reload(), [9000, 'none']), /^.*换一个不思考的模型.*$/, 'turned off and still thinking');
  const blocked = () => { throw new Error('blocked'); };
  globalThis.localStorage = { getItem: blocked, setItem: blocked };
  assert.match(said(reload(), [9000, 'low'], [9000, 'low']), /^.*已经调低.*$/);
  assert.equal(said(createThinkingTip(null), [9000]), '', 'the demo');
});

test('the full screen button follows the browser, and is not there where the browser has none', async () => {
  const setup = fullscreenEnabled => {
    const calls = [], doc = Object.assign(fakeDocument(), { fullscreenEnabled, fullscreenElement: null });
    const keyboard = { lock: async keys => calls.push(['lock', ...keys]), unlock: () => calls.push(['unlock']) };
    doc.defaultView = { navigator: { keyboard } };
    const change = element => { doc.fullscreenElement = element; doc.dispatchEvent({ type: 'fullscreenchange' }); };
    doc.documentElement = { async requestFullscreen() { change(this); } };
    doc.exitFullscreen = async () => change(null);
    const [button, icon] = [{}, { icon: true }].map(options => createFullScreenButton(doc, listen, options));
    return { doc, calls, change, button, icon, click: async () => { button.click(); await microtasks(); } };
  };
  const h = setup(true);
  await h.click();
  assert.deepEqual([h.button.textContent, h.icon.title, h.calls], ['退出全屏', '退出全屏', [['lock', 'Escape']]]);
  await h.click();
  assert.deepEqual([h.button.textContent, h.calls.at(-1)], ['全屏', ['unlock']]);
  await h.click(); h.change(null);
  assert.equal(h.icon.getAttribute('aria-label'), '全屏', 'left with the key of the browser');
  h.doc.documentElement.requestFullscreen = async () => { throw new TypeError('refused'); };
  await h.click();
  assert.equal(h.button.textContent, '全屏');
  assert.equal(setup(false).button, null);
});

test('on a phone the stage takes the part above the keyboard, and the whole screen after', t => {
  const setup = portrait => {
    const view = Object.assign(new Element('view'), { height: 844, offsetTop: 0, scale: 1 });
    globals(t, { window: { visualViewport: view, matchMedia: () => ({ matches: portrait }) } });
    const shell = new Element('div'), stage = new Element('div'), field = {};
    const doc = { documentElement: { clientHeight: 844 }, activeElement: field };
    const root = { ownerDocument: doc, closest: selector => (selector === '.adv-shell' ? shell : stage) };
    createKeyboardFit({ field, root, listen });
    const show = (height, more) => {
      Object.assign(view, { height, ...more });
      view.dispatchEvent({ type: 'resize' });
    };
    const style = () => [shell.style.top, shell.style.height, stage.style.height, stage.style['--stage-vh']];
    return { doc, show, style };
  };
  const h = setup(true);
  h.show(780); h.show(400, { scale: 2 });
  assert.equal(h.style()[2], undefined, 'browser bars and pinch zoom');
  h.show(500, { offsetTop: 40, scale: 1 });
  assert.deepEqual(h.style(), ['40px', '500px', '500px', '5px']);
  h.doc.activeElement = {}; h.show(500);
  assert.equal(h.style()[2], '500px', 'nothing jumps under the finger that taps a button');
  h.show(844);
  assert.deepEqual(h.style(), ['', '', '', '']);
  h.show(500);
  assert.equal(h.style()[2], '', 'another field');
  const sideways = setup(false);
  sideways.show(500);
  assert.equal(sideways.style()[2], undefined);
});

test('the home page lists chats newest first with the last words said, and continues the latest one', () => {
  const line = { zh: '电车已经开走了。', ja: '電車、行っちゃったね。' };
  const messages = [
    { role: 'user', content: 'u1' }, { role: 'assistant', id: 'a1', ts: 100, lines: [line, { zh: '……', ja: '……' }] },
    { role: 'user', content: 'u2' }, { role: 'assistant', id: 'a2', content: '  ', lines: [{ zh: ' ', ja: '' }] },
  ];
  assert.deepEqual(homeExcerpt(messages), { ...line, user: 'u1', messageId: 'a1', ts: 100, line });
  const only = message => homeExcerpt([{ role: 'assistant', ...message }]);
  assert.equal(only({ content: GREETING, noVoice: true }).zh, '', 'the how-to text is not her words');
  assert.equal(only({ content: '旧', japanese: '古' }).ja, '古');
  const calls = [], settings = { voiceProfileId: 'p1', advBackground: 'bg1', advBgTime: 'night' };
  let sessions = [{ id: 's1', title: '', updatedAt: 100, settings, messages },
    { id: 's2', title: '第二个', updatedAt: 200, settings: {}, lastLine: '服务器上的话', messages: [] }];
  const profile = { id: 'p1', name: 'Alice', work: 'W' };
  const actions = createTitleActions({ getSessions: () => sessions, getProfiles: () => [profile],
    startNew: options => { calls.push(options); return 'new'; }, loadSession: id => id,
    getBackgroundUrl: (...parts) => parts.join(':'), isBehindServer: id => id === 's2' });
  assert.deepEqual(actions.listSessions().map(s => [s.id, s.title, s.characterName, s.lastLine, s.background]),
    [['s2', '第二个', '', '服务器上的话', '::'], ['s1', '新对话', 'Alice', line.zh, 'bg1:night:W']]);
  assert.deepEqual(actions.listCharacters(), [profile]);
  assert.equal(actions.continueLatest(), 's2');
  assert.equal(actions.loadSession('s1'), 's1');
  sessions = [];
  assert.equal(actions.continueLatest(), 'new');
  actions.startNewWith({ voiceProfileId: 'p1', advBackground: 'b', advBgTime: 'day', extra: 1 });
  assert.deepEqual(calls.at(-1), { voiceProfileId: 'p1', advBackground: 'b', advBgTime: 'day' });
});
