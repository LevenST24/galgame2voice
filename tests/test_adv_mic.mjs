import test from 'node:test';
import assert from 'node:assert/strict';
import { initAudioPlayerUi, toggleMic, cancelMic, finalizeVoice, clearMicTimers } from '../frontend/src/controllers/audio_player_ui.js';
import { mountAdv } from '../frontend/src/adv/adv_app.js';
import { initApp } from '../frontend/src/main.js';
import { openModal, closeAllModals } from '../frontend/src/settings_ui.js';
import { DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { startListening, stopListening, isListening, audioStore } from '../frontend/src/voice.js';
import { fakeDocument, fakeClock, Element } from './helpers/adv_dom.mjs';
import { fakeChatStream } from './helpers/chat_stream.mjs';

const sleep = ms => new Promise(r => setTimeout(r, ms));
const flush = async () => { for (let i = 0; i < 6; i++) await Promise.resolve(); };
const enter = input => input.dispatchEvent({ type: 'keydown', key: 'Enter' });
const typeInto = (input, value) => { input.value = value; input.dispatchEvent({ type: 'input' }); };
class FakeImage extends Element { constructor() { super('img', globalThis.document); } decode() { return Promise.resolve(); } }

function setup(t, { syncEndOnStop = true, sendReturn = true } = {}) {
  const recognizers = [], sent = [];
  globalThis.document = fakeDocument();
  class SpeechRecognition {
    constructor() { this.stopped = false; recognizers.push(this); }
    start() {}
    stop() { this.stopped = true; if (syncEndOnStop) this.onend?.(); }
  }
  globalThis.window = { SpeechRecognition };
  // Node 20 has no global navigator; one without mediaDevices keeps the recorder off on every version.
  Object.defineProperty(globalThis, 'navigator', { value: {}, configurable: true, writable: true });
  const oldInput = document.createElement('textarea'), input = document.createElement('textarea');
  const mic = document.createElement('button'); input.value = '原稿';
  initAudioPlayerUi({ input: oldInput }, { getInput: () => input, getMicButton: () => mic,
    isBusy: () => false, sendMessage: (...args) => { sent.push(args); return sendReturn; } });
  const result = (recognizer, text, final) => {
    const line = [{ transcript: text }]; line.isFinal = final;
    recognizer.onresult({ resultIndex: 0, results: [line] });
  };
  t.after(cancelMic);
  return { recognizers, sent, input, oldInput, mic, result };
}

function setupWithRecorder(t, { syncEndOnStop = false, asyncRecordStopMs = 15, sendReturn = true, emptyChunk = false } = {}) {
  const h = setup(t, { syncEndOnStop, sendReturn });
  const toastRoot = document.body.appendChild(Object.assign(document.createElement('div'), { id: 'toastRoot' }));
  const recorders = [], tracks = [], createdUrls = [], revokedUrls = [];
  const orig = { MediaRecorder: globalThis.MediaRecorder, create: URL.createObjectURL, revoke: URL.revokeObjectURL };
  class FakeMediaRecorder {
    static isTypeSupported() { return true; }
    constructor(stream, opts) { this.stream = stream; this.mimeType = opts?.mimeType || 'audio/webm'; this.state = 'inactive'; this.stopped = false; recorders.push(this); }
    start() { this.state = 'recording'; }
    stop() {
      if (this.state === 'inactive') return;
      this.stopped = true; this.state = 'inactive';
      const finish = () => {
        if (!emptyChunk) this.ondataavailable?.({ data: new Blob(['audio-bytes'], { type: this.mimeType }) });
        this.onstop?.();
      };
      if (asyncRecordStopMs > 0) setTimeout(finish, asyncRecordStopMs); else finish();
    }
  }
  Object.defineProperty(globalThis, 'navigator', { configurable: true, writable: true, value: { mediaDevices: { getUserMedia: async () => {
    const track = { stopped: false, stop() { this.stopped = true; } };
    tracks.push(track); return { getTracks: () => [track] };
  } } } });
  globalThis.MediaRecorder = globalThis.window.MediaRecorder = FakeMediaRecorder;
  URL.createObjectURL = () => { const url = `blob:fake-mic-${createdUrls.length + 1}`; createdUrls.push(url); return url; };
  URL.revokeObjectURL = url => { revokedUrls.push(url); };
  t.after(() => {
    globalThis.MediaRecorder = orig.MediaRecorder; URL.createObjectURL = orig.create; URL.revokeObjectURL = orig.revoke;
    for (const toast of [...toastRoot.querySelectorAll('.toast')]) { clearTimeout(toast._timer); toast.remove(); }
  });
  return { ...h, recorders, tracks, toastRoot, createdUrls, revokedUrls,
    toasts: () => [...toastRoot.querySelectorAll('.toast')].map(el => el.dataset.msg) };
}

function setupMountedAdvWithRecorder(t) {
  const h = setupWithRecorder(t, { asyncRecordStopMs: 20 });
  const doc = globalThis.document, listeners = new Map(), sent = [];
  const session = { id: 's_mic', settings: { ...DEFAULT_SESSION_SETTINGS, advEnabled: true }, messages: [] };
  let turnSeq = 0, cancelMicCalls = 0;
  const emit = (type, event) => { for (const fn of [...(listeners.get(type) || [])]) fn(event); };
  const controller = { busy: false,
    on(type, fn) { if (!listeners.has(type)) listeners.set(type, new Set()); listeners.get(type).add(fn); return () => listeners.get(type)?.delete(fn); },
    send(rawText = '', voiceMeta) {
      clearMicTimers();
      const text = String(rawText).trim();
      if (!text || this.busy) return false;
      sent.push([text, voiceMeta]);
      const id = `turn_${++turnSeq}`, userMessage = { id: `user_${turnSeq}`, role: 'user', content: text };
      session.messages.push(userMessage);
      emit('turnstart', { originId: session.id, userMessage, assistantMessage: { id, lines: [] } });
      return true;
    },
    canRetry() { return false; }, retry() {}, stop() {} };
  const root = doc.body.appendChild(doc.createElement('div'));
  const app = mountAdv({ root }, { controller, audio: { playLine: async () => 'done', stopLine() {} }, clock: fakeClock(),
    getSession: () => session, voiceEnabled: () => false, getCharacter: () => ({ id: 1, name: '测试角色' }),
    ImageClass: FakeImage, loadPortrait: async () => null, raf: () => 1, cancelRaf: () => {},
    matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }), viewport: doc.createElement('div'),
    onMic: () => toggleMic(), cancelMic: () => { cancelMicCalls += 1; cancelMic(); } });
  t.after(() => app.unmount());
  initAudioPlayerUi({}, { getInput: () => app.textbox.inputElement, getMicButton: () => app.textbox.micButton,
    isBusy: () => controller.busy, sendMessage: (text, voiceMeta) => controller.send(text, voiceMeta) });
  return { ...h, app, controller, sent, input: app.textbox.inputElement, mic: app.textbox.micButton, getCancelMicCalls: () => cancelMicCalls };
}

