import assert from 'node:assert/strict';
import test from 'node:test';

import {
  formatProviderDiagnostic,
  describeProviderModelCheck,
  resolvePresetCapabilities,
  BUILTIN_PRESETS,
  formatUpdateStatus,
} from '../frontend/src/settings.js';

// Minimal document stub for settings_ui.js
function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...c) => c.forEach((x) => set.add(x)),
    remove: (...c) => c.forEach((x) => set.delete(x)),
    toggle: (x, force) => (force === undefined ? (set.has(x) ? set.delete(x) : set.add(x)) : (force ? set.add(x) : set.delete(x))),
    contains: (x) => set.has(x),
  };
}

function makeModalEl(id) {
  const modalInner = {
    tabIndex: 0,
    focused: 0,
    focus() {
      this.focused += 1;
      globalThis.document.activeElement = this;
    },
  };
  const bodyEl = { scrollTop: 42 };
  return {
    id,
    hidden: true,
    inert: false,
    classList: makeClassList(['hidden']),
    contains: (node) => node === modalInner,
    querySelector: (sel) => {
      if (sel === '.modal') return modalInner;
      if (sel === '.modal-body') return bodyEl;
      return null;
    },
    _modalInner: modalInner,
    _bodyEl: bodyEl,
  };
}

const advRoot = { inert: false, querySelector: () => null };
globalThis.document = {
  activeElement: null,
  body: {},
  getElementById: (id) => (id === 'advRoot' ? advRoot : null),
};

const {
  onModalChange,
  hasOpenModal,
  openModal,
  closeModal,
  closeAllModals,
  initSettingsTabs,
} = await import('../frontend/src/settings_ui.js');

// ---------------------------------------------------------------------------
// settings.js: formatProviderDiagnostic
// ---------------------------------------------------------------------------

test('formatProviderDiagnostic normalizes fields and falls back on empty/whitespace', () => {
  assert.deepEqual(formatProviderDiagnostic(), {
    title: '连通性测试未通过',
    guidance: '连接失败，请检查网络或参数配置。',
  });
  assert.deepEqual(formatProviderDiagnostic({ summary_zh: '', error_title: 'Auth', action_zh: '', message: 'Bad key' }), {
    title: 'Auth',
    guidance: 'Bad key',
  });
  assert.deepEqual(formatProviderDiagnostic({ summary_zh: '   ', error_title: 'Auth' }), {
    title: '连通性测试未通过',
    guidance: '连接失败，请检查网络或参数配置。',
  });
  assert.deepEqual(formatProviderDiagnostic({ summary_zh: 'A', error_title: 'B', action_zh: 'C', diagnostic: 'D' }), {
    title: 'A',
    guidance: 'C',
  });
});

// ---------------------------------------------------------------------------
// settings.js: describeProviderModelCheck
// ---------------------------------------------------------------------------

test('describeProviderModelCheck handles empty model name, exact/prefix/suffix matches, and mismatches', () => {
  assert.equal(describeProviderModelCheck('', null).ok, true);
  assert.ok(describeProviderModelCheck('  ', ['a', 'b']).body.includes('发现 2 个可用模型'));

  // Exact, Gemini models/ prefix, Ollama :latest suffix
  assert.equal(describeProviderModelCheck('gpt-4o', ['gpt-4o']).ok, true);
  assert.equal(describeProviderModelCheck('gemini-2.5-flash', ['models/gemini-2.5-flash']).ok, true);
  assert.equal(describeProviderModelCheck('qwen2.5', ['qwen2.5:latest']).ok, true);

  // Empty models list with non-empty chatModel
  const noList = describeProviderModelCheck('gpt-4o', []);
  assert.equal(noList.ok, false);
  assert.ok(noList.body.includes('没有返回模型列表'));

  // Case mismatch suggests exact casing without models/ prefix
  const caseMismatch = describeProviderModelCheck('Gemini-2.5-Flash', ['models/gemini-2.5-flash']);
  assert.equal(caseMismatch.ok, false);
  assert.ok(caseMismatch.title.includes('gemini-2.5-flash'));

  // Unknown model previews up to 3 models with ellipsis
  const unknown = describeProviderModelCheck('missing-model', ['m1', 'm2', 'm3', 'm4']);
  assert.equal(unknown.ok, false);
  assert.ok(unknown.body.includes('m1、m2、m3…'));
});

// ---------------------------------------------------------------------------
// settings.js: resolvePresetCapabilities & BUILTIN_PRESETS
// ---------------------------------------------------------------------------

