import assert from 'node:assert/strict';
import test from 'node:test';
import { createBehaviorSettings } from '../frontend/src/controllers/behavior_settings.js';
import { formatCharacterOptionLabel, syncVoiceModeButton } from '../frontend/src/adv/shiori_chat.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

const settle = () => new Promise((resolve) => setImmediate(resolve));

function setupBehavior(t, { isBuiltin = false, checkHandler, exportHandler } = {}) {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const prevCreate = URL.createObjectURL;
  const prevRevoke = URL.revokeObjectURL;
  URL.createObjectURL = () => 'blob:light-pack';
  URL.revokeObjectURL = () => {};
  t.after(() => {
    URL.createObjectURL = prevCreate;
    URL.revokeObjectURL = prevRevoke;
  });

  const doc = fakeDocument();
  const prevDoc = globalThis.document;
  globalThis.document = doc;

  const detailsEl = doc.createElement('details');
  detailsEl.open = true;
  const bodyEl = doc.createElement('div');
  detailsEl.appendChild(bodyEl);
  doc.body.appendChild(detailsEl);

  const checkUrls = [];
  const exportUrls = [];
  const toasts = [];
  const ctl = createBehaviorSettings({
    detailsEl,
    bodyEl,
    getCharacterId: () => 21,
    getCharacterName: () => '星见轻音',
    requestJson: async (url, init = {}) => {
      const urlStr = String(url);
      if (urlStr.includes('/check')) {
        checkUrls.push(urlStr);
        return checkHandler ? checkHandler(urlStr, init) : {
          character_id: 21,
          ok: true,
          errors: 0,
          warnings: 0,
          issues: [],
        };
      }
      return {
        character_id: 21,
        character_name: '星见轻音',
        is_builtin: isBuiltin,
        source: 'pack',
        has_pack_folder: !isBuiltin,
        writable: !isBuiltin,
        validation_warning: null,
        config: { version: '1.0', base_turn_points: 1 },
      };
    },
    fetchImpl: async (url, init) => {
      exportUrls.push(String(url));
      if (exportHandler) return exportHandler(url, init);
      return {
        ok: true,
        status: 200,
        headers: new Headers({ 'Content-Disposition': 'attachment; filename="light.zip"' }),
        async blob() { return new Blob(['PK'], { type: 'application/zip' }); },
      };
    },
    showToast: (msg, kind) => toasts.push({ msg, kind }),
  });

  t.after(() => {
    ctl.dispose();
    globalThis.document = prevDoc;
  });

  return { doc, bodyEl, checkUrls, exportUrls, toasts, ctl };
}

test('behavior editor shows light-pack option defaulting to full export and forwards include_weights=false to /check and /export', async (t) => {
  const h = setupBehavior(t);
  await h.ctl.load();
  await settle();

  const toggle = h.bodyEl.querySelector('[data-behavior-field="export_light_pack"]');
  assert.ok(toggle, 'expected light pack checkbox');
  assert.equal(toggle.checked, false, 'default must be full export');
  const labelText = toggle.parentNode?.textContent || toggle.parentNode?.children?.map((c) => c.textContent).join('') || '';
  assert.match(labelText, /轻量包（不含语音权重，体积小；对方需要自己配置 GPT\/SoVITS 权重）/);

  // Default (unchecked): no include_weights=false query param
  h.bodyEl.querySelector('[data-behavior-action="check-pack"]').click();
  await settle();
  assert.equal(h.checkUrls.at(-1), '/api/characters/21/check');

  h.bodyEl.querySelector('[data-behavior-action="export-pack"]').click();
  await settle();
  await settle();
  assert.equal(h.checkUrls.at(-1), '/api/characters/21/check');
  assert.equal(h.exportUrls.at(-1), '/api/characters/21/export');

  // Toggle on: both /check and /export carry include_weights=false
  const liveToggle = h.bodyEl.querySelector('[data-behavior-field="export_light_pack"]');
  liveToggle.checked = true;
  liveToggle.dispatchEvent({ type: 'change' });
  await settle();

  h.bodyEl.querySelector('[data-behavior-action="check-pack"]').click();
  await settle();
  assert.equal(h.checkUrls.at(-1), '/api/characters/21/check?include_weights=false');

  h.bodyEl.querySelector('[data-behavior-action="export-pack"]').click();
  await settle();
  await settle();
  assert.equal(h.checkUrls.at(-1), '/api/characters/21/check?include_weights=false');
  assert.equal(h.exportUrls.at(-1), '/api/characters/21/export?include_weights=false');
});

test('light-pack option also forwards include_weights=false from unsaved-changes export prompt', async (t) => {
  const h = setupBehavior(t);
  await h.ctl.load();
  await settle();

  const toggle = h.bodyEl.querySelector('[data-behavior-field="export_light_pack"]');
  toggle.checked = true;
  toggle.dispatchEvent({ type: 'change' });
  const basePoints = h.bodyEl.querySelector('[data-behavior-field="base_turn_points"]');
  basePoints.value = '3';
  basePoints.dispatchEvent({ type: 'input' });

  h.bodyEl.querySelector('[data-behavior-action="export-pack"]').click();
  await settle();
  const savedBtn = h.bodyEl.querySelector('[data-behavior-action="export-pack-saved"]');
  assert.ok(savedBtn, 'expected unsaved prompt export-saved button');
  savedBtn.click();
  await settle();
  await settle();
  assert.equal(h.checkUrls.at(-1), '/api/characters/21/check?include_weights=false');
  assert.equal(h.exportUrls.at(-1), '/api/characters/21/export?include_weights=false');
});