function setupRealAppWithRecorder(t, { asyncRecordStopMs = 20, voiceMode = false, isSessionDeleting = () => false, emptyChunk = false } = {}) {
  const h = setupWithRecorder(t, { asyncRecordStopMs, emptyChunk });
  const doc = globalThis.document;
  const saved = ['requestAnimationFrame', 'cancelAnimationFrame', 'Image', 'fetch', 'localStorage'].map(k => [k, globalThis[k]]);
  Object.assign(globalThis, { requestAnimationFrame: () => 1, cancelAnimationFrame: () => {}, Image: FakeImage,
    localStorage: { getItem: () => null, setItem() {} }, fetch: async () => Response.json({ backgrounds: [], works: [] }) });
  Object.assign(globalThis.window, { innerWidth: 1280, addEventListener: () => {}, removeEventListener: () => {} });
  const advRoot = doc.createElement('div'), sidebar = doc.createElement('div'), globalModal = doc.createElement('div');
  globalModal.appendChild(Object.assign(doc.createElement('div'), { className: 'modal' }));
  doc.body.append(advRoot, sidebar, globalModal);
  const session = { id: 's_real_mic', title: '新对话', messages: [], settings: { ...DEFAULT_SESSION_SETTINGS, advEnabled: true, advTextIntervalMs: 0 } };
  const state = { sessions: [session], activeId: session.id, global: { voiceMode, ttsPreset: '' } };
  const stream = fakeChatStream(), cachedBlobs = [], stopLineCalls = [];
  let seq = 0;
  const audio = { isPlaying: false, currentMsgId: null, playLine: async () => (voiceMode ? new Promise(() => {}) : 'ended'),
    stopLine(opts) { stopLineCalls.push(opts); }, interrupt() {} };
  audioStore.clear();
  const noop = () => {};
  const app = initApp({ initialize: false, dom: { advRoot, sidebar, globalModal }, state, getActive: () => session,
    getSession: id => (id === session.id ? session : null), isSessionDeleting, getCurrentActiveProvider: () => null,
    getVoiceProfiles: () => [], haveProvidersLoaded: () => true, saveState: noop, autoTitle: noop, persistSession: async () => {},
    getCurrentVoice: () => null, stopCurrentVoice: noop, uid: (prefix = 'm') => `${prefix}_${++seq}`, fetch: stream.fetch,
    showToast: noop, fetchAndCacheAudio: async () => {}, putCachedAudioBlob: (key, blob) => cachedBlobs.push([key, blob]),
    streamAudioController: audio, fetchSessionHistoryPage: async () => ({ messages: [], has_more: false }),
    addMessage(role, content) { const msg = { id: `m_${++seq}`, role, content, ts: Date.now() }; session.messages.push(msg); return msg; } });
  app.fullRender();
  initAudioPlayerUi({}, { getInput: () => app.adv?.textbox.inputElement, getMicButton: () => app.adv?.textbox.micButton,
    sendMessage: app.sendMessage, isBusy: () => app.conversation.busyReason });
  t.after(() => {
    closeAllModals(); app.conversation.stop(); app.adv?.unmount(); audioStore.clear();
    for (const [k, v] of saved) globalThis[k] = v;
  });
  return { ...h, app, session, stream, cachedBlobs, globalModal, stopLineCalls, input: app.adv.textbox.inputElement, mic: app.adv.textbox.micButton };
}