test('resolvePresetCapabilities respects precedence and custom provider requires_api_key default', () => {
  const custom = resolvePresetCapabilities({ providerId: 'custom' });
  assert.equal(custom.requires_api_key, false);

  const nonCustom = resolvePresetCapabilities({ providerId: 'openai' });
  assert.equal(nonCustom.requires_api_key, true);

  const merged = resolvePresetCapabilities({
    providerId: 'custom',
    builtinPreset: { requires_api_key: true, default_reasoning_effort: 'high', name: 'Builtin' },
    legacyPreset: { default_reasoning_effort: 'low', name: 'Legacy', preset_models: ['a'] },
    fallbackPreset: { name: 'Fallback', default_base_url: 'https://fb' },
  });
  assert.equal(merged.requires_api_key, true);
  assert.equal(merged.default_reasoning_effort, 'high');
  assert.equal(merged.name, 'Legacy');
  assert.equal(merged.default_base_url, 'https://fb');
  assert.deepEqual(merged.preset_models, ['a']);
  assert.ok(Array.isArray(BUILTIN_PRESETS) && BUILTIN_PRESETS.length > 0);
});

// ---------------------------------------------------------------------------
// settings.js: formatUpdateStatus
// ---------------------------------------------------------------------------

test('formatUpdateStatus covers null, error, update available, latest, and local/portable states', () => {
  assert.equal(formatUpdateStatus(null).tagText, '未检查');
  assert.equal(formatUpdateStatus({ error: 'timeout' }).tagText, '检查受阻');

  const portableUpdate = formatUpdateStatus({
    has_update: true,
    latest_version: '3.12.0',
    current_version: '3.11.1',
    current_branch: 'portable',
  });
  assert.equal(portableUpdate.boxClass, 'update-notice-box is-update');
  assert.ok(portableUpdate.desc.includes('windows-x64'));

  const gitUpdate = formatUpdateStatus({
    has_update: true,
    latest_version: '3.12.0',
    current_version: '3.11.1',
    current_branch: 'main',
  });
  assert.ok(gitUpdate.desc.includes('git pull'));

  const latest = formatUpdateStatus({
    has_update: false,
    latest_version: '3.11.1',
    current_version: '3.11.1',
  });
  assert.equal(latest.tagText, '已是最新');

  const localOnly = formatUpdateStatus({ current_version: '3.11.1', current_branch: 'portable' });
  assert.equal(localOnly.tagText, '便携版');
});

// ---------------------------------------------------------------------------
// settings_ui.js: modal stack & initSettingsTabs
// ---------------------------------------------------------------------------

test('openModal, closeModal, closeAllModals manage stack, inert, focus, and listeners', () => {
  closeAllModals();
  assert.equal(hasOpenModal(), false);

  const events = [];
  const unsubscribe = onModalChange((open) => events.push(open));

  const m1 = makeModalEl('m1');
  const m2 = makeModalEl('m2');
  const trigger = { isConnected: true, focused: 0, closest: () => null, focus() { this.focused += 1; } };
  globalThis.document.activeElement = trigger;

  openModal(m1);
  assert.equal(hasOpenModal(), true);
  assert.equal(advRoot.inert, true);
  assert.equal(m1.hidden, false);
  assert.equal(m1._bodyEl.scrollTop, 0);
  assert.equal(m1._modalInner.focused, 1);

  // Duplicate open of top modal is a no-op
  openModal(m1);
  assert.equal(m1._modalInner.focused, 1);

  // Nested modal marks m1 inert
  openModal(m2);
  assert.equal(m1.inert, true);
  assert.equal(m2.inert, false);

  // Closing m2 restores m1.inert = false
  closeModal(m2);
  assert.equal(m2.hidden, true);
  assert.equal(m1.inert, false);
  assert.equal(hasOpenModal(), true);

  // Closing unknown modal is a no-op
  closeModal(makeModalEl('unknown'));
  assert.equal(hasOpenModal(), true);

  closeAllModals();
  assert.equal(hasOpenModal(), false);
  assert.equal(advRoot.inert, false);
  assert.equal(trigger.focused, 1);

  unsubscribe();
  assert.ok(events.includes(true) && events.includes(false));
});

test('initSettingsTabs returns a no-op disposer when root is null', () => {
  const dispose = initSettingsTabs(null, () => {});
  assert.equal(typeof dispose, 'function');
  assert.doesNotThrow(() => dispose());
});
