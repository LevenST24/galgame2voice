import assert from 'node:assert/strict';
import fs from 'node:fs';
import { state, loadState, addMessage, DEFAULT_SESSION_SETTINGS } from '../frontend/src/store.js';
import { initVoiceSettings, createCustomVoice, loadSessionVoiceSelect, handleRescanCharacters, populateScanOptions, invalidateScannedModels, ensureSessionVoice, deleteVoiceProfile, fetchVoiceProfiles, openSessionSettings, getActiveProfileId } from '../frontend/src/controllers/voice_settings.js';
import { persistSession } from '../frontend/src/session_api.js';
import { renderSessionList } from '../frontend/src/ui.js';
import { createTitleActions } from '../frontend/src/adv/actions.js';
import { createTitleScreen } from '../frontend/src/adv/title.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

const storage = new Map();
globalThis.localStorage = { getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value) };
globalThis.document = { getElementById: () => null, createElement: () => element() };
const response = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
const tick = () => new Promise(resolve => setTimeout(resolve, 0));
function element(value = '') {
  const listeners = {};
  return { value, disabled: false, textContent: '', children: [], style: { setProperty() {} },
    dataset: {},
    get innerHTML() { return this.html || ''; },
    set innerHTML(html) { this.html = html; this.children = []; },
    addEventListener: (name, handler) => { (listeners[name] ||= []).push(handler); },
    async fire(name) { for (const handler of listeners[name] || []) await handler(); },
    async click() { if (!this.disabled) await this.fire('click'); },
    appendChild(child) { this.children.push(child); },
    append(...nodes) { this.children.push(...nodes); },
    querySelectorAll: () => [],
    remove() {},
    classList: { contains: () => false, toggle() {}, add() {}, remove() {} } };
}
function setup(callbacks = {}) {
  loadState();
  const first = { id: 'first', title: 'First', settings: { ...DEFAULT_SESSION_SETTINGS }, messages: [] };
  const second = { id: 'second', title: 'Second', settings: { ...DEFAULT_SESSION_SETTINGS }, messages: [] };
  state.sessions = [first, second]; state.activeId = first.id;
  const dom = Object.fromEntries(Object.entries({ sCvName: 'New voice', sCvGpt: 'voice.ckpt',
    sCvSovits: 'voice.pth', sCvRef: 'ref.wav', sCvPromptText: 'こんにちは', sCvLang: 'ja',
    sCvCreate: '', sVoice: '', sVoiceRescan: '', sSave: '', sReset: '', sSystem: '', sTemp: '.7', sTopP: '1', sMaxTokens: '1024',
    sFreq: '0', sPres: '0', sCtx: '20', sAiAdaptiveVoice: 'true', sTtsSpeed: '1',
    sTtsTopK: '15', sTtsTopP: '1', sTtsTemp: '1' }).map(([name, value]) => [name, element(value)]));
  initVoiceSettings(dom, callbacks);
  return { first, second, dom };
}
let passed = 0;
{
  const { first, second, dom } = setup();
  let complete; const saves = [];
  globalThis.fetch = async (url, options) => {
    if (url === '/api/voice/profiles' && options.method === 'POST') return new Promise(resolve => { complete = resolve; });
    if (url === '/api/chat/sessions') saves.push(JSON.parse(options.body));
    return response({});
  };
  const pending = createCustomVoice(); await tick();
  state.activeId = second.id;
  complete(response({ id: 42, name: 'New voice' })); await pending;
  assert.equal(first.settings.voiceProfileId, 42);
  assert.equal(second.settings.voiceProfileId, null);
  assert.equal(saves[0].id, first.id);
  assert.equal(dom.sCvCreate.disabled, false); passed++;
}
{
  const { first, second } = setup(); let complete; const writes = [];
  globalThis.fetch = async (url, options) => {
    writes.push(url);
    return new Promise(resolve => { complete = resolve; });
  };
  const pending = createCustomVoice(); await tick();
  state.sessions = [second]; state.activeId = second.id;
  complete(response({ id: 43, name: 'New voice' })); await pending;
  assert.equal(first.settings.voiceProfileId, null);
  assert.equal(second.settings.voiceProfileId, null);
  assert.deepEqual(writes, ['/api/voice/profiles']); passed++;
}
{
  const { first, second, dom } = setup(); let complete;
  globalThis.fetch = () => new Promise(resolve => { complete = resolve; });
  const pending = loadSessionVoiceSelect(first);
  state.activeId = second.id; dom.sVoice.value = 'second-selection';
  complete(response({ profiles: [{ id: 1, name: 'Old voice' }], active_profile_id: 1 })); await pending;
  assert.equal(dom.sVoice.value, 'second-selection');
  assert.equal(dom.sVoice.children.length, 0); passed++;
}
{
  const { first, dom } = setup();
  globalThis.fetch = async () => response({ profiles: [{ id: 1, name: 'Active voice' }], active_profile_id: 1 });
  await loadSessionVoiceSelect(first);
  assert.equal(dom.sVoice.children.find(item => item.value === 1).disabled, false); passed++;
}
{
  const { first } = setup(); let body;
  globalThis.fetch = async (_url, options) => { body = options.body; return response({}); };
  const pending = persistSession(first); first.settings.voiceProfileId = 99; await pending;
  assert.equal(JSON.parse(body).voice_profile_id, null);
  assert.equal(JSON.parse(body).settings.voiceProfileId, null); passed++;
}
// Speed up request deadlines only, exercising the actual AbortController/finally paths.
const originalTimeout = globalThis.setTimeout;
globalThis.setTimeout = (callback, ms, ...args) => originalTimeout(callback, ms >= 15000 ? 5 : ms, ...args);
try {
  {
    const { dom } = setup(); let count = 0, signal;
    globalThis.fetch = async (_url, options) => { count++; signal = options.signal; return new Promise(() => {}); };
    const pending = createCustomVoice(); await tick();
    await createCustomVoice(); await pending;
    assert.equal(count, 1); assert.equal(signal.aborted, true);
    assert.equal(dom.sCvCreate.disabled, false); passed++;
  }
  {
    const { dom } = setup(); let signal;
    globalThis.fetch = async (url, options) => {
      if (url === '/api/chat/sessions') { signal = options.signal; return new Promise(() => {}); }
      return response({});
    };
    await dom.sSave.click();
    assert.equal(signal.aborted, true); assert.equal(dom.sSave.disabled, false); passed++;
  }
  {
    let closed = 0;
    const { first, dom } = setup({ closeModal() { closed++; } });
    first.settings.voiceProfileId = 1;
    dom.sessionModal = element();
    globalThis.fetch = async url => url.endsWith('/profiles')
      ? response({ profiles: [{ id: 1, name: 'Voice', system_prompt: 'Original prompt' }], active_profile_id: 1 })
      : response({});
    await loadSessionVoiceSelect(first);
    await openSessionSettings();
    dom.sSystem.value = 'Unsaved edited prompt';
    globalThis.fetch = async url => url.endsWith('/system-prompt')
      ? response({ detail: '角色包目录不可写，请检查权限' }, 400) : response({});
    await dom.sSave.click();
    assert.equal(closed, 0);
    assert.equal(dom.sSystem.value, 'Unsaved edited prompt');
    assert.equal(dom.sSave.disabled, false); passed++;
  }
  {
    const { first, dom } = setup();
    let rescanCalls = 0;
    globalThis.fetch = async url => {
      if (url === '/api/characters/rescan') {
        rescanCalls++;
        return response({ status: 'ok', discovered_count: 2 });
      }
      if (url.endsWith('/profiles')) {
        return response({ profiles: [{ id: 5, name: 'RescannedChar', system_prompt: 'Hello' }], active_profile_id: 5 });
      }
      return response({});
    };
    await loadSessionVoiceSelect(first);
    await handleRescanCharacters();
    assert.equal(rescanCalls, 1);
    assert.equal(dom.sVoiceRescan.disabled, false);
    assert.equal(dom.sSystem.disabled, true); // first session has no bound voiceProfileId yet
    first.settings.voiceProfileId = 5;
    await loadSessionVoiceSelect(first);
    assert.equal(dom.sSystem.disabled, false);
    assert.equal(dom.sSystem.value, 'Hello');
    passed++;
  }
} finally { globalThis.setTimeout = originalTimeout; }