async function armMic(h) { h.mic.click(); await Promise.resolve(); await Promise.resolve(); }
// Click the mic twice and let a final transcript and the recording arrive.
async function recordFinal(t, h, index, text) {
  await armMic(h); h.mic.click(); const r = h.recognizers[index]; h.result(r, text, true); r.onend?.(); t.mock.timers.tick(20);
}
async function endTurn(t, request, ...args) { const done = request.onEnd(...args); t.mock.timers.tick(1); await done; await flush(); }
const fakeTimers = t => t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
const assertRecorded = (h, user) => {
  assert.equal(user.voiceKey, `user_${user.id}`);
  assert.ok(audioStore.get(user.id)?.url?.startsWith('blob:fake-mic-'));
  assert.equal(h.cachedBlobs.length, 1); assert.equal(h.cachedBlobs[0][0], `user_${user.id}`); assert.ok(h.cachedBlobs[0][1] instanceof Blob);
};

test('speech writes into the ADV draft and retains the existing send path', t => {
  const h = setup(t); toggleMic();
  h.result(h.recognizers[0], '继续', false); assert.equal(h.input.value, '原稿 继续');
  assert.equal(h.oldInput.value, ''); assert.equal(h.mic.getAttribute('aria-pressed'), 'true');
  h.result(h.recognizers[0], '确认', true); finalizeVoice();
  assert.deepEqual(h.sent, [['原稿 确认', undefined]]);
});

test('cancelling an ADV mic owner rejects its late transcription after a session switch', t => {
  const h = setup(t); toggleMic(); const old = h.recognizers[0]; cancelMic();
  h.input.value = '新会话'; toggleMic();
  h.result(old, '旧转写', true); finalizeVoice();
  assert.equal(h.input.value, '新会话'); assert.deepEqual(h.sent, []);
  h.result(h.recognizers[1], '当前转写', true); finalizeVoice();
  assert.deepEqual(h.sent, [['新会话 当前转写', undefined]]);
});

test('final SpeechRecognition onresult delivered asynchronously after stopListening reaches onText and ADV draft', t => {
  const h = setup(t, { syncEndOnStop: false }), directTexts = [];
  assert.equal(startListening({ onText: text => directTexts.push(text) }).ok, true);
  const direct = h.recognizers[0];
  stopListening(); assert.equal(direct.stopped, true);
  h.result(direct, '尾帧最终句', true); direct.onend?.();
  assert.deepEqual(directTexts, ['尾帧最终句']);
  toggleMic(); assert.equal(h.mic.getAttribute('aria-pressed'), 'true');
  const ui = h.recognizers[1];
  toggleMic(); assert.equal(h.mic.getAttribute('aria-pressed'), 'false'); assert.equal(ui.stopped, true);
  h.result(ui, '尾帧最终句', true); ui.onend?.();
  assert.equal(h.input.value, '原稿 尾帧最终句');
  finalizeVoice(); assert.deepEqual(h.sent, [['原稿 尾帧最终句', undefined]]);
});

