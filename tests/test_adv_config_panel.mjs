import assert from 'node:assert/strict';
import test from 'node:test';
import { pickSettings } from '../frontend/src/session_data.js';
import { DEFAULT_SESSION_SETTINGS as defaults, state, loadState, saveState, getActive,
  exportSessionData, prepareSessionImport, applySessionImport } from '../frontend/src/store.js';
import { mountAdv } from '../frontend/src/adv/adv_app.js';
import { getTextSize } from '../frontend/src/adv/text_size.js';
import { fakeDocument, fakeClock, Element, microtasks } from './helpers/adv_dom.mjs';

const SAMPLE = '这是一段用于测试文字显示速度的示例文本。';

function setup(t, options = {}) {
  const doc = fakeDocument(); globalThis.document = doc;
  const clock = fakeClock(), listeners = new Map(), mediaListeners = new Set();
  let voiceEnd, subscription, voiceOn = options.voice !== false;
  const sessions = [0, 1].map(n => ({ id: `s_${n}`, title: `对话 ${n}`,
    settings: { ...defaults, advEnabled: true, ...options.settings }, messages: [] }));
  let active = sessions[0];
  class Image extends Element { constructor() { super('img', doc); } decode() { return new Promise(() => {}); } }
  const controller = { busy: false,
    on(type, fn) { if (!listeners.has(type)) listeners.set(type, new Set()); listeners.get(type).add(fn); return () => listeners.get(type).delete(fn); },
    send() { return !this.busy; }, canRetry: () => false, retry() {}, stop() {} };
  const audio = { playLine: () => new Promise(resolve => { voiceEnd = resolve; }), stopLine() { voiceEnd?.('interrupted'); } };
  const dom = Object.fromEntries(['root', 'sidebar', 'messages', 'input', 'micBtn'].map(k => [k, doc.createElement(k === 'input' ? 'textarea' : 'div')]));
  for (const el of Object.values(dom)) doc.body.appendChild(el);
  const mql = { matches: false, addEventListener: (_, fn) => mediaListeners.add(fn), removeEventListener: (_, fn) => mediaListeners.delete(fn) };
  const calls = { settings: 0, models: 0, voiceToggle: 0 };
  const app = mountAdv(dom, { controller, audio, clock, getSession: () => active,
    voiceEnabled: () => voiceOn, toggleVoice: () => { calls.voiceToggle++; voiceOn = !voiceOn; },
    getCharacter: () => ({ id: 1, name: '测试角色' }), ImageClass: Image,
    loadPortrait: options.loadPortrait || (async () => null), raf: () => 1, cancelRaf() {}, matchMedia: () => mql,
    viewport: doc.createElement('div'),
    saveSettings: patch => { active.settings = pickSettings({ ...active.settings, ...patch }, defaults); },
    onSettings: () => { calls.settings++; }, onSessionSettings: () => { calls.settings++; }, onModelSettings: () => { calls.models++; },
    onNewSession() {}, onMic() {}, subscribeOverlay: () => () => {},
    subscribe: fn => { subscription = fn; return () => { subscription = null; }; } });
  t.after(() => app.unmount());
  const emit = (type, event) => { for (const fn of [...listeners.get(type) || []]) fn(event); };
  const start = () => {
    controller.busy = true;
    const userMessage = { id: 'user_0', role: 'user', content: '问题', recording: 'keep' };
    active.messages.push(userMessage);
    emit('turnstart', { originId: active.id, assistantMessage: { id: 'turn_0' }, userMessage });
    const record = { index: 0, zh: '你好世界。', ja: 'こんにちは。', emotion: 'gentle', act: {} };
    active.messages.push(record); emit('line', { messageId: 'turn_0', line: record });
  };
  const panel = () => app.configPanel;
  const save = () => panel().element.querySelector('.adv-config-btn-save').click();
  const cancel = () => panel().element.querySelector('.adv-config-btn-cancel').click();
  const band = () => app.stage.stage.querySelector('.adv-band').style['--adv-window-opacity'];
  const preview = (key, value) => { const c = panel().controls[key]; c.value = value; c.dispatchEvent({ type: 'input' }); };
  return { app, doc, clock, calls, start, panel, save, cancel, band, preview, get active() { return active; },
    switchSession: n => { active = sessions[n]; subscription(); },
    motion: matches => { mql.matches = matches; for (const fn of mediaListeners) fn({ matches }); } };
}

