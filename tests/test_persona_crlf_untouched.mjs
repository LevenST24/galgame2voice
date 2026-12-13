import assert from 'node:assert/strict';
import { test } from 'node:test';
import { state, loadState, DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { initVoiceSettings, loadSessionVoiceSelect } from '../frontend/src/controllers/voice_settings.js';

function element(value = '') {
  const listeners = {};
  return { value, disabled: false, children: [], classList: { toggle() {}, contains() { return false; } },
    style: { setProperty() {} }, addEventListener(name, fn) { (listeners[name] ||= []).push(fn); },
    async fire(name) { for (const fn of listeners[name] || []) await fn(); },
    async click() { await this.fire('click'); }, appendChild(child) { this.children.push(child); },
    querySelectorAll() { return []; }, set innerHTML(html) { this.children = []; } };
}

function select() {
  const field = element(); let value = '';
  Object.defineProperty(field, 'innerHTML', { set(html) {
    this.children = html.includes('option value=""') ? [{ value: '' }] : [];
    value = '';
  } });
  Object.defineProperty(field, 'value', { get() { return value; }, set(next) {
    value = this.children.some(child => String(child.value) === String(next)) ? String(next) : '';
  } });
  return field;
}

// A browser <textarea> normalizes CR LF and lone CR to LF when its value is set.
function textarea() {
  const field = element(); let value = '';
  Object.defineProperty(field, 'value', { get() { return value; }, set(next) {
    value = String(next ?? '').replace(/\r\n?/g, '\n');
  } });
  return field;
}

function harness() {
  globalThis.document = { getElementById: () => null, createElement: () => element() };
  const stored = new Map();
  globalThis.localStorage = {
    getItem: key => stored.get(key) ?? null,
    setItem: (key, value) => stored.set(key, value),
    removeItem: key => stored.delete(key),
  };
  loadState();
  const fields = { sVoice: '', sSave: '', sTemp: '.7', sTopP: '1', sMaxTokens: '1024',
    sFreq: '0', sPres: '0', sCtx: '20', sAiAdaptiveVoice: 'true',
    sTtsSpeed: '1', sTtsTopK: '15', sTtsTopP: '1', sTtsTemp: '1' };
  const dom = Object.fromEntries(Object.entries(fields).map(([key, value]) => [key, element(value)]));
  dom.sVoice = select();
  dom.sSystem = textarea();
  const session = { id: 'crlf', title: 'C', settings: { ...DEFAULT_SESSION_SETTINGS, voiceProfileId: 1 }, messages: [] };
  state.sessions = [session]; state.activeId = session.id;
  const calls = [];
  // A pack persona read from a system_prompt.txt saved by Windows Notepad keeps its CR LF line ends.
  const profiles = [
    { id: 1, name: '角色甲', system_prompt: '你是角色甲。\r\n说话温柔。' },
    { id: 2, name: '角色乙', system_prompt: '你是角色乙。' },
  ];
  globalThis.fetch = async (url, options = {}) => {
    calls.push(`${options.method || 'GET'} ${url}`);
    return { ok: true, status: 200, json: async () => url === '/api/voice/profiles'
      ? { profiles, active_profile_id: 1 } : {} };
  };
  return { dom, session, calls };
}

test('switching away from a pack whose persona has Windows line ends does not claim unsaved edits', async () => {
  const { dom, session } = harness();
  const confirms = [];
  globalThis.window = { confirm: (msg) => { confirms.push(msg); return true; } };
  initVoiceSettings(dom, {});
  await loadSessionVoiceSelect(session);
  assert.equal(dom.sVoice.value, '1');
  assert.equal(dom.sSystem.value, '你是角色甲。\n说话温柔。');
  dom.sVoice.value = '2';
  await dom.sVoice.fire('change');
  assert.equal(dom.sSystem.value, '你是角色乙。');
  assert.deepEqual(confirms, [], 'the player edited nothing, so no unsaved-edit warning should appear');
});

test('saving untouched settings does not rewrite a pack persona that has Windows line ends', async () => {
  const { dom, session, calls } = harness();
  globalThis.window = { confirm: () => true };
  initVoiceSettings(dom, {});
  await loadSessionVoiceSelect(session);
  assert.equal(dom.sVoice.value, '1');
  dom.sTemp.value = '.8';
  await dom.sSave.click();
  assert.equal(session.settings.temperature, 0.8);
  assert.ok(calls.includes('POST /api/chat/sessions'));
  assert.deepEqual(calls.filter(call => call.includes('/system-prompt')), [],
    'the persona was not edited, so the pack manifest must not be written');
});
