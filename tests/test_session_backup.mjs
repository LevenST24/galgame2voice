import assert from 'node:assert/strict';
import { state, loadState, saveState, getStorageStatus, onStorageStatus, getDamagedSessionData, resumeLocalSaving,
  exportSessionData, prepareSessionImport, applySessionImport, deleteSession, getSession,
  DEFAULT_SESSION_SETTINGS, DEFAULT_GLOBAL, GREETING, LEGACY_GREETINGS } from '../frontend/src/store.js';
import { deletePersistedSession, persistSession } from '../frontend/src/session_api.js';
import { normalizeSnapshot } from '../frontend/src/session_data.js';
import { initSessionBackup } from '../frontend/src/controllers/session_backup.js';
import { fetchVoiceProfiles, initVoiceSettings, loadSessionVoiceSelect } from '../frontend/src/controllers/voice_settings.js';
import { mergeChatBackup } from '../frontend/src/chat_backup.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

const KEY = 'gal2voice.chat.v1';
let passed = 0;
class Storage {
  values = new Map();
  limit = Infinity;
  getItem(key) { return this.values.get(key) ?? null; }
  removeItem(key) { this.values.delete(key); }
  setItem(key, value) {
    const bytes = [...this.values].filter(([stored]) => stored !== key).reduce((sum, [, data]) => sum + data.length, 0) + value.length;
    if (bytes > this.limit) { const error = new Error('quota'); error.name = 'QuotaExceededError'; throw error; }
    this.values.set(key, value);
  }
}
const makeSession = (id, title = id, settings = {}, messages = [], extra = {}) => ({
  id, title, createdAt: 1, updatedAt: 2, settings, messages, ...extra,
});
const saved = () => ({ sessions: [makeSession('s_old', '聊天', { voiceProfileId: 99, temperature: 0.7, apiKey: 'must-not-export' },
  [{ id: 'm_old', role: 'user', content: 'Original message', ts: 1 }])], activeId: 's_old', global: {} });
const storage = raw => {
  globalThis.localStorage = new Storage();
  if (raw !== undefined) localStorage.setItem(KEY, typeof raw === 'string' ? raw : JSON.stringify(raw));
  return localStorage;
};
const loadSessions = (sessions, activeId = sessions[0]?.id, global = {}) => {
  storage({ sessions, activeId, global });
  loadState();
};
const normSnap = (sessions, global) => normalizeSnapshot({ sessions, global }, DEFAULT_SESSION_SETTINGS, DEFAULT_GLOBAL);
globalThis.document = { getElementById: () => null };

{
  const many = saved();
  many.sessions = Array.from({ length: 1001 }, (_, index) => ({ ...saved().sessions[0], id: `s_${index}` }));
  storage(many); loadState();
  assert.equal(state.sessions.length, 1001);
  assert.equal(getStorageStatus().damaged, false);
  assert.equal(JSON.parse(exportSessionData()).sessions.length, 1001); passed++;
}

