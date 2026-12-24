// Shared fixtures for the jsA frontend tests.
import { createConversation } from '../../frontend/src/conversation.js';
import { fakeChatStream } from './chat_stream.mjs';
import { fakeDocument } from './adv_dom.mjs';

// A conversation controller over a fake chat stream that records saves, persists, cache fetches and audio calls.
export function conversationHarness({ voiceMode = false, takePendingVoice, fetchHistory, fetchAndCacheAudio = null } = {}) {
  const session = { id: 's', title: '新对话', settings: { temperature: 0.7, voiceProfileId: 3 }, messages: [] };
  const state = { activeId: 's', global: { voiceMode, ttsPreset: 'balanced' } };
  const stream = fakeChatStream(); let deleting = false;
  const saves = [], persisted = [], cached = [], recordings = [], blocked = [], audio = [], swaps = [], audioStore = new Map();
  let sequence = 0, currentVoice = null, control = null;
  const audioPlayer = {
    isPlaying: false, currentMsgId: null, paused: false,
    pause() { this.paused = true; }, resume() { this.paused = false; },
    interrupt(ms) { this.isPlaying = false; audio.push(['interrupt', ms]); },
  };
  const saveState = () => saves.push({ busy: conversation.busy, messages: structuredClone(session.messages) });
  const conversation = createConversation({
    state, getActive: () => session, getSession: id => id === session.id ? session : null,
    uid: prefix => `${prefix}_${++sequence}`, saveState,
    addMessage(role, content, _sessionId, extra) {
      const message = { id: `m_${++sequence}`, role, content, ts: Date.now(), ...extra };
      session.messages.push(message); session.title = content; saveState(); return message;
    },
    persistSession: async s => persisted.push(s.id), isSessionDeleting: () => deleting,
    audioStore, putCachedAudioBlob: (...args) => recordings.push(args), takePendingVoice,
    fetchAndCacheAudio: fetchAndCacheAudio || (async url => cached.push(url)), audioPlayer,
    getCurrentVoice: () => currentVoice,
    stopCurrentVoice: () => { currentVoice = null; audioPlayer.interrupt(40); },
    getAudioControl: () => control, onBlocked: reason => blocked.push(reason),
    fetch: (url, options) => !/\/(swap-reply|take-back|lines\/\d+)$/.test(url) ? stream.fetch(url, options)
      : new Promise(resolve => swaps.push({ url, options, answer: (status, body) => resolve(Response.json(body, { status })) })),
    ...(fetchHistory ? { fetchHistory } : {}),
  });
  return { conversation, session, state, stream, saves, persisted, cached, recordings, blocked, swaps, audio, audioPlayer, audioStore,
    get voice() { return currentVoice; }, set control(value) { control = value; }, setDeleting: value => { deleting = value; } };
}

// A provider settings controller on a fresh fake document. `fields` maps element id to tag (or lists ids of divs);
// `before(dom)` runs before the controller is created. Restores document, fetch and confirm afterwards.
export async function providerSettingsForm(t, { fetch, fields, options = {}, confirm, toastRoot = false, before }) {
  const prev = [globalThis.document, globalThis.fetch, globalThis.confirm];
  const doc = fakeDocument();
  globalThis.document = doc;
  let toasts = null;
  if (toastRoot) {
    toasts = doc.createElement('div');
    toasts.id = 'toastRoot';
    doc.body.appendChild(toasts);
  }
  globalThis.fetch = fetch;
  if (confirm) globalThis.confirm = confirm;
  const { createProviderSettingsController } = await import('../../frontend/src/controllers/provider_settings.js');
  const entries = Array.isArray(fields) ? fields.map(id => [id, 'div']) : Object.entries(fields);
  const dom = Object.fromEntries(entries.map(([id, tag]) => [id, doc.createElement(tag)]));
  before?.(dom);
  const controller = createProviderSettingsController(dom, options);
  t.after(() => {
    controller.dispose();
    for (const toast of toasts?.children || []) clearTimeout(toast._timer);
    [globalThis.document, globalThis.fetch, globalThis.confirm] = prev;
  });
  return { doc, dom, controller, toastRoot: toasts };
}