test('starting a new listening round fences off late onresult from the previous stopped recognizer', t => {
  const h = setup(t, { syncEndOnStop: false }), round1 = [], round2 = [];
  assert.equal(startListening({ onText: text => round1.push(text) }).ok, true);
  const first = h.recognizers[0]; stopListening();
  assert.equal(startListening({ onText: text => round2.push(text) }).ok, true);
  const second = h.recognizers[1];
  h.result(first, '过期旧句', true); first.onend?.();
  assert.deepEqual(round1, []); assert.deepEqual(round2, []);
  h.result(second, '本轮新句', true); stopListening(); second.onend?.();
  assert.deepEqual(round1, []); assert.deepEqual(round2, ['本轮新句']);
});

test('spontaneous SpeechRecognition end clears micTimer and avoids leaking intervals across retries', t => {
  const h = setup(t), origSet = globalThis.setInterval, origClear = globalThis.clearInterval, active = new Set();
  globalThis.setInterval = (...args) => { const id = origSet(...args); active.add(id); return id; };
  globalThis.clearInterval = id => { active.delete(id); return origClear(id); };
  t.after(() => { for (const id of [...active]) origClear(id); globalThis.setInterval = origSet; globalThis.clearInterval = origClear; });
  for (let i = 0; i < 3; i++) {
    toggleMic();
    assert.equal(h.mic.getAttribute('aria-pressed'), 'true'); assert.equal(active.size, 1, `round ${i + 1}`);
    h.recognizers[i].onend?.();
    assert.equal(h.mic.getAttribute('aria-pressed'), 'false', `round ${i + 1}`); assert.equal(active.size, 0, `round ${i + 1}`);
  }
  cancelMic(); assert.equal(active.size, 0);
});

test('spontaneous SpeechRecognition end with MediaRecorder stops recording and sends text with audio', async t => {
  const h = setupWithRecorder(t, { asyncRecordStopMs: 20 });
  toggleMic(); assert.match(h.input.placeholder, /停顿/);
  await sleep(0);
  assert.equal(h.recorders.length, 1); assert.equal(h.recorders[0].state, 'recording');
  h.result(h.recognizers[0], '你好世界', true); h.recognizers[0].onend?.();
  assert.equal(isListening(), false); assert.equal(h.mic.getAttribute('aria-pressed'), 'false');
  assert.equal(h.recorders[0].stopped, true); assert.equal(h.sent.length, 0);
  await sleep(50);
  assert.equal(h.sent.length, 1); assert.equal(h.sent[0][0], '原稿 你好世界');
  assert.ok(h.sent[0][1]?.url?.startsWith('blob:')); assert.ok(h.sent[0][1]?.blob instanceof Blob);
  assert.equal(h.tracks[0].stopped, true);
});

test('a failed recognition says why instead of going quiet, and a cancelled one says nothing', async t => {
  for (const [error, expected] of [
    ['no-speech', ['没有听到说话，请再试一次']],
    ['network', ['语音识别服务连不上，请检查网络；也可以改用 Edge 浏览器，或直接打字。']],
    ['audio-capture', ['没有找到可用的麦克风，请检查麦克风是否插好、是否被其他程序占用。']],
    ['language-not-supported', ['语音识别没有成功，请再试一次，或直接打字。']],
    ['aborted', []],
  ]) {
    const h = setupWithRecorder(t, { asyncRecordStopMs: 5 });
    toggleMic(); await sleep(0);
    assert.equal(h.recorders.length, 1);
    h.recognizers[0].onerror?.({ error }); h.recognizers[0].onend?.();
    assert.equal(isListening(), false); assert.equal(h.mic.getAttribute('aria-pressed'), 'false'); assert.equal(h.recorders[0].stopped, true);
    await sleep(30);
    assert.deepEqual(h.sent, []); assert.deepEqual(h.toasts(), expected, error);
    assert.equal(h.createdUrls.length, h.revokedUrls.length); assert.equal(h.tracks[0].stopped, true);
    cancelMic();
  }
});

test('manual mic stop with MediaRecorder keeps late onresult and sends text with audio', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const h = setupWithRecorder(t, { asyncRecordStopMs: 20 });
  toggleMic(); await Promise.resolve(); await Promise.resolve();
  assert.equal(h.recorders.length, 1);
  toggleMic();
  assert.equal(isListening(), false); assert.equal(h.mic.getAttribute('aria-pressed'), 'false'); assert.equal(h.recorders[0].stopped, true);
  h.result(h.recognizers[0], '手动结束句', true); h.recognizers[0].onend?.();
  t.mock.timers.tick(20); assert.equal(h.sent.length, 0);
  t.mock.timers.tick(600);
  assert.equal(h.sent.length, 1); assert.equal(h.sent[0][0], '原稿 手动结束句'); assert.ok(h.sent[0][1]?.url?.startsWith('blob:'));
});