{
  storage(saved()); loadState();
  assert.equal(state.sessions[0].messages[0].content, 'Original message');
  assert.equal(getStorageStatus().ok, true); passed++;
}
{
  storage('{broken'); loadState();
  assert.equal(localStorage.getItem(KEY), '{broken');
  assert.equal(saveState(), false);
  assert.equal(getDamagedSessionData(), '{broken');
  assert.equal(getStorageStatus().damaged, true); passed++;
}
{
  storage('{broken'); localStorage.setItem(`${KEY}.backup`, JSON.stringify(saved())); loadState();
  assert.equal(state.sessions[0].id, 's_old');
  assert.equal(localStorage.getItem(KEY), '{broken'); passed++;
}
{
  assert.equal(resumeLocalSaving(), true);
  assert.equal([...localStorage.values].find(([key]) => key.includes('.damaged.'))[1], '{broken');
  assert.equal(JSON.parse(localStorage.getItem(KEY)).sessions[0].id, 's_old'); passed++;
}
{
  storage('{broken'); loadState(); localStorage.limit = 0;
  assert.throws(resumeLocalSaving, /无法另存/);
  assert.equal(localStorage.getItem(KEY), '{broken');
  assert.equal(getStorageStatus().damaged, true); passed++;
}
{
  // When .damaged.<ts> fits in localStorage but rewriting the primary key hits QuotaExceededError,
  // resumeLocalSaving must roll back the stray .damaged.<ts> copy and keep damaged state intact so
  // the user can still export the raw damaged record.
  storage('{broken'); loadState();
  const seen = [];
  const off = onStorageStatus((status) => seen.push(status));
  const payloadLen = JSON.stringify({ sessions: state.sessions, activeId: state.activeId, global: state.global }).length;
  // Enough space for existing '{broken' + one .damaged.<ts> copy, but not enough to rewrite the primary record.
  localStorage.limit = '{broken'.length * 2 + 10;
  assert.ok(localStorage.limit < payloadLen);
  assert.equal(resumeLocalSaving(), false);
  off();
  assert.equal(localStorage.getItem(KEY), '{broken');
  assert.equal(getDamagedSessionData(), '{broken');
  assert.equal(getStorageStatus().damaged, true);
  assert.equal(seen.some((status) => status.damaged === false), false);
  assert.equal([...localStorage.values.keys()].filter((key) => key.includes('.damaged.')).length, 0);
  // Once quota is available again, saveState still stays paused until resumeLocalSaving succeeds.
  localStorage.limit = Infinity;
  assert.equal(saveState(), false);
  assert.equal(resumeLocalSaving(), true);
  assert.equal(getStorageStatus().damaged, false);
  assert.equal([...localStorage.values.keys()].filter((key) => key.includes('.damaged.')).length, 1);
  passed++;
}
{
  // When another tab updates the primary key before the user clicks resume, resumeLocalSaving must
  // detect the conflict without leaving a stray .damaged.<ts> copy or dropping damagedRaw.
  storage('{broken'); loadState();
  const otherTabRaw = JSON.stringify(saved());
  localStorage.setItem(KEY, otherTabRaw);
  assert.equal(resumeLocalSaving(), false);
  assert.equal(localStorage.getItem(KEY), otherTabRaw);
  assert.equal(getDamagedSessionData(), '{broken');
  assert.equal(getStorageStatus().damaged, true);
  assert.match(getStorageStatus().message, /另一网页/);
  assert.equal([...localStorage.values.keys()].filter((key) => key.includes('.damaged.')).length, 0);
  passed++;
}
for (const malformed of [{ sessions: [null] }, { sessions: [{ ...saved().sessions[0], messages: [null] }] },
  { sessions: [saved().sessions[0], saved().sessions[0]] }, null]) {
  storage(JSON.stringify(malformed)); loadState();
  assert.equal(localStorage.getItem(KEY), JSON.stringify(malformed));
  assert.equal(getStorageStatus().damaged, true); passed++;
}
{
  globalThis.localStorage = { getItem() { throw new Error('blocked'); }, setItem() { throw new Error('blocked'); } };
  loadState();
  assert.equal(state.sessions.length, 1);
  assert.equal(getStorageStatus().ok, false);
  assert.match(getStorageStatus().message, /导出聊天备份/); passed++;
}
{
  storage(saved()); loadState(); const original = localStorage.getItem(KEY);
  localStorage.limit = original.length;
  state.sessions[0].messages.push({ id: 'm_more', role: 'user', content: 'more text'.repeat(100), ts: 1 });
  assert.equal(saveState(), false);
  assert.equal(localStorage.getItem(KEY), original);
  assert.equal(state.sessions[0].messages.length, 2); passed++;
}
{
  storage(saved()); loadState();
  localStorage.setItem(`${KEY}.backup`, 'x'.repeat(200));
  const primary = localStorage.getItem(KEY);
  localStorage.limit = primary.length + 150;
  state.sessions[0].title += ' more';
  assert.equal(saveState(), true);
  assert.equal(JSON.parse(localStorage.getItem(KEY)).sessions[0].title, '聊天 more'); passed++;
}
{
  storage(saved()); loadState();
  const changed = saved(); changed.sessions[0].title = 'Changed by another tab';
  const raw = JSON.stringify(changed); localStorage.setItem(KEY, raw);
  state.sessions[0].title = 'Unsaved work in this tab';
  assert.equal(saveState(), false);
  assert.equal(localStorage.getItem(KEY), raw);
  assert.equal(getStorageStatus().message, '另一个页面改动了聊天记录，当前页面已暂停保存。刷新本页即可看到最新记录。');
  assert.ok(exportSessionData().includes('Unsaved work in this tab')); passed++;
}
{
  const mine = makeSession('s_mine', '本页会话', {}, [{ id: 'm_1', role: 'user', content: '本页的话', ts: 1 }], { updatedAt: 10 });
  const other = makeSession('s_other', '另一页会话', { temperature: 1.1 }, [{ id: 'm_2', role: 'user', content: '另一页的话', ts: 2 }], { updatedAt: 30 });
  storage({ sessions: [mine], activeId: 's_mine', global: { voiceMode: true } }); loadState();
  localStorage.setItem(KEY, JSON.stringify({ sessions: [mine, other], activeId: 's_mine', global: { voiceMode: false, ttsPreset: 'other-page' } }));
  deleteSession('s_mine');
  assert.equal(saveState(), false);
  const stored = JSON.parse(localStorage.getItem(KEY));
  assert.deepEqual(stored.sessions.map(s => s.id), ['s_other']);
  assert.equal(stored.activeId, 's_other');
  assert.equal(stored.global.ttsPreset, 'other-page'); passed++;
}
{
  storage(saved()); loadState();
  state.sessions[0].messages[0].audioUrls = ['https://untrusted.example/recording'];
  state.sessions[0].messages[0].apiKey = 'secret-extra';
  const data = exportSessionData();
  assert.ok(!data.includes('must-not-export') && !data.includes('untrusted.example') && !data.includes('secret-extra'));
  assert.equal(JSON.parse(data).sessions[0].messages[0].content, 'Original message'); passed++;
}
{
  const prior = JSON.stringify(state.sessions);
  const incoming = prepareSessionImport(exportSessionData());
  assert.equal(JSON.stringify(state.sessions), prior);
  assert.ok(incoming.sessions[0].id.startsWith('s_import_'));
  assert.notEqual(incoming.sessions[0].id, state.sessions[0].id);
  assert.equal(incoming.sessions[0].settings.voiceProfileId, null);
  const result = applySessionImport(incoming);
  assert.equal(result.count, 1);
  assert.equal(state.sessions.length, 2);
  assert.equal(state.sessions[1].id, 's_old'); passed++;
}
{
  // New PC: no character is installed yet, so the server binds nothing; the name must stay for later backups.
  const backup = JSON.stringify({ format: 'galgame2voice.chat', version: 1, sessions: [
    { id: 's_web_1', title: '今天去哪？', characterName: '绫地宁宁', createdAt: 1, updatedAt: 2, settings: {},
      messages: [{ id: 'm_1', role: 'user', content: '今天去哪？', ts: 1 }] },
    { id: 's_web_2', title: '早上好', characterName: '夏目', createdAt: 1, updatedAt: 2, settings: {},
      messages: [{ id: 'm_2', role: 'user', content: '早上好', ts: 1 }] }] });
  const incoming = prepareSessionImport(backup);
  applySessionImport(incoming, [{ id: incoming.sessions[1].id, voice_profile_id: 4 }]);
  assert.equal(getSession(incoming.sessions[0].id).characterName, '绫地宁宁');
  assert.equal(getSession(incoming.sessions[1].id).characterName, undefined);
  const exported = JSON.parse(exportSessionData([{ id: 3, name: '绫地宁宁' }, { id: 4, name: '夏目' }]));
  assert.equal(exported.sessions.find(s => s.title === '今天去哪？').characterName, '绫地宁宁');
  assert.equal(exported.sessions.find(s => s.title === '早上好').characterName, '夏目'); passed++;
}
for (const invalid of ['{broken', 'null', '{"format":"other"}', JSON.stringify({ format: 'galgame2voice.chat', version: 2, ...saved() })]) {
  const before = JSON.stringify(state.sessions);
  assert.throws(() => prepareSessionImport(invalid));
  assert.equal(JSON.stringify(state.sessions), before); passed++;
}
{
  const session = (id, advReplyFormat) => ({ id, title: id, createdAt: 1, updatedAt: 2,
    settings: { temperature: 0.75, advPlayerName: '旅人', ...(advReplyFormat === undefined ? {} : { advReplyFormat }) },
    messages: [
      { id: `m_${id}`, role: 'user', content: '台词', ts: 1 },
      { id: `m_legacy_${id}`, role: 'assistant', content: '旧整段中文', japanese: '旧版の日本語。', ts: 2 },
    ] });
  // Retired advReplyFormat ('legacy' | 'old' | 'lines' | bogus) must be silently ignored on read and import.
  storage({ sessions: [session('s_legacy', 'legacy'), session('s_old', 'old'), session('s_lines', 'lines'),
    session('s_invalid', 'bogus'), session('s_missing')], activeId: 's_legacy', global: {} });
  loadState();
  assert.deepEqual(state.sessions.map(s => 'advReplyFormat' in s.settings), [false, false, false, false, false]);
  assert.deepEqual(state.sessions.map(s => s.settings.temperature), [0.75, 0.75, 0.75, 0.75, 0.75]);
  assert.deepEqual(state.sessions.map(s => s.settings.advPlayerName), ['旅人', '旅人', '旅人', '旅人', '旅人']);
  assert.equal(state.sessions[0].messages[1].japanese, '旧版の日本語。');
  assert.equal(state.sessions[0].messages[1].lines, undefined);
  const exported = JSON.parse(exportSessionData());
  assert.equal(exported.activeId, 's_legacy');
  assert.deepEqual(exported.sessions.map(s => 'advReplyFormat' in s.settings), [false, false, false, false, false]);
  const rawLegacyBackup = JSON.stringify({
    ...exported,
    sessions: exported.sessions.map((s, idx) => ({
      ...s,
      settings: { ...s.settings, advReplyFormat: ['legacy', 'old', 'lines', 'bogus', undefined][idx] },
    })),
  });
  const incoming = prepareSessionImport(rawLegacyBackup);
  assert.deepEqual(incoming.sessions.map(s => 'advReplyFormat' in s.settings), [false, false, false, false, false]);
  assert.deepEqual(incoming.sessions.map(s => s.settings.advPlayerName), ['旅人', '旅人', '旅人', '旅人', '旅人']);
  assert.equal(incoming.sessions[0].messages[1].content, '旧整段中文');
  assert.equal(incoming.sessions[0].messages[1].lines, undefined);
  assert.notEqual(incoming.sessions[0].id, 's_legacy'); passed++;
}