test('light-pack option hides for built-in characters', async (t) => {
  const builtin = setupBehavior(t, { isBuiltin: true });
  await builtin.ctl.load();
  await settle();
  assert.equal(builtin.bodyEl.querySelector('[data-behavior-field="export_light_pack"]'), null);
});

test('formatCharacterOptionLabel and syncVoiceModeButton distinguish unweighted package characters from built-in Shiori', () => {
  const shiori = { id: 1, name: '澄川 栞', is_builtin: true, text_only: true, package_id: 'builtin_shiori' };
  const lightPack = { id: 2, name: '星见轻音', is_builtin: false, text_only: true, package_id: 'star_light' };
  const voiced = { id: 3, name: '爱丽丝', is_builtin: false, text_only: false, package_id: 'alice' };

  assert.equal(formatCharacterOptionLabel(shiori, null), '澄川 栞（内置 · 文字角色）');
  assert.equal(formatCharacterOptionLabel(lightPack, null), '星见轻音 · 文字角色（未配置语音权重）');
  assert.equal(formatCharacterOptionLabel(lightPack, 2), '星见轻音 · 文字角色（未配置语音权重）');
  assert.equal(formatCharacterOptionLabel(voiced, 3), '爱丽丝（语音已加载）');
  assert.equal(formatCharacterOptionLabel(voiced, 99), '爱丽丝');

  const doc = fakeDocument();
  const btn = doc.createElement('button');
  syncVoiceModeButton(btn, { voiceOn: true, textOnly: true, isBuiltin: true });
  assert.equal(btn.disabled, true);
  assert.equal(btn.textContent, '内置 · 文字角色');

  syncVoiceModeButton(btn, { voiceOn: true, textOnly: true, isBuiltin: false });
  assert.equal(btn.disabled, true);
  assert.equal(btn.textContent, '文字角色');
  assert.match(btn.title, /未配置/, 'the reason is in the tooltip');
});

test('角色音色 notice shows only when an unweighted character pack is selected', async (t) => {
  const doc = fakeDocument();
  const prevDoc = globalThis.document;
  const prevFetch = globalThis.fetch;
  globalThis.document = doc;
  const mk = (tag, id) => {
    const el = doc.createElement(tag);
    el.id = id;
    doc.body.appendChild(el);
    return el;
  };
  const profiles = [
    { id: 1, name: '澄川 栞', is_builtin: true, text_only: true, package_id: 'builtin_shiori', system_prompt: '栞' },
    { id: 2, name: '星见轻音', is_builtin: false, text_only: true, package_id: 'star_light', system_prompt: '轻音' },
    { id: 3, name: '爱丽丝', is_builtin: false, text_only: false, package_id: 'alice', system_prompt: '爱丽丝' },
    { id: 4, name: '自定义空权重', is_builtin: false, text_only: false, package_id: null, system_prompt: '自定义' },
  ];
  globalThis.fetch = async (url) => {
    if (String(url).includes('/api/voice/profiles')) {
      return {
        ok: true,
        status: 200,
        headers: new Headers({ 'content-type': 'application/json' }),
        async json() { return { profiles, active_profile_id: 3 }; },
        async text() { return JSON.stringify({ profiles, active_profile_id: 3 }); },
      };
    }
    return {
      ok: true,
      status: 200,
      headers: new Headers({ 'content-type': 'application/json' }),
      async json() { return {}; },
      async text() { return '{}'; },
    };
  };

  const dom = {
    sessionModal: mk('div', 'sessionModal'),
    sVoice: mk('select', 'sVoice'),
    sVoiceActive: mk('b', 'sVoiceActive'),
    sVoiceDelete: mk('button', 'sVoiceDelete'),
    sVoiceLightPackNote: mk('div', 'sVoiceLightPackNote'),
    sCustomVoiceBox: mk('div', 'sCustomVoiceBox'),
    sSystem: mk('textarea', 'sSystem'),
  };
  dom.sVoiceLightPackNote.classList.add('hidden');
  dom.sCustomVoiceBox.classList.add('hidden');

  const { initVoiceSettings, fetchVoiceProfiles, disposeVoiceSettings } = await import('../frontend/src/controllers/voice_settings.js');
  t.after(() => {
    disposeVoiceSettings();
    globalThis.document = prevDoc;
    globalThis.fetch = prevFetch;
  });

  initVoiceSettings(dom, {});
  await fetchVoiceProfiles({ silent: true });

  const selectValue = (val) => {
    dom.sVoice.value = String(val);
    dom.sVoice.dispatchEvent({ type: 'change' });
  };
  const allText = (el) => [el.textContent || '', ...(el.children || []).map(allText)].join('\n');

  selectValue(2);
  assert.equal(dom.sVoiceLightPackNote.classList.contains('hidden'), false, 'should show notice for unweighted pack');
  const noteText = allText(dom.sVoiceLightPackNote);
  assert.match(noteText, /这个角色包不含语音权重，需要自己配置 GPT\/SoVITS 权重/);
  assert.match(noteText, /保存权重/);
  assert.doesNotMatch(noteText, /manifest\.json/);

  for (const other of [1, 3, 4, '', '__custom__']) {
    selectValue(other);
    assert.equal(dom.sVoiceLightPackNote.classList.contains('hidden'), true, `should hide notice for selection ${String(other)}`);
  }
});