test('manual send while listening cancels mic, restores placeholder, keeps draft cleared, and avoids duplicate send or Blob leak', async t => {
  const h = setupMountedAdvWithRecorder(t);
  toggleMic(); await sleep(0);
  assert.equal(h.recorders.length, 1); assert.match(h.input.placeholder, /停顿/);
  h.result(h.recognizers[0], '不等停顿直接发', false);
  assert.equal(h.input.value, '不等停顿直接发');
  assert.equal(h.controller.send(h.input.value), true);
  assert.deepEqual(h.sent.map(s => s[0]), ['不等停顿直接发']);
  assert.equal(h.input.value, ''); assert.equal(h.input.placeholder, '说点什么，或点麦克风用语音输入…');
  assert.equal(isListening(), false); assert.equal(h.mic.getAttribute('aria-pressed'), 'false'); assert.equal(h.recorders[0].stopped, true);
  h.result(h.recognizers[0], '不等停顿直接发', true); h.recognizers[0].onend?.();
  await sleep(60);
  assert.equal(h.sent.length, 1); assert.equal(h.input.value, '');
  assert.equal(h.createdUrls.length, h.revokedUrls.length); assert.equal(h.tracks[0].stopped, true);
});

test('manual send after spontaneous recognition end but before onRecorded arrives sends only once without Blob leak', async t => {
  const h = setupWithRecorder(t, { asyncRecordStopMs: 30 });
  toggleMic(); await sleep(0);
  assert.equal(h.recorders.length, 1);
  h.result(h.recognizers[0], '识别刚结束手动发', true); h.recognizers[0].onend?.();
  assert.equal(h.sent.length, 0);
  // What conversation.send() does when the player sends by hand.
  clearMicTimers(); h.sent.push([h.input.value, undefined]); h.input.value = '';
  await sleep(70);
  assert.equal(h.sent.length, 1); assert.equal(h.createdUrls.length, h.revokedUrls.length);
});

test('finalizeVoice revokes recorded Blob URL when sendMessage returns false', async t => {
  const h = setupWithRecorder(t, { asyncRecordStopMs: 15, sendReturn: false });
  toggleMic(); await sleep(0);
  h.result(h.recognizers[0], '忙碌时被拒绝', true); h.recognizers[0].onend?.();
  await sleep(60);
  assert.equal(h.sent.length, 1); assert.equal(h.createdUrls.length, 1); assert.deepEqual(h.revokedUrls, h.createdUrls);
});

test('auto-finalized voice send through ADV turnstart keeps its recording URL unrevoked', async t => {
  const h = setupMountedAdvWithRecorder(t);
  toggleMic(); await sleep(0);
  const callsBefore = h.getCancelMicCalls();
  h.result(h.recognizers[0], '自动结束带录音', true); h.recognizers[0].onend?.();
  await sleep(60);
  assert.equal(h.sent.length, 1); assert.equal(h.sent[0][0], '自动结束带录音'); assert.ok(h.sent[0][1]?.url?.startsWith('blob:'));
  assert.equal(h.getCancelMicCalls(), callsBefore + 1); assert.deepEqual(h.revokedUrls, []); assert.equal(h.input.value, '');
});

test('manual send within 600ms after recording attaches pending voice and does not send twice', async t => {
  fakeTimers(t);
  const h = setupRealAppWithRecorder(t);
  await armMic(h);
  assert.equal(h.recorders.length, 1); assert.equal(isListening(), true);
  h.mic.click(); h.result(h.recognizers[0], '手动抢先发送', true); h.recognizers[0].onend?.(); t.mock.timers.tick(20);
  assert.equal(h.input.value, '手动抢先发送'); assert.equal(h.stream.requests.length, 0);
  t.mock.timers.tick(100); enter(h.input);
  assert.equal(h.stream.requests.length, 1); assert.equal(h.stream.requests[0].prompt, '手动抢先发送');
  const user = h.session.messages[0];
  assert.equal(user.content, '手动抢先发送'); assert.ok(user.dur > 0); assertRecorded(h, user);
  assert.deepEqual(h.revokedUrls, []);
  await endTurn(t, h.stream.requests[0], '收到');
  assert.equal(h.app.conversation.busy, false);
  t.mock.timers.tick(2000); assert.equal(h.stream.requests.length, 1);
});

