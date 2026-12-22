import assert from 'node:assert/strict';
import test from 'node:test';
import { CONFIG_PANEL_FIELDS, createConfigPanel } from '../frontend/src/adv/config_panel.js';
import { DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { fakeDocument, fakeClock, microtasks } from './helpers/adv_dom.mjs';

function setupPanel(t, opts = {}) {
  const doc = fakeDocument();
  globalThis.document = doc;
  const clock = fakeClock();
  const container = doc.createElement('div');
  doc.body.appendChild(container);
  let sessionSettings = { ...DEFAULT_SESSION_SETTINGS, advEnabled: true, ...opts.settings };
  let voiceOn = opts.voice !== false;
  const calls = { preview: [], revert: 0, open: 0, close: 0, saveError: [], saved: [] };

  const panel = createConfigPanel(container, {
    getSession: () => ({ id: 's1', settings: sessionSettings }),
    getCharacter: () => ({ id: 1, name: 'Test' }),
    getCostumes: () => opts.costumes || [{ id: 'default', name: 'Default' }],
    saveSettings: opts.saveSettings || (async (patch) => {
      calls.saved.push(patch);
      sessionSettings = { ...sessionSettings, ...patch };
    }),
    voiceEnabled: () => voiceOn,
    toggleVoice: () => { voiceOn = !voiceOn; },
    onPreview: (patch) => calls.preview.push(patch),
    onRevert: () => { calls.revert++; },
    onOpen: () => { calls.open++; },
    onClose: () => { calls.close++; },
    onSaveError: (err) => calls.saveError.push(err),
    embedded: opts.embedded || false,
    clock,
    matchMedia: opts.matchMedia || (() => ({ matches: false })),
    documentObj: doc,
  });

  t.after(() => panel.destroy());
  return { doc, clock, container, panel, calls };
}

test('CONFIG_PANEL_FIELDS exposes the 14 expected ADV fields', () => {
  assert.equal(CONFIG_PANEL_FIELDS.length, 14);
  assert.ok(CONFIG_PANEL_FIELDS.includes('advWindowOpacity'));
  assert.ok(CONFIG_PANEL_FIELDS.includes('advReplyLength'));
  assert.ok(CONFIG_PANEL_FIELDS.includes('advIdleOpening'));
  assert.ok(CONFIG_PANEL_FIELDS.includes('advBlink'));
  assert.ok(CONFIG_PANEL_FIELDS.includes('advLipSync'));
});

test('createConfigPanel embedded mode strips modal ARIA attributes', () => {
  const { panel } = setupPanel({ after() {} }, { embedded: true });
  assert.equal(panel.element.classList.contains('is-embedded'), true);
  assert.equal(panel.element.getAttribute('role'), null);
  assert.equal(panel.element.getAttribute('aria-modal'), null);
  assert.equal(panel.element.getAttribute('aria-label'), null);
});

test('open, close with revert, and destroy lifecycle', () => {
  const { panel, container, calls } = setupPanel({ after() {} });
  assert.equal(panel.isOpen, false);
  panel.open();
  assert.equal(panel.isOpen, true);
  assert.equal(calls.open, 1);

  panel.close({ revert: true });
  assert.equal(panel.isOpen, false);
  assert.equal(calls.revert, 1);
  assert.equal(calls.close, 1);

  panel.destroy();
  assert.equal(container.children.length, 0);
});

test('validation rejects matching primary and subtitle languages and blocks save', async () => {
  const { panel, calls } = setupPanel({ after() {} });
  panel.open();
  panel.controls.advPrimaryLanguage.value = 'zh';
  panel.controls.advSubtitleLanguage.value = 'zh';
  panel.controls.advSubtitleLanguage.dispatchEvent({ type: 'change' });

  panel.element.querySelector('.adv-config-btn-save').click();
  await microtasks();
  assert.equal(calls.saved.length, 0);
  assert.equal(panel.isOpen, true);
});

test('saveSettings rejection invokes onSaveError and keeps panel open', async () => {
  const boom = new Error('disk full');
  const { panel, calls } = setupPanel({ after() {} }, {
    saveSettings: async () => { throw boom; },
  });
  panel.open();
  panel.element.querySelector('.adv-config-btn-save').click();
  await microtasks();
  assert.equal(calls.saveError.length, 1);
  assert.equal(calls.saveError[0], boom);
  assert.equal(panel.isOpen, true);
});

test('reduced-motion shows full sample text immediately', () => {
  const { panel } = setupPanel({ after() {} }, {
    matchMedia: () => ({ matches: true }),
  });
  panel.open();
  const sampleEl = panel.element.querySelector('.adv-config-sample-text');
  assert.ok(sampleEl.textContent.length > 0);
  assert.equal(sampleEl.textContent, '这是一段用于测试文字显示速度的示例文本。');
});
