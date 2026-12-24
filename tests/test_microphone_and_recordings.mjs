// Speaking instead of typing in the running app, and playing the player's own recordings.
import assert from 'node:assert/strict';
import test from 'node:test';
import {
  getCurrentVoice, initAudioPlayerUi, playVoice, stopCurrentVoice, toggleVoiceMode,
} from '../frontend/src/controllers/audio_player_ui.js';
import { streamAudioController } from '../frontend/src/audio_player.js';
import { initApp } from '../frontend/src/main.js';
import { DEFAULT_SESSION_SETTINGS, loadState, state as savedState } from '../frontend/src/store.js';
import { audioStore } from '../frontend/src/voice.js';
import { Element, fakeDocument } from './helpers/adv_dom.mjs';
import { fakeChatStream } from './helpers/chat_stream.mjs';

const flush = async () => { for (let i = 0; i < 10; i++) await Promise.resolve(); };
const noop = () => {};

function setup(t, { timers = true } = {}) {
  if (timers) t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
  const [recognizers, recorders, tracks, created, revoked, stored] = [[], [], [], [], [], []];
  const doc = fakeDocument();
  class SpeechRecognition {
    constructor() { recognizers.push(this); }
    start() { this.on = this.lang === 'zh-CN' && this.interimResults; }
    stop() { this.on = false; }
    hear(text, isFinal = true) {
      const [earlier, latest] = ['旧话', text].map(transcript => ({ isFinal, 0: { transcript } }));
      this.onresult({ resultIndex: 1, results: [earlier, latest] });
    }
  }
  class MediaRecorder {
    static isTypeSupported(type) { return type === 'audio/webm'; }
    constructor(stream, options) { recorders.push(this); this.mimeType = options.mimeType; }
    start() { this.state = this.bytes = 'recording'; }
    stop() { this.state = 'inactive'; }
    finish(bytes = this.bytes) { this.ondataavailable({ data: new Blob([bytes || '']) }); this.onstop(); }
  }
  const getUserMedia = async () => {
    tracks.push({ stop() { this.stopped = true; } });
    return { getTracks: () => [tracks.at(-1)] };
  };
  const saved = new Map();
  const globals = {
    document: doc, MediaRecorder, Image: class extends Element { constructor() { super('img', doc); } }, Audio: null,
    navigator: { audioSession: { type: 'auto' }, mediaDevices: { getUserMedia } },
    requestAnimationFrame: () => 1, cancelAnimationFrame: noop, fetch: async () => Response.json({ backgrounds: [] }),
    window: { SpeechRecognition, MediaRecorder, innerWidth: 1280, addEventListener: noop, removeEventListener: noop },
    localStorage: { getItem: key => saved.get(key) ?? null, setItem: (key, value) => saved.set(key, value) },
  };
  for (const [key, value] of Object.entries(globals)) {
    Object.defineProperty(globalThis, key, { value, configurable: true, writable: true });
  }
  t.mock.method(URL, 'createObjectURL', () => { created.push(`blob:${created.length}`); return created.at(-1); });
  t.mock.method(URL, 'revokeObjectURL', url => { revoked.push(url); });
  const [advRoot, sidebar, globalModal, toastRoot] = ['', '', '', 'toastRoot']
    .map(id => doc.body.appendChild(Object.assign(doc.createElement('div'), { id })));
  const session = { id: 's', title: '对话', messages: [], settings: { ...DEFAULT_SESSION_SETTINGS, advEnabled: true } };
  const stream = fakeChatStream();
  const app = initApp({
    initialize: false, dom: { advRoot, sidebar, globalModal }, fetch: stream.fetch,
    state: { sessions: [session], activeId: 's', global: { voiceMode: false } }, getActive: () => session,
    getSession: () => session, haveProvidersLoaded: () => true, saveState: noop, persistSession: async () => {},
    putCachedAudioBlob: (key, blob) => stored.push([key, blob]),
    addMessage: (role, content) => {
      session.messages.push({ id: `m${session.messages.length}`, role, content, ts: 1 });
      return session.messages.at(-1);
    },
  });
  app.fullRender();
  const { inputElement: input, micButton: mic } = app.adv.textbox;
  initAudioPlayerUi({}, { getInput: () => input, getMicButton: () => mic, sendMessage: app.sendMessage,
    isBusy: () => app.conversation.busyReason });
  t.after(() => {
    app.conversation.stop();
    app.adv?.unmount();
    audioStore.clear();
    for (const toast of toastRoot.children) clearTimeout(toast._timer);
  });
  return {
    app, session, stream, input, mic, recognizers, recorders, tracks, created, revoked,
    sent: () => stream.requests.map(request => request.prompt),
    toasts: () => toastRoot.children.map(toast => toast.dataset.msg),
    // What the player and the phone see: the mic button and the audio mode.
    listening: () => [mic.getAttribute('aria-pressed') === 'true', navigator.audioSession.type],
    async listen() { mic.click(); await flush(); return [recognizers.at(-1), recorders.at(-1)]; },
    type(text) { input.value = text; input.dispatchEvent({ type: 'input' }); },
    enter() { input.dispatchEvent({ type: 'keydown', key: 'Enter' }); },
    // The message shows its recording, and the recording is stored for the next visit.
    withVoice: (message = session.messages[0]) => Boolean(message.voiceKey === `user_${message.id}`
      && audioStore.get(message.id)?.url && stored.some(([key, blob]) => key === message.voiceKey && blob.size)),
    released: () => created.every(url => revoked.includes(url)) && tracks.every(track => track.stopped),
  };
}