test('editing transcribed text in input cancels auto-send and preserves recording for manual send', async t => {
  fakeTimers(t);
  const h = setupRealAppWithRecorder(t);
  await recordFinal(t, h, 0, '识别原文');
  assert.equal(h.input.value, '识别原文');
  typeInto(h.input, '识别后改过的文字');
  t.mock.timers.tick(2000);
  assert.equal(h.stream.requests.length, 0); assert.equal(h.input.value, '识别后改过的文字'); assert.deepEqual(h.revokedUrls, []);
  enter(h.input);
  assert.equal(h.stream.requests.length, 1); assert.equal(h.stream.requests[0].prompt, '识别后改过的文字');
  assert.equal(h.session.messages[0].content, '识别后改过的文字'); assertRecorded(h, h.session.messages[0]);
});

test('opening overlays while recording cancels mic and prevents background auto-send', async t => {
  fakeTimers(t);
  const h = setupRealAppWithRecorder(t);
  const close = () => h.app.adv.action('close_overlay');
  const cases = [...['log', 'sessions', 'background', 'reading_settings'].map(name => [name, () => h.app.adv.action(name), close]),
    ['settings_center', () => openModal(h.globalModal), () => closeAllModals()]];
  for (const [i, [name, open, shut]] of cases.entries()) {
    await armMic(h);
    assert.equal(isListening(), true, name); assert.equal(h.mic.getAttribute('aria-pressed'), 'true'); assert.equal(h.recorders[i].state, 'recording');
    open();
    assert.equal(isListening(), false, name); assert.equal(h.mic.getAttribute('aria-pressed'), 'false', name); assert.equal(h.recorders[i].stopped, true, name);
    h.result(h.recognizers[i], `背后语音_${name}`, true); h.recognizers[i].onend?.(); t.mock.timers.tick(2000);
    assert.equal(h.stream.requests.length, 0, name); assert.equal(h.createdUrls.length, h.revokedUrls.length, name);
    shut();
  }
});

test('retry and explicit voiceMeta sends are unaffected by pendingVoice', async t => {
  fakeTimers(t);
  const h = setupRealAppWithRecorder(t);
  assert.equal(h.app.sendMessage('失败待重试'), true); await flush();
  await endTurn(t, h.stream.requests[0], '', { error: '连接中断', errorCode: 'NETWORK_ERROR' });
  const failed = h.session.messages[0];
  assert.equal(h.app.conversation.canRetry(failed), true); assert.equal(failed.voiceKey, undefined);
  await recordFinal(t, h, 0, '不该绑到重试上的录音');
  assert.equal(h.app.conversation.retry(failed), true);
  assert.equal(failed.voiceKey, undefined); assert.equal(audioStore.get(failed.id), undefined);
  await flush(); await endTurn(t, h.stream.requests[1], '重试成功');
  t.mock.timers.tick(2000); assert.equal(h.stream.requests.length, 2);
  await recordFinal(t, h, 1, '待发语音');
  const explicitBlob = new Blob(['explicit-audio'], { type: 'audio/webm' });
  assert.equal(h.app.sendMessage('显式语音消息', { url: 'blob:explicit-voice', dur: 9, blob: explicitBlob }), true);
  const explicit = h.session.messages.at(-1);
  assert.equal(explicit.content, '显式语音消息'); assert.equal(explicit.dur, 9);
  assert.equal(audioStore.get(explicit.id)?.url, 'blob:explicit-voice'); assert.equal(h.cachedBlobs.at(-1)?.[1], explicitBlob);
  await flush(); await endTurn(t, h.stream.requests[2], '收到显式');
  t.mock.timers.tick(2000);
  assert.equal(h.stream.requests.length, 3); assert.equal(h.createdUrls.length, h.revokedUrls.length);
});