const okJson = (body = {}) => ({ ok: true, status: 200, json: async () => body });
const isImport = (url, options) => String(url) === '/api/chat/import' && options.method === 'POST';
// Answers POST /api/chat/import with onImport(sessions); every other call gets an empty 200.
const stubImport = (onImport) => {
  globalThis.fetch = async (url, options = {}) => (isImport(url, options) ? onImport(JSON.parse(options.body).sessions) : okJson());
};
const timeoutError = (message) => Object.assign(new Error(message), { code: 'REQUEST_TIMEOUT' });

function uiFixture() {
  const elements = new Map();
  for (const id of ['gImportChats', 'gImportChatFile', 'gChatStorageStatus']) {
    elements.set(id, { value: '', disabled: false, handlers: {}, addEventListener(event, handler) { this.handlers[event] = handler; } });
  }
  globalThis.document = { getElementById: id => elements.get(id) ?? null };
  let imported = 0;
  initSessionBackup({ onImport: () => imported++ });
  const fileInput = elements.get('gImportChatFile');
  fileInput.files = [{ size: 100, text: async () => exportSessionData() }];
  return { elements, fileInput, imported: () => imported };
}
{
  storage(saved()); loadState();
  const { elements, fileInput, imported } = uiFixture();
  globalThis.fetch = async () => ({ ok: false, status: 422, json: async () => ({ detail: '备份有误，当前记录未修改' }) });
  const before = JSON.stringify(state.sessions);
  await fileInput.handlers.change();
  assert.equal(elements.get('gImportChats').disabled, false);
  assert.equal(imported(), 0);
  assert.equal(JSON.stringify(state.sessions), before); passed++;
}
{
  storage(saved()); loadState();
  const { elements, fileInput, imported } = uiFixture();
  let request;
  globalThis.fetch = async (_url, options) => { request = JSON.parse(options.body); return okJson({ status: 'ok' }); };
  await fileInput.handlers.change();
  assert.equal(imported(), 1);
  assert.equal(request.sessions[0].settings.voiceProfileId, null);
  assert.equal(request.sessions[0].messages[0].content, 'Original message');
  assert.equal(elements.get('gImportChats').disabled, false); passed++;
}
{
  const data = saved();
  const lines = [{ index: 0, zh: '你好', ja: 'こんにちは', emotion: 'happy', act: { face: 'smile' }, audio: { status: 'skipped', chunks: [] } }];
  data.sessions[0].messages.push({ id: 'm_reply', role: 'assistant', content: '你好', japanese: 'こんにちは', ts: 2, lines });
  storage(data); loadState();
  const { fileInput } = uiFixture();
  let request;
  globalThis.fetch = async (_url, options) => { request = JSON.parse(options.body); return okJson({ status: 'ok' }); };
  await fileInput.handlers.change();
  assert.deepEqual(request.sessions[0].messages[1].lines, lines); passed++;
}

// A fake document with #toastRoot plus the given elements (id -> tag); it becomes globalThis.document.
function toastDom(ids = {}) {
  const doc = fakeDocument();
  const toasts = doc.createElement('div');
  toasts.id = 'toastRoot';
  const els = {};
  for (const [id, tag] of Object.entries(ids)) { els[id] = doc.createElement(tag); els[id].id = id; }
  doc.body.append(toasts, ...Object.values(els));
  globalThis.document = doc;
  const toastList = () => toasts.querySelectorAll('.toast');
  const clearToasts = () => { for (const toast of toastList()) { clearTimeout(toast._timer); toast.remove(); } };
  return { doc, els, toastList, clearToasts };
}

const retryBackup = JSON.stringify({
  format: 'galgame2voice.chat', version: 1, activeId: 's_old', global: {},
  sessions: [{ id: 's_old', title: '要恢复的对话', createdAt: 1, updatedAt: 2, settings: { advPlayerName: '小明' },
    messages: [{ id: 'm1', role: 'user', content: '还在吗', ts: 1 }] }],
});

function importDom(options = { isBusy: () => false }) {
  const { els, toastList, clearToasts } = toastDom({ gImportChatFile: 'input', gImportChats: 'button', gExportLocalChats: 'button' });
  const input = els.gImportChatFile;
  let imported = 0;
  initSessionBackup({ onImport: () => imported++, ...options });
  const choose = async (text = retryBackup, fileExtra = {}) => {
    input.files = [{ size: text.length, text: async () => text, ...fileExtra }];
    const listeners = [...(input.listeners.get('change') || [])];
    assert.equal(listeners.length, 1);
    await Promise.all(listeners.map((listener) => listener({ type: 'change' })));
  };
  const toastText = () => toastList().map((toast) => toast.textContent);
  return { els, choose, toastText, clearToasts, imported: () => imported };
}

