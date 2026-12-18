import assert from 'node:assert/strict';
import test from 'node:test';

function makeElement(tagName = 'div', initial = {}) {
  const listeners = new Map();
  const classes = new Set(initial.classes || []);
  const children = [];
  const styleProps = new Map();
  const el = {
    tagName: tagName.toUpperCase(),
    value: '',
    textContent: '',
    innerHTML: '',
    placeholder: '',
    hidden: false,
    disabled: false,
    min: '0',
    max: '1',
    children,
    options: children,
    style: {
      setProperty: (k, v) => styleProps.set(k, v),
      getPropertyValue: (k) => styleProps.get(k) || '',
    },
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
      toggle: (c, force) => {
        if (force === undefined) {
          if (classes.has(c)) classes.delete(c);
          else classes.add(c);
        } else if (force) {
          classes.add(c);
        } else {
          classes.delete(c);
        }
      },
    },
    appendChild(child) {
      children.push(child);
      return child;
    },
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, new Set());
      listeners.get(type).add(fn);
    },
    removeEventListener(type, fn) {
      listeners.get(type)?.delete(fn);
    },
    dispatch(type, event = {}) {
      for (const fn of listeners.get(type) || []) fn(event);
    },
    listenerCount(type) {
      return listeners.get(type)?.size || 0;
    },
    ...initial,
  };
  return el;
}

function setupGlobals() {
  const prevDoc = globalThis.document;
  const prevWin = globalThis.window;
  const prevFetch = globalThis.fetch;
  const prevStorage = globalThis.localStorage;

  const storeMap = new Map();
  globalThis.localStorage = {
    getItem: (k) => (storeMap.has(k) ? storeMap.get(k) : null),
    setItem: (k, v) => { storeMap.set(k, String(v)); },
    removeItem: (k) => { storeMap.delete(k); },
    clear: () => { storeMap.clear(); },
  };
  globalThis.document = {
    hidden: false,
    createElement: (tag) => makeElement(tag),
    getElementById: () => null,
    addEventListener() {},
    removeEventListener() {},
  };
  globalThis.window = {
    location: { hostname: '127.0.0.1' },
    addEventListener() {},
    removeEventListener() {},
  };

  return {
    restore() {
      globalThis.document = prevDoc;
      globalThis.window = prevWin;
      globalThis.fetch = prevFetch;
      globalThis.localStorage = prevStorage;
    },
  };
}

test('serverMessage and rescanServerMessage filter Chinese errors from raw English/OS errors', async () => {
  const env = setupGlobals();
  try {
    const { serverMessage, rescanServerMessage } = await import(
      '../frontend/src/controllers/voice_catalog.js'
    );

    assert.equal(serverMessage(null), '');
    assert.equal(serverMessage({ data: { detail: 'Connection refused' } }), '');
    assert.equal(serverMessage({ data: { detail: '模型文件不存在' } }), '模型文件不存在');

    assert.equal(rescanServerMessage({ data: { detail: '扫描角色包失败: 权限不足' } }), '扫描角色包失败：权限不足');
    assert.equal(rescanServerMessage({ data: { detail: '扫描角色包失败：Errno 2 No such file' } }), '');
    assert.equal(rescanServerMessage({ data: { detail: '普通中文错误' } }), '普通中文错误');
  } finally {
    env.restore();
  }
});

test('createVoiceCatalog handles initial selection, active hint, switch guards, and unavailable fallback', async () => {
  const env = setupGlobals();
  try {
    const {
      createVoiceCatalog,
      FIRST_USE_VOICE_HINT,
      VOICE_LIST_UNAVAILABLE,
    } = await import('../frontend/src/controllers/voice_catalog.js');

    const sVoice = makeElement('select');
    const sVoiceActive = makeElement('div');
    const sVoiceImport = makeElement('button');
    let syncCustomCalled = 0;

    const catalog = createVoiceCatalog({
      dom: { sVoice, sVoiceActive, sVoiceImport },
      callbacks: {},
      syncCustomVoiceBox: () => { syncCustomCalled += 1; },
      syncVoiceDeleteButton: () => {},
      applyProfilePromptToField: () => {},
      invalidateScannedModels: () => {},
      populateScanOptions: () => {},
      isSessionModalOpen: () => true,
      isImporting: () => false,
    });

    // syncInitialSessionVoiceSelection adds temporary #id option when missing
    catalog.syncInitialSessionVoiceSelection({ settings: { voiceProfileId: 42 } });
    assert.equal(sVoice.value, '42');
    assert.equal(sVoice.children.length, 1);
    assert.equal(sVoice.children[0].value, '42');
    assert.equal(sVoice.children[0].textContent, '#42');
    assert.equal(syncCustomCalled, 1);

    // updateVoiceActiveHint shows FIRST_USE_VOICE_HINT when no profiles and no bound voice
    catalog.updateVoiceActiveHint({ settings: {} });
    assert.equal(sVoiceActive.textContent, FIRST_USE_VOICE_HINT);
    assert.equal(sVoiceImport.classList.contains('primary'), true);

    // Failed profile fetch keeps existing bound option '42' or uses VOICE_LIST_UNAVAILABLE
    globalThis.fetch = async () => {
      throw new Error('network error');
    };
    await catalog.loadSessionVoiceSelect({ id: 's1', settings: { voiceProfileId: 42 } });
    assert.equal(sVoice.value, '42');
    assert.equal(VOICE_LIST_UNAVAILABLE, '__unavailable__');

    catalog.reset();
    assert.equal(catalog.getActiveProfileId(), null);
  } finally {
    env.restore();
  }
});

