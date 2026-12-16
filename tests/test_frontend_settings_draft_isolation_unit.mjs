import assert from 'node:assert/strict';
import test from 'node:test';
import { createSettingsCenter } from '../frontend/src/controllers/settings_center.js';
import { createSettingsDraftStore } from '../frontend/src/controllers/settings_draft_store.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

if (typeof globalThis.navigator === 'undefined') {
  globalThis.navigator = { clipboard: { writeText: async () => {} } };
}

function buildSettingsDom(doc) {
  const globalModal = doc.createElement('div');
  globalModal.id = 'globalSettingsModal';
  const globalDialog = doc.createElement('div');
  globalDialog.className = 'modal';
  const globalFoot = doc.createElement('div');
  globalFoot.className = 'modal-foot';
  const gpSession = doc.createElement('div');
  gpSession.id = 'gp-session';
  globalDialog.appendChild(gpSession);
  globalDialog.appendChild(globalFoot);
  globalModal.appendChild(globalDialog);
  const origQuerySelector = globalModal.querySelector.bind(globalModal);
  globalModal.querySelector = (selector) => (
    selector === ':scope > .modal > .modal-foot' ? globalFoot : origQuerySelector(selector)
  );

  const sessionModal = doc.createElement('div');
  sessionModal.id = 'sessionSettingsModal';
  sessionModal.className = 'overlay';
  const sDialog = doc.createElement('div');
  sDialog.className = 'modal';
  sDialog.setAttribute('role', 'dialog');
  sDialog.setAttribute('aria-modal', 'true');
  sDialog.setAttribute('aria-label', 'Session Settings');
  const sHead = doc.createElement('div');
  sHead.className = 'modal-head';
  const sFoot = doc.createElement('div');
  sFoot.className = 'modal-foot';
  sDialog.appendChild(sHead);
  sDialog.appendChild(sFoot);
  sessionModal.appendChild(sDialog);

  doc.body.appendChild(globalModal);
  doc.body.appendChild(sessionModal);

  return {
    globalModal,
    sessionModal,
    sReset: doc.createElement('button'),
    sSave: doc.createElement('button'),
    gResetBtn: doc.createElement('button'),
    gTgSave: doc.createElement('button'),
  };
}

test('createSettingsCenter isolates cancel/revert flows across tab switches', () => {
  const prevDoc = globalThis.document;
  const doc = fakeDocument();
  globalThis.document = doc;
  try {
    const dom = buildSettingsDom(doc);
    const events = [];
    const center = createSettingsCenter({
      dom,
      openCenter: () => {},
      getExperience: () => ({
        open: () => events.push('experience.open'),
        close: (opts) => events.push(['experience.close', Boolean(opts?.revert)]),
        save: async () => {},
      }),
      getSession: () => ({ id: 's1' }),
      loadSession: () => events.push('session.load'),
      cancelSession: () => events.push('session.cancel'),
      ensureSessionVoiceSelect: () => {},
    });

    center.select('experience');
    assert.deepEqual(events, [['experience.close', true], 'experience.open']);

    events.length = 0;
    center.select('inference');
    assert.deepEqual(events, [['experience.close', true]]);

    events.length = 0;
    center.select('session');
    assert.deepEqual(events, [['experience.close', true], 'session.load']);

    events.length = 0;
    center.select('inference');
    assert.deepEqual(events, [['experience.close', true], 'session.cancel']);
  } finally {
    globalThis.document = prevDoc;
  }
});

test('createSettingsDraftStore isolates autosave, newer dirty edits, and stale revisions', async () => {
  const toasts = [];
  let dirty = true;
  let dirDirty = true;
  let coordinatorRevision = 1;
  let dirSaveCalls = 0;
  let clearedRevision = null;

  const store = createSettingsDraftStore({
    isConfigSaving: () => false,
    getProviderController: () => null,
    isConfigLoaded: () => true,
    showToast: (msg, type) => toasts.push({ msg, type }),
    reloadConfig: () => {},
    getEngineDirectory: () => ({
      isDirty: () => dirDirty,
      async save() {
        dirSaveCalls += 1;
        return true;
      },
    }),
    getCoordinatorRevision: () => coordinatorRevision,
    setConfigSaving: () => {},
    getConfigRevision: () => 5,
    readConfigPayload: () => ({ audio_retention_minutes: 30 }),
    runSettingsMutation: async (op) => op(async () => ({})),
    clearConfigDirtyIfUnchanged: (rev) => {
      clearedRevision = rev;
    },
    isConfigDirty: () => dirty,
    refreshTelemetry: () => {},
  });

  // Autosave must not touch dirty engine directory and stays quiet when config is still dirty.
  const autoResult = await store.commitAll({ autosave: true });
  assert.equal(autoResult, 'saved');
  assert.equal(dirSaveCalls, 0);
  assert.equal(clearedRevision, 5);
  assert.deepEqual(toasts, []);

  // Manual save when a newer edit keeps config dirty reports partial save.
  const manualResult = await store.commitAll({ autosave: false });
  assert.equal(manualResult, 'saved');
  assert.equal(dirSaveCalls, 1);
  assert.deepEqual(toasts, [{ msg: '之前的配置已保存；当前修改尚未保存。', type: 'success' }]);

  // Stale coordinator revision (e.g. tab/modal reset mid-save) aborts without clearing dirty.
  toasts.length = 0;
  clearedRevision = null;
  const staleStore = createSettingsDraftStore({
    isConfigSaving: () => false,
    getProviderController: () => null,
    isConfigLoaded: () => true,
    showToast: (msg, type) => toasts.push({ msg, type }),
    reloadConfig: () => {},
    getEngineDirectory: () => null,
    getCoordinatorRevision: () => coordinatorRevision,
    setConfigSaving: () => {},
    getConfigRevision: () => 6,
    readConfigPayload: () => ({ audio_retention_minutes: 30 }),
    runSettingsMutation: async (op) => op(async () => {
      coordinatorRevision += 1;
      return {};
    }),
    clearConfigDirtyIfUnchanged: (rev) => {
      clearedRevision = rev;
    },
    isConfigDirty: () => true,
    refreshTelemetry: () => {},
  });

  const staleResult = await staleStore.commitAll();
  assert.equal(staleResult, 'stale');
  assert.equal(clearedRevision, null);
  assert.deepEqual(toasts, []);
});