for (const manual of [true, false]) {
  test(`speech is sent once with its recording after ${manual ? 'a second click' : 'a pause'}`, async t => {
    const h = setup(t);
    h.input.value = '原稿';
    const [speech, recorder] = await h.listen();
    assert.deepEqual([...h.listening(), speech.on], [true, 'play-and-record', true]);
    t.mock.timers.tick(2000);
    assert.match(h.input.placeholder, /正在聆听… 2 秒/);
    speech.hear('你', false);
    assert.equal(h.input.value, '原稿 你');
    if (manual) h.mic.click();
    speech.hear('你好');
    speech.onend();
    t.mock.timers.tick(100);
    assert.deepEqual([...h.listening(), recorder.state, h.sent()], [false, 'auto', 'inactive', []]);
    recorder.finish();
    t.mock.timers.tick(600);
    assert.deepEqual([h.sent(), h.withVoice(), h.tracks[0].stopped, h.revoked], [['原稿 你好'], true, true, []]);
    t.mock.timers.tick(2000);
    assert.deepEqual([h.sent().length, /正在聆听/.test(h.input.placeholder)], [1, false]);
  });
}

const STEPS = {
  half: (h, speech) => speech.hear('半句', false),
  final: (h, speech) => speech.hear('整句话'),
  end: (h, speech) => speech.onend(),
  recorded: (h, speech, recorder) => recorder.finish(),
  nothing: (h, speech, recorder) => recorder.finish(''),
  correct: h => h.type('改过的话'),
  mic: h => h.mic.click(),
  wait: (h, speech, recorder, t) => t.mock.timers.tick(700),
  enter: h => {
    h.enter();
    h.enter();
    assert.deepEqual(h.sent(), [], 'waits for the browser, also after a second Enter');
  },
};
for (const [name, steps, text, onItsOwn, voice, mediaDevices] of [
  ['Enter sends the final words and the recording', 'half enter final wait recorded', '整句话', true, true],
  ['Enter sends the draft when no final words come', 'half enter recorded end', '半句', true, true],
  ['Enter sends the draft when the browser stays silent', 'half enter recorded', '半句', true, true],
  ['Enter sends the words when nothing was recorded', 'half enter final nothing', '整句话', true, false],
  ['Enter sends the words in a browser that cannot record', 'half enter final', '整句话', true, false, {}],
  ['words corrected while speaking stay in the box', 'half correct mic recorded final end', '改过的话', false, true],
  ['words corrected right after the last one stay in the box', 'final end correct recorded', '改过的话', false, true],
  ['words corrected after a click on the mic stay in the box', 'mic final end correct recorded', '改过的话', false, true],
  ['words the browser never confirms stay in the box', 'half mic recorded end', '半句', false, true],
]) {
  test(name, async t => {
    const h = setup(t);
    if (mediaDevices) navigator.mediaDevices = mediaDevices;
    const [speech, recorder] = await h.listen();
    for (const step of steps.split(' ')) STEPS[step](h, speech, recorder, t);
    t.mock.timers.tick(2000);
    assert.deepEqual([h.sent(), h.input.value, h.toasts()], [onItsOwn ? [text] : [], onItsOwn ? '' : text, []]);
    if (!onItsOwn) h.enter();
    assert.deepEqual([h.sent(), h.withVoice()], [[text], voice]);
  });
}