// retrying an import after a lost response reuses the session id
{
  storage(saved()); loadState();
  const before = state.sessions.map((session) => session.id);
  const { choose, toastText, clearToasts, imported } = importDom();
  const posted = [];
  stubImport((sessions) => {
    posted.push(sessions.map((item) => item.id));
    if (posted.length === 1) throw timeoutError('等待服务响应超时。请打开「运行状态」检查；保存结果可能尚未确认，请刷新配置后再决定是否重试。');
    return okJson({ status: 'ok', count: 1 });
  });
  await choose();
  await choose();
  const toasts = toastText();
  clearToasts();
  assert.equal(posted.length, 2);
  assert.equal(posted[0][0], posted[1][0], '同一次备份在响应丢失后重试，应再使用已经提交过的会话编号');
  assert.match(posted[0][0], /^s_import_[a-zA-Z0-9_]+$/);
  assert.ok(posted[0][0].length <= 128);
  assert.ok(toasts.includes('导入结果未确认，请刷新页面查看会话是否已经导入；再次导入同一个文件不会重复写入。'));
  assert.equal(imported(), 1);
  assert.deepEqual(state.sessions.map((session) => session.id).slice(1), before);
  passed++;
}

// the starter how-to line in a browser-made backup is not written into the database as a reply
{
  storage(saved()); loadState();
  const { choose, clearToasts } = importDom();
  let sent = null;
  stubImport((sessions) => { sent = sessions; return okJson({ status: 'ok', count: 1 }); });
  const withGreeting = (content, extra = { noVoice: true }) => JSON.stringify({
    format: 'galgame2voice.chat', version: 1, global: {},
    sessions: [{ id: 's_g', title: '带欢迎语', createdAt: 1, updatedAt: 2, settings: {}, messages: [
      { id: 'm0', role: 'assistant', content, ts: 1, ...extra },
      { id: 'm1', role: 'user', content: '你好', ts: 2 },
      { id: 'm2', role: 'assistant', content: '你好呀。', ts: 3 },
    ] }],
  });
  for (const [content, extra, expected] of [
    [GREETING, undefined, ['你好', '你好呀。']],
    [LEGACY_GREETINGS[0], undefined, ['你好', '你好呀。']],
    // The same words said by the character (not the starter line) are real history and stay.
    [GREETING, {}, [GREETING, '你好', '你好呀。']],
  ]) {
    await choose(withGreeting(content, extra));
    assert.deepEqual(sent[0].messages.map((message) => message.content), expected);
  }
  clearToasts();
  passed++;
}

// a 409 from the server tells the user the session already exists and nothing was written
{
  storage(saved()); loadState();
  const before = JSON.stringify(state.sessions);
  const { choose, toastText, clearToasts, imported } = importDom();
  stubImport(() => ({ ok: false, status: 409, json: async () => ({ detail: '导入的会话已存在，原记录未修改。请刷新查看后再决定是否导入另一份副本。' }) }));
  await choose();
  const toasts = toastText();
  clearToasts();
  assert.equal(imported(), 0);
  assert.equal(JSON.stringify(state.sessions), before);
  assert.ok(toasts.some((message) => message.includes('已存在') && message.includes('没有写入')));
  passed++;
}

// A fake server that only replaces the network: the real route rule is "any existing id rolls back the whole batch".
function importServer() {
  const ids = new Set();
  const calls = { persisted: [], deleted: [] };
  const flags = { loseNextResponse: false, delayDelete: false, releaseDelete: null, delayImport: false, releaseImport: null };
  globalThis.fetch = async (url, options = {}) => {
    const target = String(url);
    if (isImport(url, options)) {
      const sessions = JSON.parse(options.body).sessions;
      if (sessions.some((item) => ids.has(item.id))) return { ok: false, status: 409, json: async () => ({ detail: '导入的会话已存在' }) };
      for (const item of sessions) ids.add(item.id);
      if (flags.delayImport) await new Promise((resolve) => { flags.releaseImport = resolve; });
      if (flags.loseNextResponse) { flags.loseNextResponse = false; throw timeoutError('等待服务响应超时。'); }
      return okJson({ status: 'ok', count: sessions.length });
    }
    if (target === '/api/chat/sessions' && options.method === 'POST') {
      calls.persisted.push(JSON.parse(options.body).id);
      return okJson({ status: 'ok' });
    }
    if (target.startsWith('/api/chat/sessions/') && options.method === 'DELETE') {
      const id = decodeURIComponent(target.slice('/api/chat/sessions/'.length));
      ids.delete(id);
      calls.deleted.push(id);
      if (flags.delayDelete) await new Promise((resolve) => { flags.releaseDelete = resolve; });
      return okJson({ status: 'ok' });
    }
    return okJson();
  };
  return { ids, calls, state: flags };
}

const backupOf = (sessions, global = {}) => JSON.stringify({ format: 'galgame2voice.chat', version: 1, global, sessions });
const sessionOf = (id, texts) => ({
  id, title: id, createdAt: 1, updatedAt: 2, settings: {},
  messages: texts.map((content, index) => ({ id: `${id}_m${index}`, role: 'user', content, ts: index + 1 })),
});
function setupImportScenario() {
  storage(saved()); loadState();
  const server = importServer();
  return { server, ...importDom() };
}

// importing a newer backup where only one session grew is not blocked by the older import
{
  const { server, choose, toastText, clearToasts, imported } = setupImportScenario();
  await choose(backupOf([sessionOf('s_a', ['甲']), sessionOf('s_b', ['乙'])]));
  await choose(backupOf([sessionOf('s_a', ['甲']), sessionOf('s_b', ['乙', '乙又说了一句'])]));
  const toasts = toastText();
  clearToasts();
  assert.equal(imported(), 2, `较新的备份应能导入；提示：${toasts.join(' | ')}`);
  assert.equal(server.ids.size, 4);
  assert.ok(state.sessions.some((session) => session.messages.some((message) => message.content === '乙又说了一句')));
  passed++;
}