const profiles = [
  { id: 1, name: 'A', system_prompt: 'A original' },
  { id: 2, name: 'B', system_prompt: 'B original' },
  { id: 3, name: 'C', system_prompt: 'C original' },
];
globalThis.window = { confirm: () => true };
function profileResponses(writes, available = profiles) {
  return async (url, options = {}) => {
    if (options.method === 'PUT') writes.push({ url, body: JSON.parse(options.body) });
    if (url === '/api/voice/profiles') return response({ profiles: available, active_profile_id: 1 });
    return response({ discovered_count: available.length });
  };
}
async function editB(dom) {
  dom.sVoice.value = '2';
  await dom.sVoice.fire('change');
  dom.sSystem.value = 'Only for B';
}
async function setupWithProfiles({ callbacks = {}, available = profiles, edit = false, sessionModal = false } = {}) {
  const { first, dom } = setup(callbacks);
  const writes = [];
  first.settings.voiceProfileId = 1;
  if (sessionModal) dom.sessionModal = element();
  globalThis.fetch = profileResponses(writes, available);
  await loadSessionVoiceSelect(first);
  if (edit) await editB(dom);
  return { first, dom, writes };
}
{
  const { first, dom, writes } = await setupWithProfiles({ edit: true });
  await dom.sVoiceRescan.click();
  assert.equal(dom.sVoice.value, '2'); assert.equal(dom.sSystem.value, 'Only for B');
  await dom.sSave.click();
  assert.deepEqual(writes, [{ url: '/api/characters/2/system-prompt', body: { system_prompt: 'Only for B' } }]);
  assert.equal(first.settings.voiceProfileId, 2); passed++;
}
{
  const { dom, writes } = await setupWithProfiles({ edit: true });
  dom.sSystem.value = '';
  await handleRescanCharacters();
  assert.equal(dom.sVoice.value, '2'); assert.equal(dom.sSystem.value, '');
  await dom.sSave.click();
  assert.equal(writes.length, 0); assert.equal(dom.sSystem.value, ''); passed++;
}
{
  const { first, dom, writes } = await setupWithProfiles({ edit: true });
  globalThis.fetch = profileResponses(writes, [profiles[0]]);
  await handleRescanCharacters(); await dom.sSave.click();
  assert.equal(dom.sVoice.value, '2'); assert.equal(dom.sSystem.value, 'Only for B');
  assert.equal(writes.length, 0); assert.equal(first.settings.voiceProfileId, 1); passed++;
}
{
  const { dom } = await setupWithProfiles({ edit: true });
  globalThis.fetch = async url => url === '/api/characters/rescan'
    ? response({ discovered_count: 3 }) : response({ detail: '暂时无法读取音色列表' }, 503);
  await handleRescanCharacters();
  assert.equal(dom.sVoice.value, '2'); assert.equal(dom.sSystem.value, 'Only for B');
  assert.equal(dom.sVoiceRescan.disabled, false); passed++;
}
{
  const { dom, writes } = await setupWithProfiles({ edit: true });
  const respond = globalThis.fetch; let complete;
  globalThis.fetch = (url, options) => url === '/api/characters/rescan'
    ? new Promise(resolve => { complete = resolve; }) : respond(url, options);
  const pending = handleRescanCharacters(); await tick();
  dom.sVoice.value = '3'; await dom.sVoice.fire('change'); dom.sSystem.value = 'Only for C';
  complete(response({ discovered_count: 3 })); await pending;
  assert.equal(dom.sVoice.value, '3'); assert.equal(dom.sSystem.value, 'Only for C');
  await dom.sSave.click();
  assert.equal(writes[0].url, '/api/characters/3/system-prompt'); passed++;
}
{
  const { dom, writes } = await setupWithProfiles({ edit: true });
  dom.sVoice.value = '1'; // A programmatic change must not silently write B's draft.
  await dom.sSave.click();
  assert.equal(writes.length, 0); assert.equal(dom.sSystem.value, 'Only for B'); passed++;
}
{
  const { first, dom } = await setupWithProfiles();
  let complete;
  globalThis.fetch = () => new Promise(resolve => { complete = resolve; });
  const pending = loadSessionVoiceSelect(first); await tick();
  await editB(dom);
  complete(response({ profiles, active_profile_id: 1 })); await pending;
  assert.equal(dom.sVoice.value, '2'); assert.equal(dom.sSystem.value, 'Only for B'); passed++;
}
{
  const { dom, writes } = await setupWithProfiles();
  globalThis.fetch = profileResponses(writes, [{ ...profiles[0], system_prompt: 'Updated in the rescanned package' }]);
  await handleRescanCharacters();
  assert.equal(dom.sVoice.value, '1');
  assert.equal(dom.sSystem.value, 'Updated in the rescanned package');
  await dom.sSave.click();
  assert.equal(writes.length, 0); passed++;
}
// A slow save must only acknowledge the submitted draft, not later edits.
for (const edit of [
  dom => { dom.sSystem.value = 'Another unsaved draft'; },
  dom => { dom.sSystem.value = 'Original before save'; },
  dom => { dom.sTemp.value = '.9'; },
  async dom => { dom.sVoice.value = '2'; await dom.sVoice.fire('change'); },
]) {
  let closed = 0;
  const available = [{ ...profiles[0], system_prompt: 'Original before save' }, { ...profiles[1] }];
  const { first, dom } = await setupWithProfiles({ callbacks: { closeModal() { closed++; } }, available, sessionModal: true });
  dom.sSystem.value = 'Submitted draft';
  let complete; const writes = [];
  const respond = profileResponses(writes, available);
  globalThis.fetch = (url, options) => url.endsWith('/system-prompt')
    ? new Promise(resolve => { complete = resolve; writes.push(JSON.parse(options.body)); })
    : respond(url, options);
  const pending = dom.sSave.click(); await tick();
  await edit(dom);
  const remainingPrompt = dom.sSystem.value;
  complete(response({ status: 'ok' })); await pending;
  assert.equal(closed, 0, 'saving an earlier draft must keep the newer editor open');
  assert.equal(dom.sSystem.value, remainingPrompt, 'voice synchronization must preserve later edits');
  assert.equal(writes[0].system_prompt, 'Submitted draft');
  assert.equal(first.settings.temperature, .7);
  assert.equal(dom.sSave.disabled, false); passed++;
}
{
  let closed = 0, complete;
  const { dom } = await setupWithProfiles({ callbacks: { closeModal() { closed++; } } });
  const respond = globalThis.fetch;
  globalThis.fetch = (url, options) => url === '/api/chat/sessions'
    ? new Promise(resolve => { complete = resolve; }) : respond(url, options);
  const pending = dom.sSave.click(); await tick();
  await openSessionSettings(); await tick(); // Close/reopen while persistence is pending.
  complete(response({})); await pending;
  assert.equal(closed, 0, 'an older save must not close a newly opened settings panel'); passed++;
}
{
  let closed = 0;
  const { dom } = await setupWithProfiles({ callbacks: { closeModal() { closed++; } } });
  await dom.sSave.click();
  assert.equal(closed, 1, 'unchanged successful saves should still close the panel'); passed++;
}
{
  const { dom } = await setupWithProfiles({ edit: true });
  dom.sTemp.value = '1.5';
  await dom.sReset.click();
  assert.equal(dom.sVoice.value, '2', 'resetting inference parameters must preserve the role');
  assert.equal(dom.sSystem.value, 'Only for B');
  assert.equal(Number(dom.sTemp.value), DEFAULT_SESSION_SETTINGS.temperature); passed++;
}
// 恢复默认 puts 语速 back to the bound pack's default_voice_params.speed (what a new chat with it starts at),
// and to the global default only when the pack declares none.
for (const [packSpeed, expected] of [[0.85, 0.85], [undefined, DEFAULT_SESSION_SETTINGS.ttsSpeed]]) {
  const { first, dom } = setup();
  dom.sTitle = element();
  first.settings.voiceProfileId = 3; first.settings.ttsSpeed = packSpeed ?? DEFAULT_SESSION_SETTINGS.ttsSpeed;
  const profile = { id: 3, name: '丛雨', system_prompt: '人设' };
  if (packSpeed !== undefined) profile.default_tts_speed = packSpeed;
  globalThis.fetch = async url => (url === '/api/voice/profiles'
    ? response({ profiles: [profile], active_profile_id: 3 })
    : response({}));
  await loadSessionVoiceSelect(first);
  await openSessionSettings();
  dom.sAiAdaptiveVoice.value = 'false'; await dom.sAiAdaptiveVoice.fire('change');
  dom.sTtsSpeed.value = '1.3'; await dom.sTtsSpeed.fire('input');
  await dom.sReset.click();
  assert.equal(Number(dom.sTtsSpeed.value), expected);
  dom.sAiAdaptiveVoice.value = 'false'; await dom.sAiAdaptiveVoice.fire('change');
  await dom.sSave.click();
  assert.equal(first.settings.ttsSpeed, expected);
  passed++;
}
// When refreshing the voice list fails (__unavailable__), 恢复默认 still falls back to the bound pack's cached speed.
{
  const { first, dom } = setup();
  dom.sTitle = element();
  first.settings.voiceProfileId = 3; first.settings.ttsSpeed = 1.3;
  const profile = { id: 3, name: '丛雨', system_prompt: '人设', default_tts_speed: 0.85 };
  let failProfiles = false;
  globalThis.fetch = async url => {
    if (url === '/api/voice/profiles') {
      if (failProfiles) return response({ detail: 'offline' }, 500);
      return response({ profiles: [profile], active_profile_id: 3 });
    }
    return response({});
  };
  await loadSessionVoiceSelect(first);
  failProfiles = true;
  await openSessionSettings();
  await tick();
  assert.equal(dom.sVoice.value, '__unavailable__');
  await dom.sReset.click();
  assert.equal(Number(dom.sTtsSpeed.value), 0.85);
  await dom.sSave.click();
  assert.equal(first.settings.ttsSpeed, 0.85);
  passed++;
}
for (const draft of ['', 'Custom persona draft']) {
  const { dom } = await setupWithProfiles();
  if (draft) { dom.sVoice.value = '__custom__'; await dom.sVoice.fire('change'); }
  const previous = dom.sVoice.value;
  dom.sSystem.value = draft;
  let confirmations = 0;
  window.confirm = () => { confirmations++; return false; };
  dom.sVoice.value = draft ? '' : '2'; await dom.sVoice.fire('change');
  assert.equal(confirmations, 1, 'cleared and custom persona drafts also need protection');
  assert.equal(dom.sVoice.value, previous);
  assert.equal(dom.sSystem.value, draft);
  window.confirm = () => true; passed++;
}
{
  let closed = 0; const writes = [];
  const { first, dom } = await setupWithProfiles({ callbacks: { closeModal() { closed++; } } });
  dom.sVoice.value = '__custom__'; await dom.sVoice.fire('change');
  globalThis.fetch = async (url, options) => { writes.push([url, options]); return response({}); };
  await dom.sSave.click();
  assert.equal(closed, 0, 'the session save button must not discard an uncreated voice');
  assert.equal(first.settings.voiceProfileId, 1);
  assert.equal(dom.sCvName.value, 'New voice');
  assert.equal(dom.sSave.disabled, false);
  assert.deepEqual(writes, []); passed++;
}
// Simulate actual select behavior: rebuilding options otherwise selects the first file.
function modelSelect() {
  const select = element();
  Object.defineProperty(select, 'innerHTML', { set() { this.children = []; this.value = ''; } });
  select.appendChild = function (option) { this.children.push(option); if (this.children.length === 1) this.value = option.value; };
  return select;
}
const models = {
  gpt_weights: ['a.ckpt', 'b.ckpt'].map(path => ({ path, name: path })),
  sovits_weights: ['a.pth', 'b.pth'].map(path => ({ path, name: path })),
  audio_files: ['a.wav', 'b.wav'].map(path => ({ path, name: path })),
};
{
  const { dom } = setup();
  for (const key of ['sCvGpt', 'sCvSovits', 'sCvRef']) dom[key] = modelSelect();
  invalidateScannedModels();
  globalThis.fetch = async () => response(models);
  await populateScanOptions();
  dom.sCvGpt.value = 'b.ckpt'; dom.sCvSovits.value = 'b.pth'; dom.sCvRef.value = 'b.wav';
  await populateScanOptions();
  assert.deepEqual([dom.sCvGpt.value, dom.sCvSovits.value, dom.sCvRef.value], ['b.ckpt', 'b.pth', 'b.wav']); passed++;

  invalidateScannedModels();
  globalThis.fetch = async () => response({ ...models, gpt_weights: [models.gpt_weights[0]] });
  await populateScanOptions(); await populateScanOptions();
  assert.equal(dom.sCvGpt.value, '', 'a missing selected file must require an explicit replacement');
  assert.equal(dom.sCvSovits.value, 'b.pth'); passed++;

  invalidateScannedModels();
  globalThis.fetch = async () => response({ detail: 'scan unavailable' }, 503);
  await populateScanOptions();
  assert.equal(dom.sCvSovits.value, 'b.pth', 'transient scan failures must preserve existing choices'); passed++;
}
{
  const { dom } = setup();
  dom.sCvGpt = modelSelect(); invalidateScannedModels();
  let complete, requests = 0;
  globalThis.fetch = () => { requests++; return new Promise(resolve => { complete = resolve; }); };
  const first = populateScanOptions(); const second = populateScanOptions();
  assert.equal(requests, 1, 'concurrent callers must share the same scan');
  invalidateScannedModels();
  globalThis.fetch = async () => response(models);
  await populateScanOptions();
  complete(response({ detail: 'older scan failed' }, 503)); await Promise.all([first, second]);
  assert.equal(dom.sCvGpt.value, 'a.ckpt', 'a stale error must not clear newer scan results'); passed++;
}
{
  // The voice list failed to load: saving other settings must keep the character binding.
  const { first, dom } = setup();
  first.settings.voiceProfileId = 1;
  const saves = [];
  globalThis.fetch = async (url, options = {}) => {
    if (url === '/api/voice/profiles') throw new TypeError('Failed to fetch');
    if (url === '/api/chat/sessions') saves.push(JSON.parse(options.body));
    return response({});
  };
  await loadSessionVoiceSelect(first);
  dom.sTemp.value = '0.9';
  await dom.sSave.click();
  assert.equal(first.settings.voiceProfileId, 1);
  assert.equal(first.settings.temperature, 0.9);
  assert.equal(saves.at(-1).voice_profile_id, 1); passed++;
}
{
  // The server clears its copies in the same delete; saving them again would only
  // move these chats to the top of the recents.
  const { first, second, dom } = setup();
  dom.sVoiceDelete = element();
  initVoiceSettings(dom);
  first.settings.voiceProfileId = 5; second.settings.voiceProfileId = 5;
  const saves = [];
  globalThis.fetch = async (url, options = {}) => {
    if (url === '/api/voice/profiles') return response({ profiles: [{ id: 5, name: 'Old' }, { id: 6, name: 'Other' }], active_profile_id: 6 });
    if (url === '/api/chat/sessions') saves.push(JSON.parse(options.body));
    return response({});
  };
  await loadSessionVoiceSelect(first);
  dom.sVoice.value = '5';
  await dom.sVoiceDelete.click(); await tick();
  assert.equal(first.settings.voiceProfileId, null);
  assert.equal(second.settings.voiceProfileId, null);
  assert.deepEqual(saves.filter(s => s.voice_profile_id === 5), [], 'the deleted voice must not be saved back');
  assert.ok(!saves.some(s => s.id === 'second'), 'an unbound old chat is not saved again'); passed++;
}
{
  // A missing binding stays explicit until the user chooses a replacement.
  const { first } = setup();
  first.settings.voiceProfileId = 9;
  const saves = [];
  globalThis.fetch = async (url, options = {}) => {
    if (url === '/api/voice/profiles') return response({ profiles: [{ id: 1, name: 'A' }], active_profile_id: 1 });
    if (url === '/api/voice/switch') return response({ detail: 'Profile not found' }, 404);
    if (url === '/api/chat/sessions') saves.push(JSON.parse(options.body));
    return response({});
  };
  await ensureSessionVoice(first, { silent: true }); await tick();
  assert.equal(first.settings.voiceProfileId, 9);
  assert.deepEqual(saves, [], 'a read-only missing-profile check cannot clear the server binding'); passed++;
}
{
  // A character created without a persona still saves its session settings cleanly.
  let closed = 0;
  const { first, dom } = setup({ closeModal() { closed++; } });
  first.settings.voiceProfileId = 4;
  dom.sessionModal = element();
  globalThis.fetch = async url => url === '/api/voice/profiles'
    ? response({ profiles: [{ id: 4, name: 'No persona', system_prompt: '' }], active_profile_id: 4 }) : response({});
  await loadSessionVoiceSelect(first);
  dom.sTopP.value = '0.8';
  await dom.sSave.click();
  assert.equal(first.settings.topP, 0.8);
  assert.equal(closed, 1); passed++;
}
async function withToastEnv(fn, { captureError = false, callbacks = {} } = {}) {
  const env = setup(callbacks);
  const toastRoot = element();
  toastRoot.id = 'toastRoot';
  toastRoot.querySelectorAll = () => toastRoot.children;
  const previousDocument = globalThis.document;
  globalThis.document = {
    getElementById: id => (id === 'toastRoot' ? toastRoot : null),
    createElement: () => element(),
  };
  const errors = [];
  const originalError = console.error;
  if (captureError) console.error = (...args) => errors.push(args);
  try {
    await fn({ ...env, toastRoot, errors });
  } finally {
    for (const toast of [...toastRoot.children]) clearTimeout(toast._timer);
    if (captureError) console.error = originalError;
    globalThis.document = previousDocument;
  }
}
async function prepareDeleteProfileError(dom, detail) {
  globalThis.window = { confirm: () => true };
  dom.sVoiceDelete = element();
  dom.sVoice.value = '2';
  globalThis.fetch = async (url, options = {}) => {
    if (url === '/api/voice/profiles') return response({ profiles: [{ id: 1, name: 'A' }, { id: 2, name: 'B' }], active_profile_id: 1 });
    if (url === '/api/voice/profiles/2' && options.method === 'DELETE') return response({ detail }, 500);
    return response({});
  };
  await loadSessionVoiceSelect();
}
const cnProfiles = [
  { id: 1, name: '角色1', system_prompt: '人设1' },
  { id: 2, name: '角色2', system_prompt: '人设2' },
];
function deferProfilesFetch(catalog, onPutPrompt = null) {
  let resolveFetch;
  let deferred = false;
  globalThis.fetch = async (url, options = {}) => {
    if (url === '/api/voice/profiles' && !deferred) {
      deferred = true;
      return new Promise(resolve => {
        resolveFetch = () => resolve(response({ profiles: catalog, active_profile_id: 1 }));
      });
    }
    if (url === '/api/voice/profiles') return response({ profiles: catalog, active_profile_id: 1 });
    if (onPutPrompt && url.includes('/system-prompt') && options.method === 'PUT') {
      onPutPrompt(JSON.parse(options.body));
      return response({ status: 'ok' });
    }
    return response({});
  };
  return () => resolveFetch();
}
// A rescan that rejected a package shows the server's notice, once, instead of the success toast.
await withToastEnv(async ({ toastRoot }) => {
  const warning = "角色包「broken_folder（坏掉的角色）」不合格：情感 'gentle' 的参考音频时长 1.00 秒，不在 3 到 10 秒范围内: gentle.wav。";
  globalThis.fetch = async (url) => {
    if (url === '/api/characters/rescan') return response({ status: 'ok', discovered_count: 1, catalog_warning: warning });
    if (url === '/api/voice/profiles') {
      return response({ profiles: [{ id: 1, name: '有效角色' }], active_profile_id: 1, catalog_warning: warning });
    }
    return response({});
  };
  await handleRescanCharacters();
  assert.deepEqual(toastRoot.children.map(toast => [toast.className, toast.dataset.msg]), [['toast toast-error', warning]]);
  passed++;
});
// A failed rescan shows the server's reason (e.g. a duplicate package id) instead of only a generic line.
await withToastEnv(async ({ toastRoot }) => {
  const detail = '扫描角色包失败: 角色包 ID 重复：ann；请修改 manifest.json 中的 id，然后到「设置中心 → 角色与会话」点「扫描」。';
  globalThis.fetch = async url => (url === '/api/characters/rescan' ? response({ detail }, 500) : response({}));
  await handleRescanCharacters();
  assert.equal(toastRoot.children.length, 1);
  assert.match(toastRoot.children[0].dataset.msg, /角色包 ID 重复：ann/);
  passed++;
}, { captureError: true });
// The rescan endpoint prefixes every 500 with 「扫描角色包失败: 」; raw English or OS errors after that prefix still fall back.
for (const detail of [
  '扫描角色包失败: disk I/O error',
  "扫描角色包失败: [WinError 5] Access is denied: 'characters'",
]) {
  await withToastEnv(async ({ toastRoot }) => {
    globalThis.fetch = async url => (url === '/api/characters/rescan' ? response({ detail }, 500) : response({}));
    await handleRescanCharacters();
    assert.equal(toastRoot.children.length, 1);
    assert.equal(toastRoot.children[0].dataset.msg, '扫描角色包失败：现有角色包列表保持不变，请检查角色包目录后重试');
    passed++;
  }, { captureError: true });
}
await withToastEnv(async ({ toastRoot, errors }) => {
  globalThis.fetch = async () => response({ detail: 'Internal engine error 500' }, 500);
  await createCustomVoice();
  assert.equal(toastRoot.children.length, 1);
  const toast = toastRoot.children[0];
  assert.equal(toast.dataset.msg, '音色创建失败：当前输入已保留，请检查参考音频与模型文件后重试');
  assert.doesNotMatch(toast.dataset.msg, /Internal engine error|500/);
  assert.ok(errors.length > 0);
  passed++;
}, { captureError: true });
await withToastEnv(async ({ toastRoot }) => {
  const full = '本机磁盘空间不足，数据没能保存。请清理磁盘空间后重试。';
  globalThis.fetch = async () => response({ detail: full }, 400);
  await createCustomVoice();
  assert.equal(toastRoot.children.length, 1);
  assert.equal(toastRoot.children[0].dataset.msg, full);
  passed++;
}, { captureError: true });
await withToastEnv(async ({ toastRoot, errors }) => {
  globalThis.fetch = async () => response({ detail: 'Filesystem permission denied' }, 500);
  await handleRescanCharacters();
  assert.equal(toastRoot.children.length, 1);
  const toast = toastRoot.children[0];
  assert.equal(toast.dataset.msg, '扫描角色包失败：现有角色包列表保持不变，请检查角色包目录后重试');
  assert.doesNotMatch(toast.dataset.msg, /permission denied|Filesystem/);
  assert.ok(errors.length > 0);
  passed++;
}, { captureError: true });
await withToastEnv(async ({ dom, toastRoot, errors }) => {
  await prepareDeleteProfileError(dom, 'SQLite disk I/O error');
  await deleteVoiceProfile();
  assert.equal(toastRoot.children.length, 1);
  const toast = toastRoot.children[0];
  assert.equal(toast.dataset.msg, '音色删除失败：该音色已被保留，请稍后重试；若仍失败，请打开「运行状态」检查服务');
  assert.doesNotMatch(toast.dataset.msg, /disk I\/O|SQLite/);
  assert.ok(errors.length > 0);
  passed++;
}, { captureError: true });
await withToastEnv(async ({ dom, toastRoot }) => {
  await prepareDeleteProfileError(dom, '');
  dom.sCustomVoiceBox = element(); dom.sCvGpt = modelSelect(); let scans = 0;
  globalThis.fetch = async (url, options = {}) => {
    if (url === '/api/voice/scan-models') return response({ gpt_weights: ++scans === 1 ? [{ path: 'characters/b/b.ckpt', name: 'b.ckpt' }] : [], sovits_weights: [], audio_files: [] });
    if (url === '/api/voice/profiles') return response({ profiles: [], active_profile_id: null });
    if (url === '/api/voice/profiles/2' && options.method === 'DELETE') {
      return response({ status: 'deleted', profile_id: 2, moved_to: 'data/deleted_characters/b-20261124-120000' });
    }
    return response({});
  };
  invalidateScannedModels(); await populateScanOptions();
  await deleteVoiceProfile(); await populateScanOptions();
  const msg = toastRoot.children.at(-1).dataset.msg;
  assert.match(msg, /^音色「B」已删除/);
  assert.match(msg, /角色包文件夹已移到「data\/deleted_characters\/b-20261124-120000」/);
  assert.match(msg, /再在「设置中心 → 角色与会话」里点「扫描」/);
  assert.equal(scans, 2); assert.equal(dom.sCvGpt.value, '');
  passed++;
}, { captureError: true });
await withToastEnv(async ({ dom, toastRoot }) => {
  const full = '本机磁盘空间不足，数据没能保存。请清理磁盘空间后重试。';
  await prepareDeleteProfileError(dom, full);
  await deleteVoiceProfile();
  assert.equal(toastRoot.children.length, 1);
  assert.equal(toastRoot.children[0].dataset.msg, full);
  passed++;
}, { captureError: true });
await withToastEnv(async ({ first, second, dom, toastRoot }) => {
  // Deleting a voice unbinds its old chats without making them the most recent ones.
  globalThis.window = { confirm: () => true };
  dom.sVoiceDelete = element();
  initVoiceSettings(dom);
  first.settings.voiceProfileId = 1; first.updatedAt = 3000;
  second.settings.voiceProfileId = 2; second.updatedAt = 1000;
  const saved = [];
  globalThis.fetch = async (url, options = {}) => {
    if (url === '/api/voice/profiles') return response({ profiles: [{ id: 1, name: 'A' }, { id: 2, name: 'B' }], active_profile_id: 1 });
    if (url === '/api/chat/sessions' && options.method === 'POST') saved.push(JSON.parse(options.body).id);
    return response({});
  };
  await loadSessionVoiceSelect(first);
  dom.sVoice.value = '2';
  await dom.sVoiceDelete.click(); await tick();
  assert.equal(second.settings.voiceProfileId, null, 'the deleted voice is unbound locally');
  assert.equal(second.updatedAt, 1000, 'an old chat must not become the most recent one');
  assert.equal(first.updatedAt, 3000);
  assert.ok(!saved.includes(second.id), 'the server already unbound its copy; saving again would reorder it');
  assert.match(toastRoot.children.at(-1).dataset.msg, /解除了 1 个会话的绑定/);
  passed++;
});
await withToastEnv(async ({ first, second, dom, toastRoot }) => {
  // 1. Initial catalog load to populate voiceProfiles cache
  globalThis.fetch = async () => response({ profiles: cnProfiles, active_profile_id: 1 });
  await loadSessionVoiceSelect(first);

  // Set second session with voiceProfileId: 2, leaving dom.sVoice with previous value ('1')
  first.settings.voiceProfileId = 1;
  second.settings.voiceProfileId = 2;
  state.activeId = second.id;
  dom.sVoice.value = '1';

  const promptWrites = [];
  const resolveProfilesFetch = deferProfilesFetch(cnProfiles, body => promptWrites.push(body));

  // Open session settings for second session while GET /api/voice/profiles is pending
  const openPromise = openSessionSettings();

  // Verify: instantly upon opening, dom.sVoice.value must synchronously be '2'
  assert.equal(dom.sVoice.value, '2', 'sVoice.value should be synchronously initialized to 2');

  // Case 1: Modify session parameters and save before voice profiles fetch finishes
  second.title = '更新后的会话2';
  dom.sTemp.value = '0.85';
  await dom.sSave.click();
  assert.equal(second.settings.voiceProfileId, 2, 'voiceProfileId should remain 2 after immediate save');
  assert.equal(second.settings.temperature, 0.85, 'temperature should be saved');
  assert.ok(!toastRoot.children.some(t => (t.dataset?.msg || '').includes('人设草稿与当前角色不一致')),
    'should not falsely report persona draft mismatch');

  // Case 2: Modify character persona in #sSystem while loadSessionVoiceSelect is in flight, then resolve fetch
  dom.sSystem.value = '修改后的角色2人设';
  resolveProfilesFetch();
  await openPromise;
  await tick();

  assert.equal(dom.sVoice.value, '2', 'sVoice.value should remain 2 after profiles list resolves with edited persona');
  await dom.sSave.click();
  assert.equal(second.settings.voiceProfileId, 2, 'voiceProfileId should remain 2 after saving edited persona');
  assert.equal(promptWrites.length, 1, 'edited prompt should be written to backend');
  assert.equal(promptWrites[0].system_prompt, '修改后的角色2人设');
  // Case 3: Session with deleted/missing role (id 99 not in profiles catalog)
  // Synchronously initializes #sVoice to '99' and immediate save preserves voiceProfileId: 99
  // without triggering a false "persona draft mismatch" error toast.
  second.settings.voiceProfileId = 99;
  dom.sVoice.value = '1';
  const resolveMissingFetch = deferProfilesFetch(cnProfiles);

  const openPromiseMissing = openSessionSettings();
  assert.equal(dom.sVoice.value, '99', 'sVoice.value should be synchronously initialized to 99 for missing role');

  second.title = '缺少角色包的会话';
  dom.sTemp.value = '0.9';
  await dom.sSave.click();
  assert.equal(second.settings.voiceProfileId, 99, 'voiceProfileId should remain 99 after immediate save');
  assert.equal(second.settings.temperature, 0.9, 'temperature should be saved');
  assert.ok(!toastRoot.children.some(t => (t.dataset?.msg || '').includes('人设草稿与当前角色不一致')),
    'should not report persona draft mismatch for missing profile on immediate save');

  resolveMissingFetch();
  await openPromiseMissing;
  await tick();

  passed++;
});
{
  const { first, second, dom } = setup();
  globalThis.fetch = async () => response({ profiles: cnProfiles, active_profile_id: 1 });
  await loadSessionVoiceSelect(first);

  // Test A: Session without character binding resets leftover selection to empty string
  second.settings.voiceProfileId = null;
  state.activeId = second.id;
  dom.sVoice.value = '2'; // leftover selection from prior session
  dom.sVoice.children = []; // simulate empty select without "" option

  const resolveProfilesFetch = deferProfilesFetch(cnProfiles);

  const openPromise = openSessionSettings();
  assert.equal(dom.sVoice.value, '', 'sVoice.value should synchronously reset to empty string for unbound session');

  resolveProfilesFetch();
  await openPromise;
  await tick();

  // Test B: First time opening for session with voiceProfileId: 2 when select has no options
  first.settings.voiceProfileId = 2;
  state.activeId = first.id;
  dom.sVoice.value = '';
  dom.sVoice.children = [];

  const resolveProfilesFetchB = deferProfilesFetch(cnProfiles);

  const openPromiseB = openSessionSettings();
  assert.equal(dom.sVoice.value, '2', 'sVoice.value should be 2 on first open even with empty select element');
  const placeholderOpt = (dom.sVoice.options || dom.sVoice.children).find(o => String(o.value) === '2');
  assert.ok(placeholderOpt, 'placeholder option for character 2 should be inserted');
  assert.equal(placeholderOpt.textContent, '角色2');

  resolveProfilesFetchB();
  await openPromiseB;
  await tick();
  passed++;
}
await withToastEnv(async ({ first, dom, toastRoot }) => {
  // Cold start: empty voiceProfiles cache in memory
  globalThis.fetch = async () => response({ profiles: [], active_profile_id: null });
  await fetchVoiceProfiles();

  // Session has voiceProfileId: 2, but voiceProfiles is empty
  first.settings.voiceProfileId = 2;
  first.title = '冷启动会话';
  state.activeId = first.id;
  dom.sVoice.value = '';
  dom.sVoice.children = [];

  const resolveColdFetch = deferProfilesFetch(cnProfiles);

  const openPromise = openSessionSettings();
  // Synchronously before catalog arrives:
  assert.equal(dom.sVoice.value, '2', 'sVoice.value should be synchronously 2 even on cold catalog');
  const placeholder = (dom.sVoice.options || dom.sVoice.children).find(o => String(o.value) === '2');
  assert.ok(placeholder, 'placeholder option should exist before catalog loads');
  assert.equal(placeholder.textContent, '#2', 'placeholder shows the voice id before the catalog loads');

  // Immediate save before catalog resolves:
  dom.sTemp.value = '0.65';
  await dom.sSave.click();
  assert.equal(first.settings.voiceProfileId, 2, 'voiceProfileId should remain 2 after immediate cold save');
  assert.equal(first.settings.temperature, 0.65, 'temperature should be saved');
  assert.ok(!toastRoot.children.some(t => (t.dataset?.msg || '').includes('人设草稿与当前角色不一致')),
    'should not falsely report persona draft mismatch on cold save');

  resolveColdFetch();
  await openPromise;
  await tick();

  assert.equal(dom.sVoice.value, '2', 'sVoice.value should remain 2 after cold catalog resolves');
  passed++;
});
{
  // (a) Failed voice switch clears loaded badge and allows deleting the voice;
  // (b) Sole voice profile in catalog can be deleted directly.
  const { first, dom } = setup();
  dom.sVoiceActive = element();
  dom.sVoiceDelete = element();
  initVoiceSettings(dom);
  globalThis.window = { confirm: () => true };

  const deletedIds = [];
  let catalog = [
    { id: 1, name: '损坏音色', system_prompt: '' },
    { id: 2, name: '备用音色', system_prompt: '' },
  ];
  let serverActiveId = 1;
  globalThis.fetch = async (url, options = {}) => {
    if (url === '/api/voice/profiles' && (!options.method || options.method === 'GET')) {
      return response({ profiles: catalog, active_profile_id: serverActiveId });
    }
    if (url === '/api/voice/switch' && options.method === 'POST') {
      return response({ detail: '无法连接 GPT-SoVITS 语音引擎' }, 502);
    }
    if (url.startsWith('/api/voice/profiles/') && options.method === 'DELETE') {
      const id = Number(url.split('/').pop());
      deletedIds.push(id);
      catalog = catalog.filter(p => p.id !== id);
      serverActiveId = catalog[0]?.id ?? null;
      return response({ status: 'deleted' });
    }
    return response({});
  };

  first.settings.voiceProfileId = 1;
  await ensureSessionVoice(first, { silent: true });
  await openSessionSettings(); await tick();
  assert.equal(dom.sVoiceActive.textContent, '', 'switch failure must not mark fallback profile as currently loaded');
  assert.equal(
    dom.sVoice.children.some(opt => String(opt.textContent).includes('当前加载')),
    false,
    'dropdown options must not show (当前加载) after switch failure',
  );
  dom.sVoice.value = '1';
  await dom.sVoiceDelete.click();
  assert.deepEqual(deletedIds, [1], 'failed profile must be deletable when engine is offline');

  // Now only profile 2 remains in the catalog; fresh init simulates normal state with a single voice.
  initVoiceSettings(dom);
  first.settings.voiceProfileId = 2;
  await openSessionSettings(); await tick();
  dom.sVoice.value = '2';
  await dom.sVoiceDelete.click();
  assert.deepEqual(deletedIds, [1, 2], 'sole remaining voice profile must be deletable without another voice to switch to');
  passed++;
}
async function setupDraftSaveSession({ voiceProfileId = null, catalog = [], activeProfileId = null, onClose }) {
  const { first, dom } = setup({ closeModal: onClose });
  dom.sessionModal = element();
  first.settings.voiceProfileId = voiceProfileId;
  first.settings.temperature = 0.7;
  dom.sCvName.value = '';
  dom.sCvPromptText.value = '';
  dom.sSystem.value = '';
  const saves = [];
  globalThis.fetch = async (url, options = {}) => {
    if (url === '/api/voice/profiles') return response({ profiles: catalog, active_profile_id: activeProfileId });
    if (url === '/api/chat/sessions') {
      saves.push(JSON.parse(options.body));
      return response({});
    }
    return response({});
  };
  await loadSessionVoiceSelect(first);
  return { first, dom, saves };
}
{
  // First-use scenario: no voice profiles exist, session not bound to any voice.
  // sVoice defaults to '__custom__'. Modifying inference parameters like temperature
  // must save successfully without being blocked by custom voice creation prompt,
  // while keeping voiceProfileId as null.
  // Conversely, if custom voice draft fields are filled (e.g. sCvName), saving must be blocked.
  let closed = 0;
  const { first, dom, saves } = await setupDraftSaveSession({ onClose: () => { closed++; } });
  assert.equal(dom.sVoice.value, '__custom__', 'first-use without voices should auto-select __custom__');

  // 1. Without drafting custom voice (clean empty strings), user modifies temperature and saves:
  dom.sCvName.value = '';
  dom.sCvPromptText.value = '';
  dom.sSystem.value = '';
  dom.sTemp.value = '0.35';
  await dom.sSave.click();

  assert.equal(first.settings.temperature, 0.35, 'temperature should be updated');
  assert.equal(first.settings.voiceProfileId, null, 'voiceProfileId should remain null');
  assert.equal(saves.length, 1, 'session should be persisted to server');
  assert.equal(saves[0].settings.temperature, 0.35);
  assert.equal(saves[0].voice_profile_id, null);
  assert.equal(closed, 1, 'settings modal should close after successful save');
  assert.equal(dom.sSave.disabled, false);

  // 1b. Whitespace-only custom voice fields are also treated as untouched:
  dom.sCvName.value = '   ';
  dom.sCvPromptText.value = '  ';
  dom.sSystem.value = ' ';
  dom.sTemp.value = '0.4';
  await dom.sSave.click();

  assert.equal(first.settings.temperature, 0.4, 'temperature should be updated with whitespace inputs');
  assert.equal(first.settings.voiceProfileId, null);
  assert.equal(saves.length, 2);
  assert.equal(saves[1].settings.temperature, 0.4);
  assert.equal(closed, 2);

  // 2. If user drafted sCvName, save must be intercepted:
  dom.sCvName.value = 'My New Voice Draft';
  dom.sCvPromptText.value = '';
  dom.sSystem.value = '';
  dom.sTemp.value = '0.9';
  await dom.sSave.click();
  assert.equal(first.settings.temperature, 0.4, 'temperature must not update when sCvName is present');
  assert.equal(saves.length, 2, 'no additional server persistence should occur');
  assert.equal(closed, 2, 'modal should not close');
  assert.equal(dom.sCvName.value, 'My New Voice Draft', 'sCvName must be preserved');

  // 3. If user drafted sCvPromptText, save must be intercepted:
  dom.sCvName.value = '';
  dom.sCvPromptText.value = 'Sample speech reference text';
  dom.sTemp.value = '0.9';
  await dom.sSave.click();
  assert.equal(first.settings.temperature, 0.4, 'temperature must not update when sCvPromptText is present');
  assert.equal(saves.length, 2);
  assert.equal(closed, 2);
  assert.equal(dom.sCvPromptText.value, 'Sample speech reference text');

  // 4. If user drafted sSystem persona, save must be intercepted:
  dom.sCvPromptText.value = '';
  dom.sSystem.value = 'You are a friendly assistant.';
  dom.sTemp.value = '0.9';
  await dom.sSave.click();
  assert.equal(first.settings.temperature, 0.4, 'temperature must not update when sSystem persona is present');
  assert.equal(saves.length, 2);
  assert.equal(closed, 2);
  assert.equal(dom.sSystem.value, 'You are a friendly assistant.');

  // 5. When drafts are cleared back to empty, save unblocks and succeeds:
  dom.sSystem.value = '';
  dom.sTemp.value = '0.85';
  await dom.sSave.click();
  assert.equal(first.settings.temperature, 0.85, 'clearing draft unblocks saving');
  assert.equal(saves.length, 3);
  assert.equal(saves[2].settings.temperature, 0.85);
  assert.equal(closed, 3);

  passed++;
}
{
  // When voice profiles DO exist but current session is unbound, switching to __custom__
  // must intercept save even if draft fields are empty.
  let closed = 0;
  const { first, dom, saves } = await setupDraftSaveSession({
    catalog: [{ id: 1, name: 'Existing voice' }],
    activeProfileId: 1,
    onClose: () => { closed++; },
  });
  assert.equal(dom.sVoice.value, '', 'unbound session with profiles should default to ""');
  dom.sVoice.value = '__custom__';
  dom.sTemp.value = '0.45';
  await dom.sSave.click();

  assert.equal(first.settings.temperature, 0.7, 'save must be blocked when voices exist and __custom__ is manually chosen');
  assert.equal(saves.length, 0);
  assert.equal(closed, 0);
  assert.equal(dom.sSave.disabled, false);

  passed++;
}
{
  // When no voice profiles exist but current session ALREADY has a voice bound (e.g. 99),
  // switching to __custom__ must intercept save to prevent accidental unbinding.
  let closed = 0;
  const { first, dom, saves } = await setupDraftSaveSession({
    voiceProfileId: 99,
    onClose: () => { closed++; },
  });
  assert.equal(dom.sVoice.value, '99', 'already-bound session should retain binding even if catalog is empty');
  dom.sVoice.value = '__custom__';
  dom.sTemp.value = '0.55';
  await dom.sSave.click();

  assert.equal(first.settings.temperature, 0.7, 'save must be blocked when session has voiceProfileId and __custom__ is chosen');
  assert.equal(first.settings.voiceProfileId, 99, 'existing binding must not be wiped');
  assert.equal(saves.length, 0);
  assert.equal(closed, 0);
  assert.equal(dom.sSave.disabled, false);

  passed++;
}
// Unbound session deduplicates repeated catalog_warning during turnstart background sync
await withToastEnv(async ({ first, toastRoot }) => {
  const poppedToasts = [];
  const originalAppendChild = toastRoot.appendChild.bind(toastRoot);
  toastRoot.appendChild = (child) => {
    poppedToasts.push(child);
    originalAppendChild(child);
  };
  const expireToasts = () => {
    for (const toast of toastRoot.children) clearTimeout(toast._timer);
    toastRoot.children = [];
  };

  const warningA = '角色目录警告：包 A 缺失 weights';
  const warningB = '角色目录警告：包 B 损坏';
  let currentWarning = warningA;

  globalThis.fetch = async (url) => {
    if (url === '/api/characters/rescan') {
      return response({ status: 'ok', discovered_count: 0, catalog_warning: currentWarning });
    }
    if (url === '/api/voice/profiles') {
      return response({
        profiles: [{ id: 1, name: '有效角色' }],
        active_profile_id: 1,
        catalog_warning: currentWarning,
      });
    }
    return response({});
  };

  assert.equal(first.settings.voiceProfileId, null);
  await ensureSessionVoice(first, { silent: true });
  assert.equal(poppedToasts.length, 1, 'First silent turn should display catalog warning');
  assert.equal(poppedToasts[0].dataset.msg, warningA);

  expireToasts();
  await ensureSessionVoice(first, { silent: true });
  assert.equal(poppedToasts.length, 1, 'Second silent turn with same catalog warning must not pop a new toast');

  currentWarning = warningB;
  await ensureSessionVoice(first, { silent: true });
  assert.equal(poppedToasts.length, 2, 'Silent turn with changed catalog warning should pop new toast');
  assert.equal(poppedToasts[1].dataset.msg, warningB);

  expireToasts();
  await loadSessionVoiceSelect(first);
  assert.equal(poppedToasts.length, 3, 'User active loadSessionVoiceSelect should pop toast even with same warning');
  assert.equal(poppedToasts[2].dataset.msg, warningB);

  expireToasts();
  await fetchVoiceProfiles();
  assert.equal(poppedToasts.length, 4, 'User active fetchVoiceProfiles should pop toast');
  assert.equal(poppedToasts[3].dataset.msg, warningB);

  expireToasts();
  await handleRescanCharacters();
  assert.equal(poppedToasts.length, 5, 'User active handleRescanCharacters should pop toast with catalog warning');
  assert.equal(poppedToasts[4].dataset.msg, warningB);

  expireToasts();
  await ensureSessionVoice(first, { silent: true });
  assert.equal(poppedToasts.length, 5, 'Silent turn following user-initiated warning must not duplicate toast');

  expireToasts();
  currentWarning = null;
  await ensureSessionVoice(first, { silent: true });
  assert.equal(poppedToasts.length, 5, 'Silent turn when catalog warning is null should not pop toast');

  currentWarning = warningB;
  await ensureSessionVoice(first, { silent: true });
  assert.equal(poppedToasts.length, 6, 'Silent turn when warning returns after clear should pop toast again');
  assert.equal(poppedToasts[5].dataset.msg, warningB);

  passed++;
});
{
  // Regression test for X3:
  // Switching from A (id=1) to B (id=2) fails -> delete failed voice B.
  // getActiveProfileId() should recover to 1, and dropdown should display A (当前加载).
  let headerRendered = 0;
  const { first, dom } = setup({ renderHeader: () => { headerRendered++; } });
  dom.sVoiceActive = element();
  dom.sVoiceDelete = element();
  initVoiceSettings(dom, { renderHeader: () => { headerRendered++; } });
  globalThis.window = { confirm: () => true };

  const deletedIds = [];
  let catalog = [
    { id: 1, name: '音色A', system_prompt: '人设A' },
    { id: 2, name: '音色B', system_prompt: '人设B' },
  ];
  let serverActiveId = 1;
  globalThis.fetch = async (url, options = {}) => {
    if (url === '/api/voice/profiles' && (!options.method || options.method === 'GET')) {
      return response({ profiles: catalog, active_profile_id: serverActiveId });
    }
    if (url === '/api/voice/switch' && options.method === 'POST') {
      const body = JSON.parse(options.body);
      if (body.profile_id === 2) {
        return response({ detail: '无法连接 GPT-SoVITS 语音引擎' }, 502);
      }
      serverActiveId = body.profile_id;
      return response({ profile_id: body.profile_id, profile: catalog.find(c => c.id === body.profile_id)?.name });
    }
    if (url.startsWith('/api/voice/profiles/') && options.method === 'DELETE') {
      const id = Number(url.split('/').pop());
      deletedIds.push(id);
      catalog = catalog.filter(p => p.id !== id);
      return response({ status: 'deleted' });
    }
    return response({});
  };

  // 1. Initial state: server active is A (1)
  await fetchVoiceProfiles();
  assert.equal(getActiveProfileId(), 1, 'initially active profile is A (1)');

  // 2. Switch to B (2) fails
  first.settings.voiceProfileId = 2;
  await ensureSessionVoice(first, { silent: true });
  assert.equal(getActiveProfileId(), null, 'activeProfileId becomes null after switch failure');

  // 3. Delete failed voice B (2)
  await openSessionSettings(); await tick();
  dom.sVoice.value = '2';
  headerRendered = 0;
  await dom.sVoiceDelete.click();
  assert.deepEqual(deletedIds, [2], 'failed voice B was deleted');

  // 4. Verification after deletion: activeProfileId restores to A (1), and dropdown shows (当前加载)
  assert.equal(getActiveProfileId(), 1, 'activeProfileId must restore to 1 after deleting failed switch target');
  assert.ok(headerRendered > 0, 'renderHeader must be invoked to update stage character upon deletion recovery');
  assert.equal(dom.sVoiceActive.textContent, '当前加载：音色A', 'sVoiceActive shows loaded voice A');
  const optionA = dom.sVoice.children.find(opt => opt.value === 1);
  assert.ok(optionA, 'option for voice A exists in dropdown');
  assert.equal(optionA.textContent, '音色A（当前加载）', 'voice A displays （当前加载） in dropdown');

  // 5. Subsequent fetchVoiceProfiles() preserves activeProfileId as 1
  await fetchVoiceProfiles();
  assert.equal(getActiveProfileId(), 1, 'subsequent fetchVoiceProfiles retains recovered activeProfileId 1');

  passed++;
}
{
  // Test external removal / rescan recovery:
  // When failed switch target is deleted externally (not in current voiceProfiles catalog),
  // fetchVoiceProfiles() restores activeProfileId to server active voice and calls renderHeader.
  let headerRendered = 0;
  const { first, dom } = setup({ renderHeader: () => { headerRendered++; } });
  dom.sVoiceActive = element();
  initVoiceSettings(dom, { renderHeader: () => { headerRendered++; } });

  let catalog = [
    { id: 1, name: '音色A', system_prompt: '' },
    { id: 2, name: '音色B', system_prompt: '' },
  ];
  let serverActiveId = 1;
  globalThis.fetch = async (url, options = {}) => {
    if (url === '/api/voice/profiles') {
      return response({ profiles: catalog, active_profile_id: serverActiveId });
    }
    if (url === '/api/voice/switch') {
      return response({ detail: '无法连接 GPT-SoVITS 语音引擎' }, 502);
    }
    return response({});
  };

  await fetchVoiceProfiles();
  assert.equal(getActiveProfileId(), 1);

  // Switch to voice 2 fails
  first.settings.voiceProfileId = 2;
  await ensureSessionVoice(first, { silent: true });
  assert.equal(getActiveProfileId(), null);

  // Catalog update simulates external deletion (e.g., rescan or another tab)
  catalog = [{ id: 1, name: '音色A', system_prompt: '' }];
  headerRendered = 0;
  await fetchVoiceProfiles();

  assert.equal(getActiveProfileId(), 1, 'activeProfileId restores to 1 when failed target is removed from catalog');
  assert.ok(headerRendered > 0, 'renderHeader called on catalog-driven recovery');
  assert.equal(dom.sVoiceActive.textContent, '当前加载：音色A');

  passed++;
}
// With voice off (「暂时只用文字」), a switch that fails because the engine is down stays quiet;
// with voice on, the same failure still tells the user where to look.
for (const voiceOn of [false, true]) {
  await withToastEnv(async ({ first, toastRoot }) => {
    globalThis.fetch = async url => (String(url).includes('/switch')
      ? response({ detail: '语音模型尚未加载。' }, 502)
      : response({ profiles: [{ id: 1, name: 'A' }], active_profile_id: null }));
    first.settings.voiceProfileId = 1;
    await ensureSessionVoice(first);
    const notReady = toastRoot.children.filter(toast => String(toast.dataset.msg).startsWith('语音引擎还没准备好'));
    assert.equal(notReady.length, voiceOn ? 1 : 0);
    passed++;
  }, { captureError: true, callbacks: { isVoiceEnabled: () => voiceOn } });
}
// Free memory or VRAM too low to load the model: say so instead of blaming the engine.
await withToastEnv(async ({ first, toastRoot }) => {
  const lowMemory = '系统空闲内存不足（0.62 GB < 1.50 GB），加载新模型权重可能导致语音引擎崩溃。请关闭占内存的程序后重试。';
  globalThis.fetch = async url => (String(url).includes('/switch')
    ? response({ detail: lowMemory }, 503)
    : response({ profiles: [{ id: 1, name: 'A' }], active_profile_id: null }));
  first.settings.voiceProfileId = 1;
  await ensureSessionVoice(first);
  const messages = toastRoot.children.map(toast => String(toast.dataset.msg));
  assert.deepEqual(messages, [lowMemory]);
  passed++;
}, { captureError: true, callbacks: { isVoiceEnabled: () => true } });
await withToastEnv(async ({ first, toastRoot }) => {
  const missingChar = '找不到角色「夏目」的语音文件：程序文件夹里的 characters 文件夹中没有它了。如果是从旧版升级，请把旧文件夹里的 characters 文件夹复制过来；也可以到「设置中心 → 角色与会话」重新选择角色。';
  globalThis.fetch = async url => (String(url).includes('/switch')
    ? response({ detail: missingChar }, 502)
    : response({ profiles: [{ id: 1, name: '夏目' }], active_profile_id: null }));
  first.settings.voiceProfileId = 1;
  await ensureSessionVoice(first);
  assert.deepEqual(toastRoot.children.map(toast => String(toast.dataset.msg)), [missingChar]);
  assert.equal(toastRoot.children[0].children[1]?.textContent, '去选择角色');
  passed++;
}, { captureError: true, callbacks: { isVoiceEnabled: () => true, onOpenSessionSettings: () => {} } });
{
  // Auto adaptive voice mode disables the four manual TTS sliders and explains why;
  // switching to fixed mode enables them, and clicking reset disables them again.
  const { dom } = setup();
  dom.sAiAdaptiveVoiceHint = element();
  initVoiceSettings(dom, {});
  globalThis.fetch = async () => response({ profiles: [], active_profile_id: null });

  await openSessionSettings();
  assert.equal(dom.sAiAdaptiveVoice.value, 'true');
  for (const key of ['sTtsSpeed', 'sTtsTopK', 'sTtsTopP', 'sTtsTemp']) {
    assert.equal(dom[key].disabled, true, `${key} should be disabled in auto mode`);
  }
  assert.equal(
    dom.sAiAdaptiveVoiceHint.textContent,
    '当前为自动模式，下方参数不生效；想手动调语速，请把上面的模式改成「固定参数模式」。',
  );

  dom.sAiAdaptiveVoice.value = 'false';
  await dom.sAiAdaptiveVoice.fire('change');
  for (const key of ['sTtsSpeed', 'sTtsTopK', 'sTtsTopP', 'sTtsTemp']) {
    assert.equal(dom[key].disabled, false, `${key} should be enabled in fixed mode`);
  }
  assert.equal(
    dom.sAiAdaptiveVoiceHint.textContent,
    '当前为固定参数模式，合成时使用下方参数。',
  );

  await dom.sReset.click();
  assert.equal(dom.sAiAdaptiveVoice.value, 'true');
  for (const key of ['sTtsSpeed', 'sTtsTopK', 'sTtsTopP', 'sTtsTemp']) {
    assert.equal(dom[key].disabled, true, `${key} should be disabled again after reset`);
  }
  assert.equal(
    dom.sAiAdaptiveVoiceHint.textContent,
    '当前为自动模式，下方参数不生效；想手动调语速，请把上面的模式改成「固定参数模式」。',
  );
  passed++;
}
{
  // Session rename in 「角色与会话」:
  // 1. index.html places #sTitle ("会话名称") at the top of #sessionModal, and main.js wires it.
  // 2. Opening the panel fills #sTitle with the current session title; saving trims whitespace,
  //    updates session.title, #smTitle, sidebar list, home cards, and POST /api/chat/sessions.
  // 3. Clearing #sTitle to empty/whitespace keeps the previous title.
  // 4. Editing #sTitle while a save is in-flight keeps the modal open and preserves the newer draft.
  // 5. Sending user messages afterwards does not overwrite a user-chosen title (even on an empty session).
  const indexHtml = fs.readFileSync(new URL('../frontend/index.html', import.meta.url), 'utf8');
  const modalBodyIdx = indexHtml.indexOf('id="sessionModal"');
  const sTitleIdx = indexHtml.indexOf('id="sTitle"');
  const sSystemIdx = indexHtml.indexOf('id="sSystem"');
  assert.ok(modalBodyIdx > 0 && sTitleIdx > modalBodyIdx && sTitleIdx < sSystemIdx,
    '#sTitle must appear at the top of #sessionModal before #sSystem');

  let closed = 0;
  const sidebarTitles = [];
  let modalOpen = false;
  const settingsListeners = new Set();
  const doc = fakeDocument();
  const stage = doc.createElement('div'); stage.className = 'adv-stage'; doc.body.appendChild(stage);
  const overlay = doc.createElement('div'); overlay.className = 'adv-layer-overlay'; stage.appendChild(overlay);
  const sidebarList = element();
  const previousDocument = globalThis.document;
  const sidebarDoc = {
    getElementById: id => previousDocument.getElementById(id),
    createDocumentFragment() {
      const frag = element();
      frag.isFrag = true;
      return frag;
    },
    createElement() {
      const item = element();
      const siTitle = element();
      const siPreview = element();
      const siDel = element();
      siDel.setAttribute = () => {};
      item.setAttribute = () => {};
      item.querySelector = sel => (sel === '.si-title' ? siTitle : sel === '.si-preview' ? siPreview : siDel);
      item.appendChild = child => {
        if (child?.isFrag) item.children.push(...child.children);
        else item.children.push(child);
      };
      return item;
    },
  };
  sidebarList.appendChild = child => {
    if (child?.isFrag) sidebarList.children.push(...child.children);
    else sidebarList.children.push(child);
  };

  const { first, second, dom } = setup({
    openModal() {
      modalOpen = true;
      for (const fn of settingsListeners) fn(true);
    },
    closeModal() {
      closed++;
      modalOpen = false;
      for (const fn of settingsListeners) fn(false);
    },
    renderSidebar() {
      globalThis.document = sidebarDoc;
      try {
        renderSessionList(sidebarList, {
          sessions: state.sessions,
          activeId: state.activeId,
          onSelect() {},
          onDelete() {},
        });
      } finally {
        globalThis.document = previousDocument;
      }
      sidebarTitles.splice(0, sidebarTitles.length, ...sidebarList.children.map(c => c.querySelector('.si-title').textContent));
    },
  });
  dom.sTitle = element();
  dom.smTitle = element();
  dom.sessionModal = element();

  const actions = createTitleActions({
    getSessions: () => state.sessions,
    getProfiles: () => [],
    getActiveId: () => state.activeId,
    startNew() {},
    loadSession() {},
    openCharacters() {},
    openSettings() {},
    getStatus: async () => ({ modelLoaded: true, hasModel: true, model: { state: 'ok' }, engine: { state: 'ready' } }),
    subscribeSettings: fn => { settingsListeners.add(fn); return () => settingsListeners.delete(fn); },
  });
  const home = createTitleScreen(overlay, { documentObj: doc, actions });
  home.open();
  await tick();
  home.element.querySelector('.home-all').click();

  first.title = '早上好';
  first.messages = [{ id: 'm1', role: 'user', content: '早上好', ts: 1 }];
  const saves = [];
  let deferSessionSave = null;
  globalThis.fetch = async (url, options = {}) => {
    if (url === '/api/voice/profiles') return response({ profiles: [{ id: 1, name: '角色A' }], active_profile_id: 1 });
    if (url === '/api/chat/sessions' && options.method === 'POST') {
      const body = JSON.parse(options.body);
      saves.push(body);
      if (deferSessionSave) return new Promise(resolve => { deferSessionSave = resolve; });
      return response({ status: 'ok' });
    }
    return response({});
  };

  try {
    await openSessionSettings();
    await tick();
    assert.equal(dom.sTitle.value, '早上好', 'opening session settings must fill current session title');
    assert.equal(dom.smTitle.textContent, '· 早上好');

    // Rename with surrounding spaces and save
    dom.sTitle.value = '  放学后的天台  ';
    await dom.sSave.click();
    await tick();

    assert.equal(first.title, '放学后的天台', 'session title must be trimmed and updated');
    assert.equal(saves.at(-1)?.title, '放学后的天台', 'POST /api/chat/sessions must receive new title');
    assert.equal(dom.smTitle.textContent, '· 放学后的天台', 'modal header subtitle must show new title');
    assert.equal(sidebarTitles[0], '放学后的天台', 'sidebar session list must show new title');
    assert.equal(home.element.querySelector('.adv-title-slot-meta')?.children[0]?.textContent, '放学后的天台', 'home all-sessions card must show new title');
    assert.equal(closed, 1);
    assert.equal(modalOpen, false);

    // Clearing input keeps previous title
    await openSessionSettings();
    await tick();
    assert.equal(dom.sTitle.value, '放学后的天台');
    dom.sTitle.value = '   ';
    await dom.sSave.click();
    await tick();
    assert.equal(first.title, '放学后的天台', 'blank input must keep previous title');
    assert.equal(saves.at(-1)?.title, '放学后的天台');
    assert.equal(closed, 2);

    // Editing #sTitle during an in-flight save preserves the newer draft (EDITOR_FIELDS)
    await openSessionSettings();
    await tick();
    dom.sTitle.value = '第一次改名';
    deferSessionSave = true;
    const pendingSave = dom.sSave.click();
    await tick();
    dom.sTitle.value = '保存途中再改名';
    const finishSave = deferSessionSave;
    deferSessionSave = null;
    finishSave(response({ status: 'ok' }));
    await pendingSave;
    assert.equal(first.title, '第一次改名');
    assert.equal(closed, 2, 'editing #sTitle mid-save must keep the panel open');
    assert.equal(dom.sTitle.value, '保存途中再改名', 'newer #sTitle draft must not be lost');
    await dom.sSave.click();
    assert.equal(first.title, '保存途中再改名');
    assert.equal(saves.at(-1)?.title, '保存途中再改名');
    assert.equal(closed, 3);

    // Renaming a brand-new session ("新对话") before any message, then sending messages keeps the custom title
    second.title = '新对话';
    second.messages = [];
    state.activeId = second.id;
    await openSessionSettings();
    await tick();
    assert.equal(dom.sTitle.value, '新对话');
    dom.sTitle.value = '雨天的约定';
    await dom.sSave.click();
    assert.equal(second.title, '雨天的约定');
    assert.equal(saves.at(-1)?.title, '雨天的约定');

    addMessage('user', '早上好，今天下雨了呢', second.id);
    assert.equal(second.title, '雨天的约定', 'sending messages afterwards must not overwrite custom session title');
  } finally {
    home.destroy();
  }
  passed++;
}