test('clicking mic while busy explains why without interrupting playback or misreporting reason', async t => {
  fakeTimers(t);
  let deleting = false;
  const h = setupRealAppWithRecorder(t, { voiceMode: true, isSessionDeleting: () => deleting });
  assert.equal(h.app.sendMessage('你好'), true); await flush();
  const push = h.stream.requests[0].packet([
    ['line', { index: 0, zh: '第一句。', ja: '一。', emotion: 'gentle' }],
    ['line_audio', { line: 0, status: 'ready', chunks: [{ index: 0, line: 0, audio_url: '/audio/0.wav' }] }],
    ['line', { index: 1, zh: '第二句。', ja: '二。', emotion: 'gentle' }],
  ]);
  t.mock.timers.tick(1); await push; await flush();
  h.app.adv.action('auto'); h.app.adv.action('input');
  const stopsBefore = h.stopLineCalls.length, autoBefore = h.app.adv.player.auto;
  h.mic.click();
  assert.equal(h.recognizers.length, 0);
  assert.deepEqual(h.toasts(), ['角色还在回复，等这段回复结束后再用语音输入。']);
  assert.equal(h.app.adv.player.state, 'waiting_advance'); assert.equal(h.app.adv.player.auto, autoBefore);
  assert.equal(h.stopLineCalls.length, stopsBefore);
  h.app.adv.action('advance'); assert.equal(h.app.adv.player.currentIndex, 1);
  await endTurn(t, h.stream.requests[0], '第一句。第二句。'); h.app.adv.action('input');
  h.session.loadingOlder = true; h.mic.click();
  assert.equal(h.recognizers.length, 0); assert.equal(h.toasts().at(-1), '正在加载更早的聊天记录，完成后再用语音输入。');
  h.session.loadingOlder = false; deleting = true; h.mic.click();
  assert.equal(h.recognizers.length, 0); assert.equal(h.toasts().at(-1), '正在删除这个对话，请稍候或切换到其他对话。');
});

for (const [name, emptyChunk, finish, expected] of [
  ['final line and recording', false, (h, r) => h.result(r, '今天天气真不错', true), '今天天气真不错'],
  ['interim draft when recognition ends without final', false, (_h, r) => r.onend?.(), '半句草稿'],
  ['final line when recorder produces no audio', true, (h, r) => h.result(r, '只有文字', true), '只有文字'],
]) {
  test(`Enter while listening sends ${name}`, async t => {
    fakeTimers(t);
    const h = setupRealAppWithRecorder(t, { emptyChunk });
    await armMic(h);
    h.result(h.recognizers[0], '半句草稿', false); enter(h.input);
    assert.equal(h.stream.requests.length, 0);
    finish(h, h.recognizers[0]); t.mock.timers.tick(20);
    const user = h.session.messages[0];
    assert.equal(h.stream.requests[0]?.prompt, expected);
    assert.equal(user.voiceKey, emptyChunk ? undefined : `user_${user.id}`);
    t.mock.timers.tick(2000); assert.equal(h.stream.requests.length, 1);
  });
}

for (const [name, fail, toast] of [
  ['no transcript', r => r.onend?.(), '没有识别到'],
  ['recognition error', r => { r.onerror?.({ error: 'network' }); r.onend?.(); }, '语音识别服务连不上'],
]) {
  test(`manual stop with ${name} releases recording before next typed send`, async t => {
    fakeTimers(t);
    const h = setupRealAppWithRecorder(t);
    await armMic(h); h.mic.click(); t.mock.timers.tick(20);
    fail(h.recognizers[0]);
    typeInto(h.input, '纯打字'); enter(h.input);
    assert.equal(h.toasts().filter(m => m.includes('没有识别到')).length, toast === '没有识别到' ? 1 : 0);
    assert.ok(h.toasts().some(m => m.includes(toast)));
    assert.equal(h.createdUrls.length, h.revokedUrls.length); assert.equal(h.session.messages[0].voiceKey, undefined);
  });
}

test('a double-click on the mic before the microphone opens raises no toast on later typing', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
  const h = setupRealAppWithRecorder(t);
  // A slow headset: getUserMedia resolves only after the round was already stopped.
  globalThis.navigator.mediaDevices.getUserMedia = () => new Promise((resolve) => setTimeout(() => {
    const track = { stopped: false, stop() { this.stopped = true; } };
    h.tracks.push(track);
    resolve({ getTracks: () => [track] });
  }, 50));
  h.mic.click();
  h.mic.click();
  h.recognizers[0].onend?.();
  t.mock.timers.tick(50);
  for (let i = 0; i < 4; i++) await Promise.resolve();
  assert.ok(h.tracks[0].stopped);
  assert.equal(h.recorders.length, 0);
  t.mock.timers.tick(1500);
  h.input.value = '你';
  h.input.dispatchEvent({ type: 'input' });
  assert.deepEqual(h.toasts(), []);
});