// the same backup file lacking timestamps, imported again after a lost response, adds nothing twice
{
  const { server, choose, clearToasts, imported } = setupImportScenario();
  const noTimes = backupOf([{ id: 's_t', title: '没有时间的对话', settings: {}, messages: [{ id: 'm_t', role: 'user', content: '你好' }] }]);
  const realNow = Date.now;
  let clock = 1_000_000;
  Date.now = () => (clock += 1000);
  try {
    server.state.loseNextResponse = true;
    await choose(noTimes);
    await choose(noTimes);
  } finally { Date.now = realNow; }
  clearToasts();
  assert.equal(server.ids.size, 1);
  assert.equal(imported(), 0);
  assert.equal(state.sessions.filter((session) => session.title === '没有时间的对话').length, 0);
  passed++;
}

// deleting with delayed server ack must not let concurrent re-import lose the restored session or be deleted later
{
  const { server, choose, toastText, clearToasts, imported } = setupImportScenario();
  const text = backupOf([sessionOf('s_race', ['竞态测试对话'])]);
  await choose(text);
  assert.equal(imported(), 1);
  const target = state.sessions[0];
  assert.ok(target.id.startsWith('s_import_'));
  const unrelated = state.sessions.find(s => s.id !== target.id);
  assert.ok(unrelated);

  // The server has deleted the id but its answer is late; a re-import meanwhile must be refused, not fake success.
  server.state.delayDelete = true;
  const lateDelete = deletePersistedSession(target.id).then(() => deleteSession(target.id));
  await choose(text);
  const toasts = toastText();
  assert.equal(imported(), 1);
  assert.ok(toasts.some(t => t.includes('正在保存或删除') || t.includes('正在删除')), toasts.join(' | '));

  server.state.releaseDelete();
  await lateDelete;
  assert.equal(getSession(target.id), null);

  clearToasts();
  await choose(text);
  assert.equal(imported(), 2);
  const restored = getSession(target.id);
  assert.ok(restored);
  assert.equal(state.sessions.filter(s => s.id === target.id).length, 1);
  await persistSession(restored);
  assert.ok(server.calls.persisted.includes(target.id));
  assert.ok(getSession(unrelated.id));
  passed++;
}

// reverse interleaving: deletion and persistence are rejected while import is in-flight, released after import
{
  const { server, choose, clearToasts, imported } = setupImportScenario();
  const text = backupOf([sessionOf('s_rev', ['反向交错测试'])]);
  server.state.delayImport = true;
  const importPromise = choose(text);
  await Promise.resolve();
  const targetId = prepareSessionImport(text).sessions[0].id;
  const busy = (err) => err.message === '该对话正在导入中，请稍后重试。';
  await assert.rejects(deletePersistedSession(targetId), busy);
  await assert.rejects(persistSession({ id: targetId, title: '尝试提前保存', settings: {} }), busy);

  server.state.releaseImport();
  await importPromise;
  clearToasts();
  assert.equal(imported(), 1);
  const importedSession = getSession(targetId);
  assert.ok(importedSession);
  await persistSession(importedSession);
  assert.ok(server.calls.persisted.includes(targetId));
  passed++;
}

// failed or timed out import releases reservation without permanently blocking subsequent operations
{
  const { server, choose, clearToasts } = setupImportScenario();
  const text = backupOf([sessionOf('s_fail_release', ['失败释放测试'])]);
  const targetId = prepareSessionImport(text).sessions[0].id;
  server.state.loseNextResponse = true;
  await choose(text);
  clearToasts();
  await deletePersistedSession(targetId);
  assert.ok(server.calls.deleted.includes(targetId));
  passed++;
}

// normalizeSnapshot and loadState/exportSessionData must not pollute global settings with advSubtitleLanguage
{
  assert.equal('advSubtitleLanguage' in normSnap([], { voiceMode: true, autoTranslate: false }).global, false);
  assert.equal('advSubtitleLanguage' in normSnap([], { voiceMode: true, advSubtitleLanguage: 'zh' }).global, false);
  // Identical primary and subtitle languages in a session are still resolved.
  for (const [primary, subtitle] of [['zh', 'ja'], ['ja', 'zh']]) {
    const snap = normSnap([makeSession(`s_conflict_${primary}`, '冲突', { advPrimaryLanguage: primary, advSubtitleLanguage: primary })], { voiceMode: true });
    assert.equal(snap.sessions[0].settings.advSubtitleLanguage, subtitle);
  }

  loadSessions(
    [makeSession('s_wire', '真实链路', { advPrimaryLanguage: 'zh', advSubtitleLanguage: 'zh' }, [{ id: 'm_wire', role: 'user', content: 'test', ts: 1 }])],
    's_wire', { voiceMode: true, advSubtitleLanguage: 'zh' });
  const exported = JSON.parse(exportSessionData());
  const importedSnapshot = prepareSessionImport(backupOf(
    [makeSession('s_polluted_import', '污染备份导入', { advPrimaryLanguage: 'zh', advSubtitleLanguage: 'zh' }, [{ id: 'm_imp', role: 'user', content: '导入测试', ts: 1 }])],
    { voiceMode: true, advSubtitleLanguage: 'zh' }));
  // In memory, in the localStorage copy rewritten by loadState, in the export and in a prepared import.
  for (const snapshot of [state, JSON.parse(globalThis.localStorage.getItem(KEY)), exported, importedSnapshot]) {
    assert.equal('advSubtitleLanguage' in snapshot.global, false);
  }
  for (const snapshot of [state, exported, importedSnapshot]) assert.equal(snapshot.sessions[0].settings.advSubtitleLanguage, 'ja');
  passed++;
}

const byId = (sessions, id) => sessions.find((s) => s.id === id);