test('live preview: opacity immediately updates message band, cancel reverts', t => {
  const h = setup(t, { settings: { advWindowOpacity: 75 } }); h.start();
  assert.equal(h.band(), '75');
  h.app.action('settings');
  assert.equal(h.panel().isOpen, true); assert.equal(h.app.player.state, 'suspended');
  h.preview('advWindowOpacity', '35');
  assert.equal(h.band(), '35'); assert.equal(h.panel().valElements.advWindowOpacity.textContent, '35%');
  h.cancel();
  assert.equal(h.panel().isOpen, false); assert.equal(h.band(), '75');
});

test('live preview: language change re-renders the current line on stage, cancel restores it', t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } }); h.start();
  const text = () => ['primary', 'subtitle'].map(k => h.app.stage.stage.querySelector(`.adv-${k}-text`).textContent);
  assert.deepEqual(text(), ['「你好世界。」', '「こんにちは。」']);
  h.app.action('settings');
  const c = h.panel().controls;
  c.advPrimaryLanguage.value = 'ja'; c.advPrimaryLanguage.dispatchEvent({ type: 'change' });
  assert.deepEqual(text(), ['「こんにちは。」', '「你好世界。」']);
  c.advSubtitleLanguage.value = 'none'; c.advSubtitleLanguage.dispatchEvent({ type: 'change' });
  assert.deepEqual(text(), ['「こんにちは。」', '']);
  h.cancel();
  assert.deepEqual(text(), ['「你好世界。」', '「こんにちは。」']);
  assert.equal(h.active.settings.advPrimaryLanguage, 'zh');
});

test('live preview survives a store update while the panel is open; cancel still reverts', t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0, advWindowOpacity: 75 } }); h.start();
  const primary = () => h.app.stage.stage.querySelector('.adv-primary-text').textContent;
  h.app.action('settings');
  h.preview('advWindowOpacity', '35');
  const c = h.panel().controls;
  c.advPrimaryLanguage.value = 'ja'; c.advPrimaryLanguage.dispatchEvent({ type: 'change' });
  h.app.update(); // e.g. the reply streaming on behind the panel
  assert.equal(h.panel().controls.advWindowOpacity.value, '35');
  assert.equal(h.band(), '35'); assert.equal(primary(), '「こんにちは。」');
  h.cancel();
  assert.equal(h.band(), '75'); assert.equal(primary(), '「你好世界。」');
  h.app.update();
  assert.equal(h.band(), '75'); assert.equal(primary(), '「你好世界。」');
});

test('live preview: text speed sample line types over time; instant when 0 or reduced-motion', t => {
  const h = setup(t, { settings: { advTextIntervalMs: 40 } }); h.app.action('settings');
  const sample = h.panel().element.querySelector('.adv-config-sample-text');
  assert.equal(sample.textContent, '');
  h.clock.tick(40); assert.equal(sample.textContent.length, 1);
  h.clock.tick(120); assert.equal(sample.textContent.length, 4);
  h.preview('advTextIntervalMs', '0'); assert.equal(sample.textContent, SAMPLE);
  h.preview('advTextIntervalMs', '50'); assert.equal(sample.textContent, '');
  h.clock.tick(50); assert.equal(sample.textContent.length, 1);
  h.motion(true); h.preview('advTextIntervalMs', '50'); assert.equal(sample.textContent, SAMPLE);
  h.panel().close({ revert: true });
});

