import assert from 'node:assert/strict';
import test from 'node:test';
import { state, loadState, DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import * as voiceSettings from '../frontend/src/controllers/voice_settings.js';
import * as voiceCatalog from '../frontend/src/controllers/voice_catalog.js';
import * as voiceCustom from '../frontend/src/controllers/voice_custom.js';
import * as charImportUi from '../frontend/src/controllers/character_import_ui.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

const EXPECTED_FACADE_EXPORTS = [
  'FIRST_USE_VOICE_HINT',
  'invalidateScannedModels',
  'invalidateEngineDirectoryScan',
  'initVoiceSettings',
  'getActiveProfileId',
  'getVoiceProfiles',
  'cancelSessionSettingsLoad',
  'ensureSessionVoiceSelect',
  'openSessionSettings',
  'fetchVoiceProfiles',
  'ensureSessionVoice',
  'retryFailedSessionVoice',
  'loadSessionVoiceSelect',
  'populateScanOptions',
  'createCustomVoice',
  'handleRescanCharacters',
  'askOwnVoiceSameName',
  'formatRedeemProgress',
  'deleteVoiceProfile',
];

function createTrackableElement(doc, tag = 'div', value = '') {
  const el = doc.createElement(tag);
  el.value = value;
  el.min = '0';
  el.max = '2';
  el.addedCount = 0;
  el.removedCount = 0;
  const origAdd = el.addEventListener.bind(el);
  const origRemove = el.removeEventListener.bind(el);
  el.addEventListener = (type, fn, opts) => {
    el.addedCount += 1;
    return origAdd(type, fn, opts);
  };
  el.removeEventListener = (type, fn, opts) => {
    el.removedCount += 1;
    return origRemove(type, fn, opts);
  };
  return el;
}

function buildVoiceDom(doc) {
  const dom = {
    sessionModal: createTrackableElement(doc, 'div'),
    sVoiceDropOverlay: createTrackableElement(doc, 'div'),
    sTitle: createTrackableElement(doc, 'input', 'Test Session'),
    smTitle: createTrackableElement(doc, 'span'),
    sVoice: createTrackableElement(doc, 'select', ''),
    sVoiceActive: createTrackableElement(doc, 'div'),
    sVoiceImport: createTrackableElement(doc, 'button'),
    sVoiceImportFolder: createTrackableElement(doc, 'button'),
    sVoiceImportZipInput: createTrackableElement(doc, 'input'),
    sVoiceImportDirInput: createTrackableElement(doc, 'input'),
    sVoiceRedeem: createTrackableElement(doc, 'button'),
    sVoiceRedeemPanel: createTrackableElement(doc, 'div'),
    sVoiceRedeemCode: createTrackableElement(doc, 'input', ''),
    sVoiceRedeemQuery: createTrackableElement(doc, 'button'),
    sVoiceRedeemStatus: createTrackableElement(doc, 'div'),
    sVoiceRedeemList: createTrackableElement(doc, 'div'),
    sVoiceRescan: createTrackableElement(doc, 'button'),
    sVoiceDelete: createTrackableElement(doc, 'button'),
    sCustomVoiceBox: createTrackableElement(doc, 'div'),
    sCvName: createTrackableElement(doc, 'input', ''),
    sCvGpt: createTrackableElement(doc, 'select', ''),
    sCvSovits: createTrackableElement(doc, 'select', ''),
    sCvRef: createTrackableElement(doc, 'select', ''),
    sCvPromptText: createTrackableElement(doc, 'input', ''),
    sCvLang: createTrackableElement(doc, 'select', 'ja'),
    sCvCreate: createTrackableElement(doc, 'button'),
    sSystem: createTrackableElement(doc, 'textarea', ''),
    sAiAdaptiveVoice: createTrackableElement(doc, 'select', 'true'),
    sAiAdaptiveVoiceHint: createTrackableElement(doc, 'div'),
    sTemp: createTrackableElement(doc, 'input', '0.7'),
    sTopP: createTrackableElement(doc, 'input', '1'),
    sFreq: createTrackableElement(doc, 'input', '0'),
    sPres: createTrackableElement(doc, 'input', '0'),
    sCtx: createTrackableElement(doc, 'input', '20'),
    sMaxTokens: createTrackableElement(doc, 'input', '1024'),
    sTtsSpeed: createTrackableElement(doc, 'input', '1'),
    sTtsTopK: createTrackableElement(doc, 'input', '15'),
    sTtsTopP: createTrackableElement(doc, 'input', '1'),
    sTtsTemp: createTrackableElement(doc, 'input', '1'),
    sTempVal: createTrackableElement(doc, 'span'),
    sTopPVal: createTrackableElement(doc, 'span'),
    sFreqVal: createTrackableElement(doc, 'span'),
    sPresVal: createTrackableElement(doc, 'span'),
    sCtxVal: createTrackableElement(doc, 'span'),
    sTtsSpeedVal: createTrackableElement(doc, 'span'),
    sTtsTopKVal: createTrackableElement(doc, 'span'),
    sTtsTopPVal: createTrackableElement(doc, 'span'),
    sTtsTempVal: createTrackableElement(doc, 'span'),
    sReset: createTrackableElement(doc, 'button'),
    sSave: createTrackableElement(doc, 'button'),
  };
  const closeBtn = createTrackableElement(doc, 'button');
  closeBtn.setAttribute('data-close', '');
  dom.sessionModal.appendChild(closeBtn);
  dom.closeBtn = closeBtn;
  dom.sVoiceRedeemPanel.classList.add('hidden');
  dom.sVoiceDropOverlay.classList.add('hidden');
  return dom;
}

test('voice_settings.js preserves all 19 backwards-compatible exports plus disposeVoiceSettings and delegates to submodules', () => {
  for (const name of EXPECTED_FACADE_EXPORTS) {
    assert.ok(name in voiceSettings, `missing export ${name} from voice_settings.js`);
    if (name === 'FIRST_USE_VOICE_HINT') {
      assert.equal(typeof voiceSettings[name], 'string');
      assert.ok(voiceSettings[name].length > 0);
    } else {
      assert.equal(typeof voiceSettings[name], 'function', `${name} must be a function`);
    }
  }
  assert.equal(typeof voiceSettings.disposeVoiceSettings, 'function');

  // Submodules own the domain helpers and factories directly
  assert.equal(voiceSettings.FIRST_USE_VOICE_HINT, voiceCatalog.FIRST_USE_VOICE_HINT);
  assert.equal(typeof voiceCatalog.createVoiceCatalog, 'function');
  assert.equal(voiceSettings.askOwnVoiceSameName, voiceCustom.askOwnVoiceSameName);
  assert.equal(typeof voiceCustom.createVoiceCustom, 'function');
  assert.equal(voiceSettings.formatRedeemProgress, charImportUi.formatRedeemProgress);
  assert.equal(typeof charImportUi.createCharacterImportUi, 'function');
});

test('re-initializing initVoiceSettings on the same DOM disposes previous listeners without duplicate bindings', async (t) => {
  const saved = {
    document: globalThis.document,
    localStorage: globalThis.localStorage,
    fetch: globalThis.fetch,
    window: globalThis.window,
  };
  const storage = new Map();
  globalThis.localStorage = {
    getItem: (k) => storage.get(k) ?? null,
    setItem: (k, v) => storage.set(k, v),
  };
  const doc = fakeDocument();
  globalThis.document = doc;
  globalThis.window = { confirm: () => true };

  let rescanCalls = 0;
  let saveCalls = 0;
  let closeCalls = 0;
  globalThis.fetch = async (url, options = {}) => {
    if (url === '/api/characters/rescan' && options.method === 'POST') {
      rescanCalls += 1;
      return { ok: true, status: 200, json: async () => ({ discovered_count: 1 }) };
    }
    if (url === '/api/voice/profiles') {
      return { ok: true, status: 200, json: async () => ({ profiles: [], active_profile_id: null }) };
    }
    if (url === '/api/chat/sessions') {
      saveCalls += 1;
      return { ok: true, status: 200, json: async () => ({}) };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };

  t.after(() => {
    voiceSettings.disposeVoiceSettings();
    Object.assign(globalThis, saved);
  });

  loadState();
  state.sessions = [{ id: 's1', title: 'Test', settings: { ...DEFAULT_SESSION_SETTINGS }, messages: [] }];
  state.activeId = 's1';

  const dom = buildVoiceDom(doc);
  const first = voiceSettings.initVoiceSettings(dom, { closeModal: () => { closeCalls += 1; } });
  assert.equal(typeof first?.dispose, 'function');

  // Re-init twice more on the exact same DOM
  voiceSettings.initVoiceSettings(dom, { closeModal: () => { closeCalls += 1; } });
  const handle = voiceSettings.initVoiceSettings(dom, { closeModal: () => { closeCalls += 1; } });

  // Every control must fire exactly once per event (never 3x)
  dom.sVoiceRedeem.click();
  assert.equal(dom.sVoiceRedeemPanel.classList.contains('hidden'), false, 'redeem panel toggled once');

  dom.closeBtn.click();
  assert.equal(closeCalls, 1, 'modal close callback fired exactly once');

  dom.sVoiceRescan.click();
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(rescanCalls, 1, 'rescan fired exactly once per click');

  dom.sSave.click();
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(saveCalls, 1, 'session save fired exactly once per click');
  assert.equal(closeCalls, 2, 'successful save closed the modal once');

  // Active listener counts on every tracked element should match a single binding
  assert.equal(dom.sSave.listeners.get('click')?.size, 1);
  assert.equal(dom.sReset.listeners.get('click')?.size, 1);
  assert.equal(dom.sVoice.listeners.get('change')?.size, 1);
  assert.equal(dom.sVoiceRescan.listeners.get('click')?.size, 1);
  assert.equal(dom.sVoiceDelete.listeners.get('click')?.size, 1);
  assert.equal(dom.sCvCreate.listeners.get('click')?.size, 1);
  assert.equal(dom.sVoiceRedeem.listeners.get('click')?.size, 1);
  assert.equal(dom.sTemp.listeners.get('input')?.size, 1);
  assert.equal(dom.sTtsSpeed.listeners.get('input')?.size, 2); // syncRangeLabels + markTtsSpeedDirty
  assert.equal(dom.sessionModal.listeners.get('drop')?.size, 1);

  // Explicit dispose removes every listener cleanly and clears drag overlay
  dom.sVoiceDropOverlay.classList.remove('hidden');
  handle.dispose();
  assert.equal(dom.sVoiceDropOverlay.classList.contains('hidden'), true);
  assert.equal(dom.sSave.listeners.get('click')?.size, 0);
  assert.equal(dom.sVoice.listeners.get('change')?.size, 0);
  assert.equal(dom.sVoiceRescan.listeners.get('click')?.size, 0);
  assert.equal(dom.sTtsSpeed.listeners.get('input')?.size, 0);
  assert.equal(dom.sessionModal.listeners.get('drop')?.size, 0);
  assert.equal(dom.closeBtn.listeners.get('click')?.size, 0);

  // Clicking after dispose triggers nothing
  dom.closeBtn.click();
  assert.equal(closeCalls, 2);

  // Double dispose is idempotent
  handle.dispose();
});

test('disposeVoiceSettings tolerates minimal DOM mocks without removeEventListener', () => {
  const mockBtn = { addEventListener() {}, disabled: false };
  voiceSettings.initVoiceSettings({ sSave: mockBtn, sVoiceRescan: mockBtn });
  assert.doesNotThrow(() => voiceSettings.disposeVoiceSettings());
});