// saveState evicts inactive session messages from oldest to newest on QuotaExceededError while preserving lastLine, settings, and failed user messages
{
  const makeHistory = (prefix, count, finalZh) => Array.from({ length: count }, (_, idx) => ({
    id: `${prefix}_m_${idx}`,
    role: idx % 2 === 0 ? 'user' : 'assistant',
    content: idx === count - 1 ? finalZh : `${prefix} 历史台词内容 ${idx} ${'文本填充'.repeat(20)}`,
    ts: 100 + idx,
    ...(idx % 2 === 1 ? { lines: [{ index: 0, zh: idx === count - 1 ? finalZh : `${prefix} 中文分句 ${idx}`,
      ja: `${prefix} 日本語セリフ ${idx}`, emotion: 'gentle', act: {}, audio: { status: 'ready', chunks: [] } }] } : {}),
  }));
  loadSessions([
    makeSession('s_oldest', '最早会话', { voiceProfileId: 11, temperature: 0.5 }, [], { createdAt: 100, updatedAt: 1000 }),
    makeSession('s_failed', '含失败提问会话', { voiceProfileId: 12, temperature: 0.6 }, [], { createdAt: 200, updatedAt: 1500 }),
    makeSession('s_newer', '较新会话', { voiceProfileId: 13, temperature: 0.9 }, [], { createdAt: 300, updatedAt: 2000 }),
    makeSession('s_latest', '当前激活会话', { voiceProfileId: 14, temperature: 0.8 }, [], { createdAt: 400, updatedAt: 3000 }),
  ], 's_oldest');
  const [sOldest, sFailed, sNewer, sLatest] = ['s_oldest', 's_failed', 's_newer', 's_latest'].map((id) => byId(state.sessions, id));
  const fill = (session, messages, updatedAt) => {
    state.activeId = session.id;
    session.messages = messages;
    session.updatedAt = updatedAt;
    assert.equal(saveState(), true);
  };
  fill(sOldest, makeHistory('oldest', 20, '最早会话的最后一句台词'), 1000);
  fill(sFailed, [...makeHistory('failed', 10, '失败会话的助手回复'),
    { id: 'failed_user_1', role: 'user', content: '这是一条发送失败待重试的用户提问', failed: true, ts: 1500 }], 1500);
  fill(sNewer, makeHistory('newer', 20, '较新会话的最后一句台词'), 2000);
  // Four full sessions overflow the quota; evicting s_oldest makes room.
  localStorage.limit = localStorage.getItem(KEY).length + Math.floor(JSON.stringify(sOldest.messages).length * 0.4);
  fill(sLatest, makeHistory('latest', 20, '当前会话的最新台词'), 3000);
  assert.equal(getStorageStatus().ok, true);
  const assertEvicted = (session, lastLine, voiceProfileId, temperature) => {
    assert.equal(session.messages.length, 0);
    assert.equal(session.lastLine, lastLine);
    assert.equal(session.settings.voiceProfileId, voiceProfileId);
    assert.equal(session.settings.temperature, temperature);
  };
  assertEvicted(sOldest, '最早会话的最后一句台词', 11, 0.5);
  assert.ok(sNewer.messages.length > 0);
  assert.ok(sFailed.messages.length > 0);
  assert.equal(sLatest.messages.length, 20);

  // Growing again skips s_failed (older, but holds a failed question) and evicts s_newer.
  sLatest.messages.push(...makeHistory('latest_more', 20, '当前会话继续新增的台词'));
  sLatest.updatedAt = 4000;
  assert.equal(saveState(), true);
  assert.equal(getStorageStatus().ok, true);
  assertEvicted(sNewer, '较新会话的最后一句台词', 13, 0.9);
  assert.ok(sFailed.messages.length > 0);
  assert.equal(sFailed.messages.at(-1).content, '这是一条发送失败待重试的用户提问');
  assert.equal(sLatest.messages.length, 40);
  const persisted = JSON.parse(localStorage.getItem(KEY)).sessions;
  assert.deepEqual(['s_oldest', 's_newer', 's_failed', 's_latest'].map((id) => byId(persisted, id).messages.length), [0, 0, 11, 40]);
  passed++;
}

// saveState rolls back in-memory messages and lastLine when eviction fails, also across repeated failures
// and with several inactive sessions, one of which already had a lastLine.
for (const { inactive, attempts, growActive } of [
  { attempts: 1, growActive: true, inactive: [['s_inactive', 2, undefined, 100, 1000]] },
  { attempts: 3, growActive: false, inactive: [['s_inactive_old', 2, '已有历史摘要', 100, 1000], ['s_inactive_new', 3, undefined, 200, 2000]] },
]) {
  loadSessions([
    makeSession('s_active', '活跃会话', { voiceProfileId: 1, temperature: 0.7 }, [{ id: 'm_act_1', role: 'user', content: '活跃提问', ts: 301 }], { createdAt: 300, updatedAt: 3000 }),
    ...inactive.map(([id, voiceProfileId, lastLine, createdAt, updatedAt]) => makeSession(id, '历史会话', { voiceProfileId, temperature: 0.5 }, [
      { id: `${id}_1`, role: 'user', content: '历史提问', ts: createdAt + 1 },
      { id: `${id}_2`, role: 'assistant', content: '历史回答', ts: createdAt + 2 },
    ], { createdAt, updatedAt, ...(lastLine ? { lastLine } : {}) })),
  ], 's_active');
  const assertIntact = (sessions) => {
    for (const [id, , lastLine] of inactive) {
      assert.equal(byId(sessions, id).messages.length, 2);
      assert.equal(byId(sessions, id).lastLine, lastLine);
    }
  };
  assertIntact(state.sessions);
  localStorage.limit = 0;
  if (growActive) state.sessions[0].messages.push({ id: 'm_act_2', role: 'user', content: '活跃新提问', ts: 302 });
  for (let i = 0; i < attempts; i++) {
    assert.equal(saveState(), false);
    assert.equal(getStorageStatus().ok, false);
    assertIntact(state.sessions);
  }
  for (const [id] of inactive) assert.equal(byId(JSON.parse(exportSessionData()).sessions, id).messages.length, 2);
  localStorage.limit = Infinity;
  assert.equal(saveState(), true);
  assert.equal(getStorageStatus().ok, true);
  assertIntact(JSON.parse(localStorage.getItem(KEY)).sessions);
  passed++;
}

{
  // Non-damaged cross-tab conflict shows refresh guidance and a reload action instead of backup-export flow.
  const { toastList, clearToasts } = toastDom();
  let reloads = 0;
  let openedBackup = 0;
  globalThis.window = { location: { reload() { reloads++; } } };
  storage(saved()); loadState();
  initSessionBackup({ onOpenBackupTab: () => { openedBackup++; } });
  const changed = saved();
  changed.sessions[0].title = 'Changed elsewhere';
  localStorage.setItem(KEY, JSON.stringify(changed));
  state.sessions[0].title = 'Local edit';
  assert.equal(saveState(), false);
  const toasts = toastList();
  assert.equal(toasts.length, 1);
  assert.equal(toasts[0].dataset.msg, '另一个页面改动了聊天记录，当前页面已暂停保存。刷新本页即可看到最新记录。');
  const btn = toasts[0].querySelector('button');
  assert.equal(btn?.textContent, '立即刷新');
  btn.click();
  assert.deepEqual([reloads, openedBackup], [1, 0]);
  clearToasts();
  passed++;
}
{
  // Damaged storage still offers the backup settings button instead of reload.
  let reloads = 0;
  let openedBackup = 0;
  globalThis.window = { location: { reload() { reloads++; } } };
  globalThis.document = fakeDocument();
  storage('{broken'); loadState();
  const { toastList, clearToasts } = toastDom();
  initSessionBackup({ onOpenBackupTab: () => { openedBackup++; } });
  const toasts = toastList();
  assert.equal(toasts.length, 1);
  const btn = toasts[0].querySelector('button');
  assert.equal(btn?.textContent, '打开备份设置');
  btn.click();
  assert.deepEqual([reloads, openedBackup], [0, 1]);
  clearToasts();
  passed++;
}

