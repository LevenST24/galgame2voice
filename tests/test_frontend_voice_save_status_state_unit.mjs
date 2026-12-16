import test from 'node:test';
import assert from 'node:assert/strict';

import { state, loadState, DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import {
  initVoiceSettings,
  disposeVoiceSettings,
  fetchVoiceProfiles,
} from '../frontend/src/controllers/voice_settings.js';

const storage = new Map();
globalThis.localStorage = {
  getItem: (key) => storage.get(key) ?? null,
  setItem: (key, value) => storage.set(key, value),
  removeItem: (key) => storage.delete(key),
};
if (!globalThis.navigator) {
  globalThis.navigator = { userAgent: 'node-test' };
}

function makeElement(value = '') {
  const listeners = {};
  return {
    value,
    disabled: false,
    textContent: '',
    children: [],
    style: { setProperty() {} },
    dataset: {},
    innerHTML: '',
    addEventListener(name, handler) {
      (listeners[name] ||= []).push(handler);
    },
    removeEventListener(name, handler) {
      if (!listeners[name]) return;
      listeners[name] = listeners[name].filter((h) => h !== handler);
    },
    async fire(name) {
      for (const handler of listeners[name] || []) {
        await handler();
      }
    },
    async click() {
      if (!this.disabled) await this.fire('click');
    },
    appendChild(child) {
      this.children.push(child);
    },
    append(...nodes) {
      this.children.push(...nodes);
    },
    querySelectorAll: () => [],
    remove() {},
    classList: { contains: () => false, toggle() {}, add() {}, remove() {} },
  };
}

globalThis.document = {
  getElementById: () => null,
  createElement: () => makeElement(),
};

const jsonResponse = (data, status = 200) => ({
  ok: status < 400,
  status,
  json: async () => data,
});

function setupVoiceSettings(callbacks = {}) {
  storage.clear();
  loadState();
  const first = {
    id: 'sess-1',
    title: 'Session One',
    settings: { ...DEFAULT_SESSION_SETTINGS, voiceProfileId: 1 },
    messages: [],
  };
  const second = {
    id: 'sess-2',
    title: 'Session Two',
    settings: { ...DEFAULT_SESSION_SETTINGS, voiceProfileId: 2 },
    messages: [],
  };
  state.sessions = [first, second];
  state.activeId = first.id;

  const dom = Object.fromEntries(
    Object.entries({
      sCvName: '',
      sCvGpt: '',
      sCvSovits: '',
      sCvRef: '',
      sCvPromptText: '',
      sCvLang: 'ja',
      sCvCreate: '',
      sVoice: '1',
      sVoiceRescan: '',
      sSave: '',
      sReset: '',
      sSystem: 'Original prompt',
      sTemp: '0.7',
      sTopP: '1',
      sMaxTokens: '1024',
      sFreq: '0',
      sPres: '0',
      sCtx: '20',
      sAiAdaptiveVoice: 'true',
      sTtsSpeed: '1',
      sTtsTopK: '15',
      sTtsTopP: '1',
      sTtsTemp: '1',
      sTitle: 'Session One',
    }).map(([name, val]) => [name, makeElement(val)])
  );

  initVoiceSettings(dom, callbacks);
  return { first, second, dom };
}

test('pending state: sSave is disabled while save is in flight and re-enabled in finally', async () => {
  let resolveRefresh;
  const refreshPromise = new Promise((resolve) => {
    resolveRefresh = resolve;
  });
  const { dom } = setupVoiceSettings({
    waitForSessionRefresh: () => refreshPromise,
  });

  let saveCalls = 0;
  globalThis.fetch = async (url, options) => {
    if (url === '/api/chat/sessions' && options?.method === 'PUT') {
      saveCalls += 1;
    }
    return jsonResponse({});
  };

  const pendingSave = dom.sSave.fire('click');
  assert.equal(dom.sSave.disabled, true);

  // Duplicate click while disabled must be ignored.
  await dom.sSave.click();
  assert.equal(saveCalls, 0);

  resolveRefresh();
  await pendingSave;
  assert.equal(dom.sSave.disabled, false);
  disposeVoiceSettings();
});

test('error state: invalid maxTokens aborts save and re-enables sSave', async () => {
  const { dom } = setupVoiceSettings();
  dom.sMaxTokens.value = '8'; // below minimum 16

  let fetchCalled = false;
  globalThis.fetch = async () => {
    fetchCalled = true;
    return jsonResponse({});
  };

  await dom.sSave.fire('click');
  assert.equal(fetchCalled, false);
  assert.equal(dom.sSave.disabled, false);
  disposeVoiceSettings();
});

test('error state: removed active session aborts save cleanly', async () => {
  let resolveRefresh;
  const { first, dom } = setupVoiceSettings({
    waitForSessionRefresh: () => new Promise((resolve) => { resolveRefresh = resolve; }),
  });

  let fetchCalled = false;
  globalThis.fetch = async () => {
    fetchCalled = true;
    return jsonResponse({});
  };

  const pending = dom.sSave.fire('click');
  state.sessions = state.sessions.filter((s) => s.id !== first.id);
  resolveRefresh();
  await pending;

  assert.equal(fetchCalled, false);
  assert.equal(dom.sSave.disabled, false);
  disposeVoiceSettings();
});

test('stale-response: prompt PUT failure preserves edited sSystem value and re-enables sSave', async () => {
  const { dom } = setupVoiceSettings();
  globalThis.fetch = async (url, options) => {
    if (url === '/api/voice/profiles') {
      return jsonResponse({
        profiles: [{ id: 1, name: 'CharA', system_prompt: 'Old prompt' }],
      });
    }
    if (url === '/api/characters/1/system-prompt' && options?.method === 'PUT') {
      return jsonResponse({ detail: 'disk full' }, 500);
    }
    return jsonResponse({});
  };

  await fetchVoiceProfiles();
  dom.sSystem.value = 'Edited prompt that fails';
  await dom.sSave.fire('click');

  assert.equal(dom.sSystem.value, 'Edited prompt that fails');
  assert.equal(dom.sSave.disabled, false);
  disposeVoiceSettings();
});