async function testSaveUnlocksWhileVoiceSwitchPending() {
  let modalOpen = false;
  let closed = 0;
  await withToastEnv(async ({ first, dom, toastRoot }) => {
    let hiddenClass = true;
    dom.sessionModal = element();
    dom.sessionModal.hidden = true;
    dom.sessionModal.classList = {
      contains: cls => cls === 'hidden' && hiddenClass,
      toggle: (cls, force) => { if (cls === 'hidden') hiddenClass = Boolean(force); },
      add: cls => { if (cls === 'hidden') hiddenClass = true; },
      remove: cls => { if (cls === 'hidden') hiddenClass = false; },
    };

    first.settings.voiceProfileId = 1;
    const saves = [];
    const switches = [];
    let resolveHungSwitch = null;
    globalThis.fetch = async (url, options = {}) => {
      if (url === '/api/voice/profiles') return response({ profiles: cnProfiles, active_profile_id: 1 });
      if (url === '/api/chat/sessions' && options.method === 'POST') {
        saves.push(JSON.parse(options.body));
        return response({ status: 'ok' });
      }
      if (url === '/api/voice/switch' && options.method === 'POST') {
        const id = JSON.parse(options.body).profile_id;
        switches.push(id);
        if (id === 2) {
          return new Promise(resolve => {
            resolveHungSwitch = () => resolve(response({ status: 'switched', profile: '角色2', profile_id: 2 }));
          });
        }
        return response({ status: 'switched', profile: `角色${id}`, profile_id: id });
      }
      return response({});
    };

    let pendingSave = null;
    try {
      await openSessionSettings();
      await tick();
      assert.equal(modalOpen, true);

      dom.sVoice.value = '2';
      await dom.sVoice.fire('change');

      pendingSave = dom.sSave.click();
      for (let i = 0; i < 5; i++) await tick();

      assert.equal(saves.length, 1);
      assert.equal(saves[0].voice_profile_id, 2);
      assert.deepEqual(switches, [2]);
      assert.equal(closed, 1, 'modal must close as soon as session persistence completes');
      assert.equal(modalOpen, false);
      assert.equal(dom.sSave.disabled, false, '#sSave must be re-enabled without waiting for /api/voice/switch');
      assert.deepEqual(
        toastRoot.children.map(t => [t.className, t.dataset.msg]),
        [['toast toast-success', '已换上「角色2」。']],
        'save toast must appear immediately without waiting for /api/voice/switch',
      );

      // Reopen panel while /api/voice/switch is still pending, adjust settings / switch back to 角色1, and save
      await openSessionSettings();
      await tick();
      assert.equal(modalOpen, true);
      assert.equal(dom.sSave.disabled, false, 'reopened panel must have an enabled Save button');

      dom.sTemp.value = '0.9';
      dom.sVoice.value = '1';
      await dom.sVoice.fire('change');
      await dom.sSave.click();

      assert.equal(saves.length, 2, 'saving from reopened panel must succeed while previous switch is pending');
      assert.equal(first.settings.temperature, 0.9);
      assert.equal(first.settings.voiceProfileId, 1);
      assert.equal(closed, 2);
      assert.equal(modalOpen, false);
      assert.equal(dom.sSave.disabled, false);
    } finally {
      resolveHungSwitch?.();
      await pendingSave;
      for (let i = 0; i < 5; i++) await tick();
    }
    assert.deepEqual(switches, [2, 1], 'queued voice switch to 角色1 runs after the in-flight switch settles');
    assert.equal(getActiveProfileId(), 1);
    assert.deepEqual(
      toastRoot.children.map(t => t.dataset.msg).filter(msg => msg.startsWith('已切换音色')),
      [],
      'the background switch must not add a second success toast',
    );
    passed++;
  }, {
    callbacks: {
      openModal(el) {
        modalOpen = true;
        el.hidden = false;
        el.classList.remove('hidden');
      },
      closeModal(el) {
        closed++;
        modalOpen = false;
        el.hidden = true;
        el.classList.add('hidden');
      },
      isHomeOpen: () => false,
      isVoiceEnabled: () => true,
    },
  });
}

