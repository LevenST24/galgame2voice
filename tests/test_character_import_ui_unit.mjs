import test from 'node:test';
import assert from 'node:assert/strict';

import {
  createCharacterImportUi,
  formatRedeemProgress,
} from '../frontend/src/controllers/character_import_ui.js';

function createClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...cls) => cls.forEach((c) => set.add(c)),
    remove: (...cls) => cls.forEach((c) => set.delete(c)),
    toggle: (c, force) => {
      if (force === undefined) {
        if (set.has(c)) set.delete(c);
        else set.add(c);
      } else if (force) {
        set.add(c);
      } else {
        set.delete(c);
      }
    },
    contains: (c) => set.has(c),
  };
}

function createSharedMock(overrides = {}) {
  const dom = {
    sVoiceImport: { disabled: false, textContent: '导入角色包' },
    sVoiceImportFolder: { disabled: false },
    sVoiceRedeem: { disabled: false },
    sVoiceRedeemQuery: { disabled: false },
    sVoiceRescan: { disabled: false },
    sVoiceRedeemPanel: { classList: createClassList(['hidden']) },
    sVoiceRedeemCode: { value: '', focused: false, focus() { this.focused = true; } },
    sVoiceRedeemStatus: { textContent: '' },
    sVoiceRedeemList: { innerHTML: '', children: [], appendChild(c) { this.children.push(c); } },
    sVoiceImportZipInput: { files: [], value: '', clicked: false, click() { this.clicked = true; } },
    sVoiceImportDirInput: { files: [], value: '', clicked: false, click() { this.clicked = true; } },
    sVoiceDropOverlay: { classList: createClassList(['hidden']) },
    sessionModal: { hidden: false, classList: createClassList([]) },
    ...overrides.dom,
  };
  return {
    dom,
    callbacks: {},
    isSessionModalOpen: () => false,
    invalidateScannedModels: () => {},
    handleVoiceSelectionChange: () => {},
    syncCustomVoiceBox: () => {},
    ...overrides,
  };
}

test('formatRedeemProgress: handles import, unknown, and download unit scaling/clamping', () => {
  assert.equal(formatRedeemProgress({ phase: 'import' }), '正在导入…');
  assert.equal(formatRedeemProgress({ phase: 'idle' }), '');
  assert.equal(formatRedeemProgress({ phase: 'download', done: 500, total: 1000, name: 'Test' }), '正在下载「Test」… 50%（500 / 1000 B）');
  assert.equal(formatRedeemProgress({ phase: 'download', done: 1024, total: 2048, name: 'K' }), '正在下载「K」… 50%（1.0 / 2.0 KB）');
  assert.equal(formatRedeemProgress({ phase: 'download', done: 2 * 1024 ** 2, total: 1024 ** 2, name: 'M' }), '正在下载「M」… 100%（2.0 / 1.0 MB）');
  assert.equal(formatRedeemProgress({ phase: 'download', done: 0, total: 0 }), '正在下载「」… 0%（0 / 0 B）');
});

function withFakeDocument(t) {
  const origDoc = globalThis.document;
  globalThis.document = {
    getElementById: () => null,
    createElement: () => ({
      className: '',
      textContent: '',
      style: {},
      classList: createClassList(),
      appendChild() {},
      addEventListener() {},
      setAttribute() {},
      remove() {},
    }),
    body: { appendChild() {} },
  };
  t.after(() => { globalThis.document = origDoc; });
}