test('a recording that is ready late belongs to the message already sent, not to the next one', async t => {
  const h = setup(t);
  const [speech, recorder] = await h.listen();
  h.mic.click();
  t.mock.timers.tick(1500);
  speech.hear('第一句');
  h.enter();
  const first = h.session.messages[0];
  assert.equal(h.withVoice(), false);
  const ended = h.stream.requests[0].onEnd('', { error: '连接中断', errorCode: 'NETWORK_ERROR' });
  t.mock.timers.tick(1);
  await ended;
  await flush();
  h.app.sendMessage('第二句');
  recorder.finish();
  const second = h.session.messages.find(message => message.content === '第二句');
  assert.deepEqual([h.sent(), h.withVoice(first), second.voiceKey], [['第一句', '第二句'], true, undefined]);
});

test('opening a panel or listening again drops the old round: nothing of it is typed, sent or kept', async t => {
  const h = setup(t);
  for (const panel of ['log', 'sessions', 'background']) {
    const [speech, recorder] = await h.listen();
    speech.hear('半句', false);
    h.app.adv.action(panel);
    assert.deepEqual([...h.listening(), recorder.state, speech.on], [false, 'auto', 'inactive', false], panel);
    speech.hear('背后的话');
    recorder.finish();
    speech.onend();
    t.mock.timers.tick(2000);
    assert.deepEqual([h.sent(), h.released(), /正在聆听/.test(h.input.placeholder)], [[], true, false], panel);
    h.app.adv.action('close_overlay');
  }
  h.input.value = '';
  const [old, recorder] = await h.listen();
  h.mic.click();
  recorder.finish();
  await h.listen();
  assert.equal(h.revoked.at(-1), h.created.at(-1), 'the unused recording is released');
  old.hear('过期的话');
  old.onend();
  assert.equal(h.input.value, '');
  h.type('打字');
  h.enter();
  assert.deepEqual([h.sent(), ...h.listening()], [['打字'], false, 'auto'], 'sending typed words ends listening');
});

test('a microphone that fails says why, sends nothing and leaves no recording for the next typed message', async t => {
  const h = setup(t);
  for (const [error, hint, secure] of [['no-speech', /没有听到说话/], ['network', /语音识别服务连不上/],
    ['audio-capture', /没有找到可用的麦克风/], ['not-allowed', /权限被拒绝/], ['not-allowed', /局域网地址/, false],
    ['other', /没有成功/], ['aborted', null], ['silence', /没有识别到语音内容/]]) {
    window.isSecureContext = secure;
    document.getElementById('toastRoot').replaceChildren();
    const [speech, recorder] = await h.listen();
    if (error === 'silence') h.mic.click();
    else speech.onerror({ error });
    recorder.finish();
    t.mock.timers.tick(1400);
    speech.onend();
    assert.equal(h.toasts().length, hint ? 1 : 0, `${error}: ${h.toasts()}`);
    if (hint) assert.match(h.toasts()[0], hint);
    assert.deepEqual([h.sent(), h.released(), ...h.listening()], [[], true, false, 'auto'], error);
  }
  for (const end of [speech => speech.onend(), speech => speech.onerror({ error: 'network' })]) {
    document.getElementById('toastRoot').replaceChildren();
    const [speech, recorder] = await h.listen();
    h.mic.click();
    recorder.finish();
    end(speech);
    speech.onend();
    h.type('打字');
    assert.equal(h.toasts().length, 1);
  }
  h.enter();
  assert.deepEqual([h.sent(), audioStore.size, h.released()], [['打字'], 0, true]);
  h.mic.click();
  assert.match(`${h.recognizers.length} ${h.toasts().at(-1)}`, /^10 角色还在回复/, 'not while a reply is coming');
  for (const [busy, hint] of [['loading_older', /正在加载更早的聊天记录/], ['deleting', /正在删除这个对话/]]) {
    initAudioPlayerUi({}, { isBusy: () => busy });
    h.mic.click();
    assert.match(h.toasts().at(-1), hint);
  }
});

test('without speech recognition the mic says so; without a microphone the words still go out', async t => {
  const h = setup(t);
  const works = window.SpeechRecognition;
  for (const broken of [undefined, class { start() { throw new Error('refused'); } }]) {
    window.SpeechRecognition = broken;
    h.mic.click();
    assert.match(h.toasts()[0], /不支持语音输入/);
  }
  await flush();
  assert.deepEqual([h.released(), ...h.listening()], [true, false, 'auto']);
  window.SpeechRecognition = works;
  navigator.mediaDevices.getUserMedia = async () => { throw new Error('denied'); };
  const [speech] = await h.listen();
  speech.hear('没有录音的话');
  speech.onend();
  t.mock.timers.tick(600);
  assert.deepEqual([h.sent(), h.withVoice()], [['没有录音的话'], false]);
});