test('saving persists through pickSettings and survives session switch, reload, and export/import', t => {
  const data = new Map();
  globalThis.localStorage = { getItem: k => data.get(k) ?? null, setItem: (k, v) => data.set(k, v), removeItem: k => data.delete(k) };
  loadState();
  const h = setup(t), saved = h.active;
  const custom = { advPlayerName: '爱丽丝', advPrimaryLanguage: 'ja', advSubtitleLanguage: 'zh', advWindowOpacity: 45,
    advTextIntervalMs: 15, advAutoBaseMs: 3500, advAutoPerCharMs: 85, advAutoMode: 'normal', advReplyLength: 'long', advIdleOpening: '10', advInterruptVoice: false, advOutfit: 'summer_uniform' };
  const expectCustom = settings => { for (const [k, v] of Object.entries(custom)) assert.equal(settings[k], v, k); };
  h.app.action('settings');
  for (const [k, v] of Object.entries(custom)) h.panel().controls[k].value = String(v);
  h.save();
  assert.equal(h.panel().isOpen, false); expectCustom(saved.settings);
  h.switchSession(1);
  assert.equal(h.active.settings.advPlayerName, '我'); assert.equal(h.active.settings.advWindowOpacity, 75);
  h.switchSession(0); expectCustom(h.active.settings);
  Object.assign(getActive().settings, saved.settings); saveState(); loadState(); expectCustom(getActive().settings);
  applySessionImport(prepareSessionImport(exportSessionData()));
  expectCustom(state.sessions.find(s => s.id.startsWith('s_import_')).settings);
});

test('invalid input blocks saving and displays field error', t => {
  const h = setup(t); h.app.action('settings');
  const c = h.panel().controls, errs = h.panel().errorElements;
  const blocked = (field, pattern) => {
    h.save(); assert.equal(h.panel().isOpen, true); assert.equal(errs[field].hidden, false);
    if (pattern) assert.match(errs[field].textContent, pattern);
  };
  c.advPlayerName.value = '   '; blocked('advPlayerName', /填写有误/);
  assert.equal(h.active.settings.advPlayerName, '我');
  c.advPlayerName.value = '🌸'.repeat(41); blocked('advPlayerName');
  c.advPlayerName.value = '有效名字';
  c.advWindowOpacity.value = '150'; blocked('advWindowOpacity'); c.advWindowOpacity.value = '75';
  c.advPrimaryLanguage.value = 'zh'; c.advSubtitleLanguage.value = 'zh'; blocked('advLanguages', /主要语言和字幕语言/);
  c.advSubtitleLanguage.value = 'ja';
  c.advOutfit.value = '../evil/path'; blocked('advOutfit'); c.advOutfit.value = 'valid_costume-1';
  h.save();
  assert.equal(h.panel().isOpen, false);
  assert.equal(h.active.settings.advPlayerName, '有效名字'); assert.equal(h.active.settings.advOutfit, 'valid_costume-1');
});

test('opening panel pauses under reason dialog, preserves draft, and closing restores focus', t => {
  const h = setup(t, { settings: { advTextIntervalMs: 0 } }); h.start();
  h.app.textbox.setDraft('保留玩家草稿');
  const button = h.app.stage.stage.querySelector('.adv-qm-btn-config'); button.focus();
  assert.equal(h.doc.activeElement, button);
  h.app.action('settings');
  assert.equal(h.panel().isOpen, true); assert.equal(h.app.player.state, 'suspended');
  assert.ok(h.panel().element.contains(h.doc.activeElement));
  h.cancel();
  assert.equal(h.doc.activeElement, button); assert.equal(h.app.textbox.draft, '保留玩家草稿');
});

test('F8 opens panel outside composition; excluded during IME composition', t => {
  const h = setup(t), f8 = extra => h.app.stage.stage.dispatchEvent({ type: 'keydown', key: 'F8', ...extra });
  f8({ isComposing: true }); assert.equal(h.panel().isOpen, false);
  f8({ keyCode: 229 }); assert.equal(h.panel().isOpen, false);
  f8(); assert.equal(h.panel().isOpen, true);
  f8(); assert.equal(h.panel().isOpen, true);
  h.panel().element.querySelector('.adv-config-dialog').dispatchEvent({ type: 'keydown', key: 'Escape' });
  assert.equal(h.panel().isOpen, false);
});