await testSaveUnlocksWhileVoiceSwitchPending();

{
  const tag = fs.readFileSync(new URL('../frontend/index.html', import.meta.url), 'utf8').match(/<input\b[^>]*id="sTtsSpeed"[^>]*>/)?.[0] || '';
  const [min, max, step] = ['min', 'max', 'step'].map(k => Number(tag.match(new RegExp(`\\b${k}="([^"]+)"`))?.[1]));
  const snap = v => String(Number((min + Math.round(Number(((Math.min(max, Math.max(min, Number(v))) - min) / step).toFixed(10))) * step).toFixed(10)));
  const { first, dom } = setup();
  let speedVal = snap(1);
  Object.defineProperty(dom.sTtsSpeed, 'value', { get: () => speedVal, set: v => { speedVal = snap(v); }, enumerable: true });
  dom.sTtsSpeedVal = element(); dom.sTitle = element();
  first.settings.voiceProfileId = 1; first.settings.ttsSpeed = 0.875;
  globalThis.fetch = async url => (url === '/api/voice/profiles'
    ? response({ profiles: [{ id: 1, name: '高楯欧丽叶', system_prompt: 'P' }], active_profile_id: 1 })
    : response({}));
  await loadSessionVoiceSelect(first);
  await openSessionSettings();
  assert.equal(dom.sTtsSpeed.value, '0.88');
  dom.sTitle.value = '重命名会话';
  await dom.sSave.click();
  assert.equal(first.settings.ttsSpeed, 0.875);
  dom.sAiAdaptiveVoice.value = 'false'; await dom.sAiAdaptiveVoice.fire('change');
  dom.sTtsSpeed.value = '1.23'; await dom.sTtsSpeed.fire('input');
  await dom.sSave.click();
  assert.equal(first.settings.ttsSpeed, 1.23);
  first.settings.ttsSpeed = 1.004;
  await openSessionSettings();
  await dom.sReset.click(); await dom.sSave.click();
  assert.equal(first.settings.ttsSpeed, DEFAULT_SESSION_SETTINGS.ttsSpeed);
  // Off-step pack default (0.875) must not be rounded to 0.88 by 恢复默认 + 保存,
  // while an explicit slider drag afterwards still saves the dragged value.
  globalThis.fetch = async url => (url === '/api/voice/profiles'
    ? response({ profiles: [{ id: 1, name: '高楯欧丽叶', system_prompt: 'P', default_tts_speed: 0.875 }], active_profile_id: 1 })
    : response({}));
  first.settings.ttsSpeed = 1.23;
  await loadSessionVoiceSelect(first);
  await openSessionSettings();
  await dom.sReset.click();
  assert.equal(dom.sTtsSpeed.value, '0.88');
  await dom.sSave.click();
  assert.equal(first.settings.ttsSpeed, 0.875);
  await openSessionSettings();
  await dom.sReset.click();
  dom.sTtsSpeed.value = '0.88'; await dom.sTtsSpeed.fire('input');
  await dom.sSave.click();
  assert.equal(first.settings.ttsSpeed, 0.88);
  passed++;
}

console.log(`Voice settings recovery: ${passed} scenarios passed`);