// Browser-only export records characterName from loaded profiles; import sends characterName, restores voiceProfileId, and shows 3 distinct toasts
{
  loadSessions([
    makeSession('s_char_1', '夏目对话', { voiceProfileId: 9, temperature: 0.7 }, [{ id: 'm_c1', role: 'user', content: '你好夏目', ts: 1 }]),
    makeSession('s_char_2', '未绑定对话', { voiceProfileId: null, temperature: 0.7 }, [{ id: 'm_c2', role: 'user', content: '你好', ts: 2 }]),
  ], 's_char_1');
  globalThis.fetch = async (url) => (String(url) === '/api/voice/profiles'
    ? okJson({ profiles: [{ id: 9, name: '夏目' }, { id: 12, name: '芳乃' }], active_profile_id: 9 }) : okJson());
  await fetchVoiceProfiles({ silent: true });

  const { els, choose, clearToasts } = importDom({ isBusy: () => false, onImport: undefined });
  let exportedBlobText = '';
  const prevCreate = URL.createObjectURL;
  const prevRevoke = URL.revokeObjectURL;
  URL.createObjectURL = (blob) => { blob.text().then((t) => { exportedBlobText = t; }); return 'blob:local-backup'; };
  URL.revokeObjectURL = () => {};
  try {
    els.gExportLocalChats.click();
    await new Promise((resolve) => setTimeout(resolve, 10));
    const localBackup = JSON.parse(exportedBlobText);
    assert.equal(localBackup.sessions[0].characterName, '夏目');
    assert.equal(localBackup.sessions[1].characterName, undefined);

    let postedBody = null;
    // restoredIndexes: which posted sessions the server matched to a character (and the profile id it chose).
    const chooseBackup = async (sessions, restored) => {
      clearToasts();
      stubImport((posted) => {
        postedBody = { sessions: posted };
        return okJson({ status: 'ok', count: posted.length,
          restored_sessions: restored.map(([index, id]) => ({ id: posted[index].id, voice_profile_id: id })) });
      });
      await choose(backupOf(sessions));
      return document.getElementById('toastRoot').querySelectorAll('.toast').map((t) => t.dataset.msg || t.textContent);
    };
    const named = (id, title, voiceProfileId, content, ts, characterName) =>
      makeSession(id, title, { voiceProfileId }, [{ id: `m${ts}`, role: 'user', content, ts }], characterName ? { characterName } : {});

    // 1) All matched: the import carries characterName and the chosen voice is written back.
    let seenToasts = await chooseBackup([named('s_all_1', '夏目篇', 99, '第一段', 1, '夏目'), named('s_all_2', '芳乃篇', 88, '第二段', 2, '芳乃')], [[0, 31], [1, 42]]);
    assert.equal(postedBody.sessions[0].characterName, '夏目');
    assert.equal(postedBody.sessions[1].characterName, '芳乃');
    assert.equal(postedBody.sessions[0].settings.voiceProfileId, null);
    assert.deepEqual(state.sessions.slice(0, 2).map((s) => s.settings.voiceProfileId), [31, 42]);
    assert.deepEqual(JSON.parse(localStorage.getItem(KEY)).sessions.slice(0, 2).map((s) => s.settings.voiceProfileId), [31, 42]);
    assert.ok(seenToasts.some((msg) => msg.includes('已导入 2 个会话') && msg.includes('角色已按名字自动选好')), seenToasts.join(' | '));

    // 2) Partly matched: says how many were found and sends the rest to 「角色与会话」.
    seenToasts = await chooseBackup([named('s_part_1', '夏目续篇', 99, '第三段', 3, '夏目'), named('s_part_2', '未装角色篇', 77, '第四段', 4, '未知角色')], [[0, 31]]);
    assert.deepEqual(state.sessions.slice(0, 2).map((s) => s.settings.voiceProfileId), [31, null]);
    assert.ok(seenToasts.some((msg) => msg.includes('已导入 2 个会话') && msg.includes('1 个') && msg.includes('角色与会话')), seenToasts.join(' | '));

    // 3) None matched (an old backup without characterName): the original wording stays.
    seenToasts = await chooseBackup([named('s_none_1', '旧版备份会话', 55, '老记录', 5)], []);
    assert.equal(postedBody.sessions[0].characterName, undefined);
    assert.equal(state.sessions[0].settings.voiceProfileId, null);
    assert.ok(seenToasts.includes('已导入 1 个会话，原有会话保留。请在「角色与会话」中重新选择音色。'), seenToasts.join(' | '));
    clearToasts();
  } finally {
    URL.createObjectURL = prevCreate;
    URL.revokeObjectURL = prevRevoke;
  }
  passed++;
}

// archive files (.zip/.7z/.rar, including >20 MB) show role-pack guidance; .json backup still imports
{
  const expected = '这是压缩包（例如角色包），不能当作聊天备份导入；导入角色请到「角色与会话」点「导入角色包」。';
  for (const file of [
    { name: 'character.zip', size: 25 * 1024 * 1024, text: async () => { throw new Error('should not read archive'); } },
    { name: 'Character.ZIP', size: 64, text: async () => 'PK\x03\x04' },
    { name: 'pack.7z', size: 64, text: async () => '7z' },
    { name: 'pack.rar', size: 64, text: async () => 'Rar!' },
  ]) {
    const { server, choose, toastText, clearToasts, imported } = setupImportScenario();
    const before = JSON.stringify(state.sessions);
    await choose('', file);
    const toasts = toastText();
    clearToasts();
    assert.deepEqual(toasts, [expected]);
    assert.equal(imported(), 0);
    assert.equal(server.ids.size, 0);
    assert.equal(JSON.stringify(state.sessions), before);
  }
  const { server, choose, clearToasts, imported } = setupImportScenario();
  await choose(backupOf([sessionOf('s_json_ok', ['正常备份'])]), { name: 'galgame2voice-chat.json' });
  clearToasts();
  assert.equal(imported(), 1);
  assert.equal(server.ids.size, 1);
  passed++;
}