test('Escape key during IME composition does not close config panel or revert preview draft', t => {
  const h = setup(t, { settings: { advWindowOpacity: 75 } }); h.app.action('settings');
  assert.equal(h.panel().isOpen, true); assert.equal(h.band(), '75');
  h.preview('advWindowOpacity', '35');
  assert.equal(h.panel().valElements.advWindowOpacity.textContent, '35%'); assert.equal(h.band(), '35');
  const key = (target, extra) => {
    const e = { type: 'keydown', bubbles: true, defaultPrevented: false, stopped: false, ...extra,
      preventDefault() { this.defaultPrevented = true; }, stopPropagation() { this.stopped = true; } };
    target.dispatchEvent(e); return e;
  };
  const nameInput = h.panel().controls.advPlayerName;
  for (const extra of [{ isComposing: true }, { keyCode: 229 }]) {
    const e = key(nameInput, { key: 'Escape', ...extra });
    assert.equal(h.panel().isOpen, true);
    assert.equal(h.panel().valElements.advWindowOpacity.textContent, '35%'); assert.equal(h.band(), '35');
    assert.equal(e.defaultPrevented, false); assert.equal(e.stopped, false);
  }
  assert.equal(key(h.panel().element.querySelector('.adv-config-dialog'), { key: 'Tab', isComposing: true }).defaultPrevented, false);
  const e = key(nameInput, { key: 'Escape' });
  assert.equal(h.panel().isOpen, false); assert.equal(e.defaultPrevented, true); assert.equal(e.stopped, true);
  assert.equal(h.band(), '75');
});

test('global voice-mode toggle and model/session settings navigation buttons', t => {
  const h = setup(t); h.app.action('settings');
  const find = sel => h.panel().element.querySelector(sel);
  find('#cfg-btn-models').click();
  assert.equal(h.calls.models, 1); assert.equal(h.panel().isOpen, false);
  h.app.action('settings'); find('#cfg-btn-session').click();
  assert.equal(h.calls.settings, 1); assert.equal(h.panel().isOpen, false);
  h.app.action('settings');
  const voice = find('#cfg-voiceMode');
  assert.equal(voice.getAttribute('aria-pressed'), 'true');
  voice.click(); assert.equal(voice.getAttribute('aria-pressed'), 'false');
  h.save(); assert.equal(h.calls.voiceToggle, 1);
});

test('on/off settings are switches: a click flips, previews and saves; reopening shows the saved state', t => {
  const h = setup(t); h.app.action('settings');
  for (const key of ['advBlink', 'advLipSync', 'advInterruptVoice']) {
    const button = h.panel().controls[key];
    assert.equal(button.tagName, 'BUTTON', key); assert.equal(button.getAttribute('aria-pressed'), 'true', key);
    button.click();
    assert.equal(button.value, 'false', key); assert.equal(button.getAttribute('aria-pressed'), 'false', key);
  }
  h.save();
  for (const key of ['advBlink', 'advLipSync', 'advInterruptVoice']) assert.equal(h.active.settings[key], false, key);
  h.app.action('settings');
  assert.equal(h.panel().controls.advBlink.getAttribute('aria-pressed'), 'false');
  h.cancel();
});

test('outfit select: default option, installed costumes with names, uninstalled costume preserved with （未安装）<id>', async t => {
  const pack = { enabled: true, defaultCostume: 'school_uniform', sprites: {}, faces: {}, expressionSets: {},
    costumes: [{ id: 'school_uniform', name: '水手服' }, { id: 'casual_wear', name: '便服' }] };
  const h = setup(t, { loadPortrait: async () => pack, settings: { advOutfit: 'casual_wear' } });
  await microtasks();
  const options = () => h.panel().controls.advOutfit.querySelectorAll('option').map(o => [o.value, o.textContent]);
  h.app.action('settings');
  assert.equal(h.panel().controls.advOutfit.tagName, 'SELECT');
  const installed = [['', '默认（角色包默认）'], ['school_uniform', '水手服'], ['casual_wear', '便服']];
  assert.deepEqual(options(), installed); assert.equal(h.panel().controls.advOutfit.value, 'casual_wear');
  h.panel().close({ revert: true });
  h.active.settings.advOutfit = 'dlc_gothic'; h.app.action('settings');
  assert.deepEqual(options(), [...installed, ['dlc_gothic', '（未安装）dlc_gothic']]);
  assert.equal(h.panel().controls.advOutfit.value, 'dlc_gothic');
  h.save();
  assert.equal(h.panel().isOpen, false); assert.equal(h.active.settings.advOutfit, 'dlc_gothic');
  h.app.action('settings');
  const select = h.panel().controls.advOutfit; select.value = ''; select.dispatchEvent({ type: 'change' });
  h.save(); assert.equal(h.active.settings.advOutfit, '');
});