test('a microphone that opens only after the player stopped it is closed again without a word', async t => {
  const h = setup(t);
  const open = navigator.mediaDevices.getUserMedia;
  let allow;
  navigator.mediaDevices.getUserMedia = () => new Promise(done => { allow = () => done(open()); });
  h.mic.click();
  h.mic.click();
  h.recognizers[0].onend();
  h.type('你');
  allow();
  await flush();
  t.mock.timers.tick(1500);
  assert.deepEqual([h.tracks[0].stopped, h.recorders.length, h.toasts()], [true, 0, []]);
});

test('the player can hear, pause and stop their own recording, once per click', async t => {
  const h = setup(t, { timers: false });
  const players = [];
  let refuse = false;
  globalThis.Audio = class {
    constructor() { players.push(this); }
    async play() { if (refuse) throw new Error('refused'); this.playing = true; }
    pause() { this.playing = false; }
  };
  const control = { setPlaying: on => { control.playing = on; }, setProgress: done => { control.progress = done; },
    setLoading: on => { control.loading = on; } };
  const click = (id = 'u1') => playVoice({ id, role: 'user', voiceKey: `user_${id}` }, control);
  const shown = () => [control.playing, control.progress, players.length, getCurrentVoice()?.msgId];
  let sound = null;
  window.caches = { open: async () => ({ match: async () => sound?.clone() }) };
  await click('gone');
  assert.match(h.toasts()[0], /录音缓存已过期/);
  sound = new Response('sound');
  await Promise.all([click('u0'), click('u0')]);
  assert.deepEqual(shown(), [false, undefined, 0, undefined], 'a second click while it loads calls it off');
  for (const playing of [true, false, true]) {
    await click();
    await flush();
    assert.deepEqual([...shown(), control.loading], [playing, undefined, 1, 'u1', false]);
  }
  Object.assign(players[0], { duration: 4, currentTime: 1 }).ontimeupdate();
  assert.equal(control.progress, 0.25);
  players[0].onended();
  assert.deepEqual(shown(), [false, 1, 1, undefined]);
  await click();
  stopCurrentVoice();
  assert.deepEqual([players[1].playing, ...shown()], [false, false, 1, 2, undefined]);
  refuse = true;
  await click();
  await flush();
  assert.deepEqual(shown(), [false, 1, 3, undefined]);
  assert.match(h.toasts().at(-1), /音频暂时无法播放/);
  for (let i = 0; i < 31; i++) audioStore.set(`k${i}`, { url: `blob:k${i}` });
  assert.deepEqual([audioStore.size, h.revoked.at(-1)], [30, 'blob:k0'], 'memory is limited');
});

test('voice trouble names its cause with a way to check the service; the voice switch survives a reload', t => {
  const h = setup(t);
  const openStatus = t.mock.fn();
  initAudioPlayerUi({}, { onOpenEngineStatus: openStatus });
  for (const [error, hint] of [[new Error('浏览器尚未允许播放语音'), /浏览器尚未允许/],
    [Object.assign(new Error('这句语音无法解码'), { code: 'AUDIO_DECODE_FAILED' }), /无法解码/],
    [new Error('x'), /部分语音暂时无法播放，已跳过并保留文字/]]) {
    streamAudioController.onError(error);
    assert.match(h.toasts().at(-1), hint);
  }
  document.getElementById('toastRoot').children.at(-1).querySelector('button').click();
  const stop = t.mock.method(streamAudioController, 'interrupt');
  loadState();
  toggleVoiceMode();
  assert.deepEqual([openStatus, stop].map(fn => fn.mock.callCount()), [1, 1], 'off stops the voice at once');
  savedState.global.voiceMode = true;
  loadState();
  assert.equal(savedState.global.voiceMode, false, 'on for a new player, and off is remembered');
});

test('any tap on the stage wakes the voice on a phone, unless the player paused it', t => {
  const h = setup(t);
  const context = { state: 'interrupted', wakes: 0, async resume() { this.wakes++; } };
  t.mock.method(streamAudioController, 'ensureContext', () => context);
  h.input.addEventListener('touchend', event => event.stopPropagation());
  for (const [paused, wakes] of [[false, 1], [true, 1], [false, 2]]) {
    streamAudioController.isPaused = paused;
    h.input.dispatchEvent({ type: 'touchend' });
    assert.equal(context.wakes, wakes);
  }
});