// saveState trims older server-synced messages from active session snapshot on QuotaExceededError without mutating memory
{
  const longMsgs = Array.from({ length: 40 }, (_, i) => ({
    id: `m_${i + 1}`, role: i % 2 === 0 ? 'user' : 'assistant', content: `第${i + 1}轮对话：${'台词内容'.repeat(40)}`, ts: 1000 + i,
  }));
  longMsgs.push({ id: 'local_fail', role: 'user', content: '发送失败待重试', failed: { error: '超时' }, ts: 2000 });
  loadSessions([makeSession('s_long', '长会话', { voiceProfileId: 1, temperature: 0.7 }, longMsgs.slice(0, 10), { createdAt: 100, updatedAt: 1000 })], 's_long');
  const active = state.sessions[0];
  const fullSize = JSON.stringify({ sessions: [{ ...active, messages: longMsgs }], activeId: 's_long', global: state.global }).length;
  localStorage.limit = Math.floor(fullSize * 0.6);
  active.messages = longMsgs;
  assert.equal(saveState(), true);
  assert.equal(getStorageStatus().ok, true);
  assert.equal(active.messages.length, 41, 'loaded history in memory is not trimmed');
  const savedActive = byId(JSON.parse(localStorage.getItem(KEY)).sessions, 's_long');
  assert.ok(savedActive.messages.length < 41 && savedActive.messages.length >= 2);
  assert.equal(savedActive.hasMoreHistory, true);
  assert.equal(savedActive.messages.at(-1).id, 'local_fail', 'an unsynced failed message is never trimmed');
  assert.equal(savedActive.oldestMessageId, Number(savedActive.messages[0].id.slice(2)));
  localStorage.limit = Infinity;
  passed++;
}

// Once an unbound imported session is bound in session settings, later unbinding or deleting that voice must not revive the old backup characterName
{
  const el = (value = '') => {
    const listeners = {};
    return {
      value, disabled: false, children: [],
      classList: { toggle() {}, contains() { return false; } },
      style: { setProperty() {} },
      addEventListener(name, fn) { (listeners[name] ||= []).push(fn); },
      async fire(name) { for (const fn of listeners[name] || []) await fn(); },
      async click() { await this.fire('click'); },
      appendChild(child) { this.children.push(child); },
      querySelectorAll() { return []; },
      set innerHTML(_html) { this.children = []; },
    };
  };
  const selectEl = () => {
    const field = el();
    let value = '';
    Object.defineProperty(field, 'innerHTML', {
      set(html) { this.children = html.includes('option value=""') ? [{ value: '' }] : []; value = ''; },
    });
    Object.defineProperty(field, 'value', {
      get() { return value; },
      set(next) { value = this.children.some((c) => String(c.value) === String(next)) ? String(next) : ''; },
    });
    return field;
  };
  loadSessions([], null);
  const backup = JSON.stringify({
    format: 'galgame2voice.chat', version: 1,
    sessions: [{
      id: 's_orig_nene', title: '和宁宁的约会', characterName: '绫地宁宁', createdAt: 1, updatedAt: 2, settings: {},
      messages: [{ id: 'm_1', role: 'user', content: '今天去哪？', ts: 1 }],
    }],
  });
  const incoming = prepareSessionImport(backup);
  applySessionImport(incoming, []);
  const session = getSession(incoming.sessions[0].id);
  assert.equal(session.characterName, '绫地宁宁');

  const dom = Object.fromEntries(Object.entries({
    sVoice: '', sSystem: '', sSave: '', sTemp: '.7', sTopP: '1', sMaxTokens: '1024',
    sFreq: '0', sPres: '0', sCtx: '20', sAiAdaptiveVoice: 'true',
    sTtsSpeed: '1', sTtsTopK: '15', sTtsTopP: '1', sTtsTemp: '1',
    sVoiceDelete: '', sCustomVoiceBox: '',
  }).map(([k, v]) => [k, el(v)]));
  dom.sVoice = selectEl();
  const prevDoc = globalThis.document;
  const prevWin = globalThis.window;
  globalThis.document = { getElementById: () => null, createElement: () => el() };
  globalThis.window = { confirm: () => true };
  const profiles = [{ id: 4, name: '夏目', system_prompt: '' }];
  globalThis.fetch = async (url) => {
    if (url === '/api/voice/profiles') {
      return { ok: true, status: 200, json: async () => ({ profiles, active_profile_id: profiles[0]?.id ?? null }) };
    }
    return { ok: true, status: 200, json: async () => ({ status: 'ok' }) };
  };
  try {
    initVoiceSettings(dom, {});
    await loadSessionVoiceSelect(session);
    // Changing temperature while still unbound must keep the imported characterName.
    dom.sTemp.value = '.9';
    await dom.sSave.click();
    assert.equal(session.settings.voiceProfileId, null);
    assert.equal(session.characterName, '绫地宁宁');
    // Binding to 夏目 must clear the stale imported characterName.
    dom.sVoice.value = '4';
    await dom.sVoice.fire('change');
    await dom.sSave.click();
    assert.equal(session.settings.voiceProfileId, 4);
    assert.equal(session.characterName, undefined);
    // Unbinding back to none must not revive 绫地宁宁 in either browser-only or complete backup.
    dom.sVoice.value = '';
    await dom.sVoice.fire('change');
    await dom.sSave.click();
    assert.equal(session.settings.voiceProfileId, null);
    const localExport = JSON.parse(exportSessionData(profiles));
    assert.equal(localExport.sessions.find((s) => s.id === session.id).characterName, undefined);
    const merged = JSON.parse(mergeChatBackup({
      format: 'galgame2voice.chat', version: 1,
      sessions: [{
        id: session.id, title: session.title, createdAt: 1, updatedAt: session.updatedAt - 500,
        settings: { ...DEFAULT_SESSION_SETTINGS, voiceProfileId: null },
        messages: [{ id: 'm_1', role: 'user', content: '今天去哪？', ts: 1 }],
      }],
    }, localExport).content);
    assert.equal(merged.sessions.find((s) => s.id === session.id).characterName, undefined);
  } finally {
    globalThis.document = prevDoc;
    globalThis.window = prevWin;
  }
  passed++;
}

console.log(`Session backup and recovery: ${passed} scenarios passed`);