test('outfit select: preserves installed outfit id with trailing space across reopen and save', async t => {
  const spaced = { enabled: true, defaultCostume: 'school uniform ', costumes: [{ id: 'school uniform ', name: '水手服' }], sprites: {}, faces: {}, expressionSets: {} };
  const h = setup(t, { loadPortrait: async () => spaced, settings: { advOutfit: 'school uniform ' } });
  await microtasks(); h.app.action('settings');
  const select = h.panel().controls.advOutfit;
  assert.equal(select.querySelectorAll('option').length, 2); assert.equal(select.value, 'school uniform ');
  h.save(); assert.equal(h.active.settings.advOutfit, 'school uniform ');
});

test('focus confinement: player in input mode, quick-menu settings lands focus on first control, outside elements cannot steal focus', t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } });
  const input = h.app.textbox.inputElement;
  assert.equal(h.app.player.state, 'input'); assert.equal(h.doc.activeElement, input);
  h.app.stage.stage.querySelector('.adv-qm-btn-config').click();
  assert.equal(h.panel().isOpen, true); assert.equal(h.doc.activeElement, h.panel().controls.advWindowOpacity);
  for (const steal of [() => input.focus(), () => h.app.textbox.enterInput(), () => h.app.update()]) {
    steal(); assert.notEqual(h.doc.activeElement, input); assert.equal(h.panel().element.contains(h.doc.activeElement), true);
  }
  h.panel().close({ revert: true });
  assert.equal(h.panel().isOpen, false); assert.equal(h.doc.activeElement, input);
});

test('focus lands in the panel when the element chain reaches a document node, as in a browser', t => {
  const h = setup(t, { voice: false, settings: { advTextIntervalMs: 0 } });
  const body = h.doc.body, parent = body.parentNode;
  body.parentNode = { nodeType: 9, dispatchEvent() {} };
  t.after(() => { body.parentNode = parent; });
  h.app.stage.stage.querySelector('.adv-qm-btn-config').click();
  assert.equal(h.panel().isOpen, true); assert.equal(h.panel().element.contains(h.doc.activeElement), true);
});

test('the character volume is saved with the page and dropped by cancel', t => {
  const store = new Map();
  globalThis.localStorage = { getItem: k => store.get(k) ?? null, setItem: (k, v) => store.set(k, String(v)), removeItem: k => store.delete(k) };
  t.after(() => { delete globalThis.localStorage; });
  const h = setup(t);
  const drag = value => { h.app.action('settings'); h.preview('voiceVolume', value); };
  drag('140');
  assert.equal(h.panel().valElements.voiceVolume.textContent, '140%');
  h.cancel(); h.app.action('settings');
  assert.equal(h.panel().controls.voiceVolume.value, '100');
  h.cancel(); drag('140'); h.save();
  assert.equal(store.get('g2v.voiceVolume.v1'), '{"1":140}');
  h.app.action('settings');
  assert.equal(h.panel().controls.voiceVolume.value, '140');
});

test('台词文字大小 is kept on this device, applied on save and split into pages again', async t => {
  const store = new Map();
  globalThis.localStorage = { getItem: k => store.get(k) ?? null, setItem: (k, v) => store.set(k, String(v)), removeItem: k => store.delete(k) };
  t.after(() => { delete globalThis.localStorage; });
  const h = setup(t);
  const style = globalThis.document.documentElement ? globalThis.document.documentElement.style : null;
  const drag = value => { h.app.action('settings'); h.preview('textSize', value); };
  drag('140');
  assert.equal(h.panel().valElements.textSize.textContent, '140%');
  h.cancel(); h.app.action('settings');
  assert.equal(h.panel().controls.textSize.value, '100', 'a dropped change leaves the size alone');
  h.cancel(); drag('140'); h.save();
  assert.equal(store.get('g2v.textSize.v1'), '140');
  assert.equal(getTextSize(), 140);
  if (style?.getPropertyValue) assert.equal(style.getPropertyValue('--adv-type'), '1.4');
  for (const [kept, size] of [['9999', 160], ['12', 100], ['abc', 100], ['', 100]]) {
    store.set('g2v.textSize.v1', kept);
    assert.equal(getTextSize(), size);
  }
});