test('typing after a mic double-click while getUserMedia is still pending raises no toast', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
  const h = setupRealAppWithRecorder(t);
  globalThis.navigator.mediaDevices.getUserMedia = () => new Promise((resolve) => setTimeout(() => {
    const track = { stopped: false, stop() { this.stopped = true; } };
    h.tracks.push(track);
    resolve({ getTracks: () => [track] });
  }, 500));
  h.mic.click();
  h.mic.click();
  h.recognizers[0].onend?.();
  // User starts typing before the slow microphone finishes opening.
  h.input.value = '你';
  h.input.dispatchEvent({ type: 'input' });
  assert.deepEqual(h.toasts(), []);
  t.mock.timers.tick(500);
  for (let i = 0; i < 4; i++) await Promise.resolve();
  assert.ok(h.tracks[0].stopped);
  assert.equal(h.recorders.length, 0);
  assert.deepEqual(h.toasts(), []);
});

test('typing while listening then stopping the mic before getUserMedia resolves raises no toast', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout', 'setInterval'] });
  const h = setupRealAppWithRecorder(t);
  globalThis.navigator.mediaDevices.getUserMedia = () => new Promise((resolve) => setTimeout(() => {
    const track = { stopped: false, stop() { this.stopped = true; } };
    h.tracks.push(track);
    resolve({ getTracks: () => [track] });
  }, 500));
  h.mic.click();
  h.input.value = '你';
  h.input.dispatchEvent({ type: 'input' });
  h.mic.click();
  h.recognizers[0].onend?.();
  assert.deepEqual(h.toasts(), []);
  t.mock.timers.tick(500);
  for (let i = 0; i < 4; i++) await Promise.resolve();
  assert.ok(h.tracks[0].stopped);
  assert.equal(h.recorders.length, 0);
  assert.deepEqual(h.toasts(), []);
});

test('edited input is not overwritten by a later recognition result', async t => {
  fakeTimers(t);
  const h = setupRealAppWithRecorder(t);
  await armMic(h);
  h.result(h.recognizers[0], '识别原文', false); typeInto(h.input, '改过的文字');
  h.mic.click(); h.result(h.recognizers[0], '识别原文完整版', true); t.mock.timers.tick(2020);
  assert.equal(h.input.value, '改过的文字');
  enter(h.input);
  assert.equal(h.session.messages[0].content, '改过的文字'); assert.equal(h.session.messages[0].voiceKey, `user_${h.session.messages[0].id}`);
});

test('a final arriving after 1.4s still keeps its recording', async t => {
  fakeTimers(t);
  const h = setupRealAppWithRecorder(t);
  await armMic(h); h.mic.click(); t.mock.timers.tick(1420);
  assert.equal(h.revokedUrls.length, 0);
  h.result(h.recognizers[0], '迟来的一句', true); t.mock.timers.tick(2000); enter(h.input);
  assert.equal(h.session.messages[0].voiceKey, `user_${h.session.messages[0].id}`);
});

test('a manual stop after an interim keeps that recording when the draft is sent', async t => {
  fakeTimers(t);
  const h = setupRealAppWithRecorder(t);
  await armMic(h);
  h.result(h.recognizers[0], '半句草稿', false); h.mic.click(); h.recognizers[0].onend?.(); t.mock.timers.tick(1420);
  enter(h.input);
  assert.equal(h.session.messages[0].voiceKey, `user_${h.session.messages[0].id}`);
  assert.equal(h.toasts().some(m => m.includes('没有识别到')), false);
});

test('recording finishing after send attaches to that message and not a later typed send', async t => {
  fakeTimers(t);
  const h = setupRealAppWithRecorder(t, { asyncRecordStopMs: 50 });
  await armMic(h); h.mic.click(); h.result(h.recognizers[0], '第一句', true); enter(h.input);
  const first = h.session.messages[0];
  assert.equal(first.voiceKey, undefined);
  await endTurn(t, h.stream.requests[0], '', { error: '连接中断', errorCode: 'NETWORK_ERROR' });
  assert.equal(h.app.sendMessage('第二句'), true);
  t.mock.timers.tick(50);
  assert.equal(first.voiceKey, `user_${first.id}`); assert.equal(h.session.messages[1].voiceKey, undefined);
});

test('a mic refused on a LAN http address says why instead of asking for permission', t => {
  const h = setup(t, { syncEndOnStop: false }), errors = [];
  for (const secure of [false, true]) {
    globalThis.window.isSecureContext = secure;
    assert.equal(startListening({ onError: message => errors.push(message) }).ok, true);
    h.recognizers.at(-1).onerror({ error: 'not-allowed' });
  }
  delete globalThis.window.isSecureContext;
  assert.match(errors[0], /局域网地址（http）打开时，浏览器不允许使用麦克风/);
  assert.match(errors[1], /麦克风权限被拒绝/);
});