test('createCharacterImportUi: bindListeners, keydown filtering, and empty redeem code validation', async (t) => {
  withFakeDocument(t);
  const shared = createSharedMock();
  const ui = createCharacterImportUi(shared, {});
  const listeners = new Map();
  const listen = (el, type, fn) => {
    if (!listeners.has(el)) listeners.set(el, new Map());
    listeners.get(el).set(type, fn);
  };
  ui.bindListeners(listen);

  assert.equal(ui.isBusy(), false);

  // Toggle redeem panel
  listeners.get(shared.dom.sVoiceRedeem).get('click')();
  assert.equal(shared.dom.sVoiceRedeemPanel.classList.contains('hidden'), false);

  // Keydown ignores non-Enter, composing, and keyCode 229
  const keydown = listeners.get(shared.dom.sVoiceRedeemCode).get('keydown');
  let prevented = false;
  await keydown({ key: 'a', preventDefault() { prevented = true; } });
  await keydown({ key: 'Enter', isComposing: true, preventDefault() { prevented = true; } });
  await keydown({ key: 'Enter', keyCode: 229, preventDefault() { prevented = true; } });
  assert.equal(prevented, false);

  // Empty code on Enter shows validation message and focuses input
  shared.dom.sVoiceRedeemCode.value = '   ';
  await keydown({ key: 'Enter', preventDefault() { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(shared.dom.sVoiceRedeemStatus.textContent, '请先粘贴兑换码（以 G2V1. 开头）。');
  assert.equal(shared.dom.sVoiceRedeemCode.focused, true);
});

test('createCharacterImportUi: queryRedeemCode handles empty package list and fetch failure', async (t) => {
  withFakeDocument(t);
  const origFetch = globalThis.fetch;
  t.after(() => { globalThis.fetch = origFetch; });

  const shared = createSharedMock();
  const ui = createCharacterImportUi(shared, {});
  const listeners = new Map();
  ui.bindListeners((el, type, fn) => {
    if (!listeners.has(el)) listeners.set(el, new Map());
    listeners.get(el).set(type, fn);
  });

  // Empty packages response
  globalThis.fetch = async () => ({
    ok: true,
    status: 200,
    headers: { get: () => 'application/json' },
    json: async () => ({ packages: [] }),
    text: async () => JSON.stringify({ packages: [] }),
  });
  shared.dom.sVoiceRedeemCode.value = 'G2V1.TEST';
  await listeners.get(shared.dom.sVoiceRedeemQuery).get('click')();
  assert.equal(shared.dom.sVoiceRedeemStatus.textContent, '这个兑换码下没有可下载的角色包。');
  assert.equal(shared.dom.sVoiceRedeemCode.value, '');

  // Network failure
  globalThis.fetch = async () => { throw new Error('network down'); };
  shared.dom.sVoiceRedeemCode.value = 'G2V1.FAIL';
  await listeners.get(shared.dom.sVoiceRedeemQuery).get('click')();
  assert.equal(
    shared.dom.sVoiceRedeemStatus.textContent,
    '无法连接本机服务。请保留启动窗口；若已关闭，请双击「启动.bat」，然后刷新网页再试。',
  );
});

test('createCharacterImportUi: drag/drop overlay gating and multi-archive / empty-folder drop errors', async (t) => {
  withFakeDocument(t);
  const shared = createSharedMock();
  const ui = createCharacterImportUi(shared, {});
  const listeners = new Map();
  ui.bindListeners((el, type, fn) => {
    if (!listeners.has(el)) listeners.set(el, new Map());
    listeners.get(el).set(type, fn);
  });

  const modalListeners = listeners.get(shared.dom.sessionModal);
  const fileDragEv = { dataTransfer: { types: ['Files'], dropEffect: '' }, preventDefault() {}, stopPropagation() {} };

  // Hidden modal ignores dragenter
  shared.dom.sessionModal.hidden = true;
  modalListeners.get('dragenter')(fileDragEv);
  assert.equal(shared.dom.sVoiceDropOverlay.classList.contains('hidden'), true);

  // Active modal shows overlay on dragenter and hides on dragleave
  shared.dom.sessionModal.hidden = false;
  modalListeners.get('dragenter')(fileDragEv);
  assert.equal(shared.dom.sVoiceDropOverlay.classList.contains('hidden'), false);
  modalListeners.get('dragleave')(fileDragEv);
  assert.equal(shared.dom.sVoiceDropOverlay.classList.contains('hidden'), true);

  // clearDropOverlay forces hidden
  shared.dom.sVoiceDropOverlay.classList.remove('hidden');
  ui.clearDropOverlay();
  assert.equal(shared.dom.sVoiceDropOverlay.classList.contains('hidden'), true);

  // Multiple archive files drop is rejected without crashing
  await modalListeners.get('drop')({
    dataTransfer: {
      types: ['Files'],
      items: [
        { webkitGetAsEntry: () => ({ isFile: true, isDirectory: false, name: 'a.zip' }) },
        { webkitGetAsEntry: () => ({ isFile: true, isDirectory: false, name: 'b.zip' }) },
      ],
    },
    preventDefault() {},
    stopPropagation() {},
  });
  assert.equal(ui.isBusy(), false);

  // Empty directory drop is rejected without crashing
  await modalListeners.get('drop')({
    dataTransfer: {
      types: ['Files'],
      items: [
        {
          webkitGetAsEntry: () => ({
            isFile: false,
            isDirectory: true,
            name: 'empty_dir',
            createReader: () => ({ readEntries: (cb) => cb([]) }),
          }),
        },
      ],
    },
    preventDefault() {},
    stopPropagation() {},
  });
  assert.equal(ui.isBusy(), false);
});

test('createCharacterImportUi: a character card opens the maker, whether picked or dropped', async (t) => {
  withFakeDocument(t);
  const opened = [];
  const shared = createSharedMock({ isSessionModalOpen: () => true, openCard: async (file) => { opened.push(file.name); } });
  const importer = createCharacterImportUi(shared, {});
  const listeners = new Map();
  importer.bindListeners((el, type, fn) => { if (el) listeners.set(`${type}:${el === shared.dom.sVoiceImportZipInput ? 'zip' : ''}`, fn); });
  shared.dom.sVoiceImportZipInput.files = [{ name: 'Luna.PNG' }];
  await listeners.get('change:zip')();
  const file = { name: 'b.json' };
  const entry = { isFile: true, name: 'b.json', file: (done) => done(file) };
  await listeners.get('drop:')({
    preventDefault() {}, stopPropagation() {},
    dataTransfer: { types: ['Files'], items: [{ webkitGetAsEntry: () => entry }] },
  });
  assert.deepEqual(opened, ['Luna.PNG', 'b.json']);
});