test('initVoiceSettingsController and openSessionModal sync adaptive voice controls and dispose cleanly', async () => {
  const env = setupGlobals();
  try {
    const { state } = await import('../frontend/src/store.js');
    const {
      initVoiceSettings,
      openSessionSettings,
      disposeVoiceSettings,
    } = await import('../frontend/src/controllers/voice_settings.js');

    state.sessions = [
      {
        id: 'sess-1',
        title: 'Test Session',
        settings: {
          temperature: 0.8,
          topP: 0.9,
          maxTokens: 1024,
          frequencyPenalty: 0.2,
          presencePenalty: 0.1,
          contextWindow: 12,
          aiAdaptiveVoice: true,
          ttsSpeed: 1.1,
          ttsTopK: 15,
          ttsTopP: 0.85,
          ttsTemp: 0.75,
        },
      },
    ];
    state.activeId = 'sess-1';

    const dom = {
      sessionModal: makeElement('div'),
      sTitle: makeElement('input'),
      sVoice: makeElement('select'),
      sSystem: makeElement('textarea'),
      sTemp: makeElement('input', { min: '0', max: '2' }),
      sTempVal: makeElement('span'),
      sTopP: makeElement('input', { min: '0', max: '1' }),
      sTopPVal: makeElement('span'),
      sMaxTokens: makeElement('input'),
      sFreq: makeElement('input', { min: '-2', max: '2' }),
      sFreqVal: makeElement('span'),
      sPres: makeElement('input', { min: '-2', max: '2' }),
      sPresVal: makeElement('span'),
      sCtx: makeElement('input', { min: '1', max: '50' }),
      sCtxVal: makeElement('span'),
      sAiAdaptiveVoice: makeElement('select'),
      sAiAdaptiveVoiceHint: makeElement('div'),
      sTtsSpeed: makeElement('input', { min: '0.5', max: '2' }),
      sTtsSpeedVal: makeElement('span'),
      sTtsTopK: makeElement('input', { min: '1', max: '50' }),
      sTtsTopKVal: makeElement('span'),
      sTtsTopP: makeElement('input', { min: '0', max: '1' }),
      sTtsTopPVal: makeElement('span'),
      sTtsTemp: makeElement('input', { min: '0', max: '1' }),
      sTtsTempVal: makeElement('span'),
    };

    let modalOpened = 0;
    globalThis.fetch = async () => new Response(JSON.stringify({ profiles: [], active_id: null }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });

    initVoiceSettings(dom, {
      openModal: () => { modalOpened += 1; },
    });

    assert.equal(dom.sAiAdaptiveVoice.listenerCount('change'), 1);

    await openSessionSettings();
    assert.equal(modalOpened, 1);
    assert.equal(dom.sTitle.value, 'Test Session');
    assert.equal(dom.sAiAdaptiveVoice.value, 'true');
    assert.equal(dom.sTtsSpeed.disabled, true);
    assert.match(dom.sAiAdaptiveVoiceHint.textContent, /自动模式/);

    // Switching to fixed mode enables TTS sliders
    dom.sAiAdaptiveVoice.value = 'false';
    dom.sAiAdaptiveVoice.dispatch('change');
    assert.equal(dom.sTtsSpeed.disabled, false);
    assert.match(dom.sAiAdaptiveVoiceHint.textContent, /固定参数模式/);

    disposeVoiceSettings();
    assert.equal(dom.sAiAdaptiveVoice.listenerCount('change'), 0);
  } finally {
    env.restore();
  }
});
