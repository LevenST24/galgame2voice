// The chats kept in this browser (a full, damaged or shared storage) and the requests that keep them on the server.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createChatNamer } from '../frontend/src/chat_namer.js';
import * as api from '../frontend/src/session_api.js';
import {
  normalizeLines, normalizeSnapshot, pickSettings, portableSnapshot, serverTimestamp,
} from '../frontend/src/session_data.js';
import * as store from '../frontend/src/store.js';
import { CHAT_KEY, chat, openBrowser } from './helpers/browser_storage.mjs';
import { tick } from './helpers/chat_stream.mjs';

const { state, saveState, getStorageStatus, resumeLocalSaving, GREETING, LEGACY_GREETINGS } = store;
const { DEFAULT_SESSION_SETTINGS: defaults } = store;
const stored = (key = CHAT_KEY) => JSON.parse(localStorage.getItem(key));
const byId = id => state.sessions.find(session => session.id === id);
const setAside = () => [...localStorage.values].filter(([key]) => key.includes('.damaged.')).map(([, raw]) => raw);

test('each chat keeps its own settings and messages over a reload, and there is always one to open', () => {
  openBrowser();
  assert.deepEqual(state.sessions.map(session => [session.title, session.messages[0].content]), [['新对话', GREETING]]);
  const first = store.getActive();
  const settings = { advPlayerName: '旅行者', advPrimaryLanguage: 'ja', advSubtitleLanguage: 'zh', advWindowOpacity: 0,
    advAutoMode: 'normal', advOutfit: '制服_2', advBackground: 'cafe/stella', advBlink: false, voiceProfileId: 4 };
  Object.assign(first.settings, settings);
  const second = store.createSession('第二个');
  store.addMessage('user', '你好', second.id);
  store.loadState();
  assert.deepEqual(byId(first.id).settings, { ...defaults, ...settings });
  assert.deepEqual([store.getActive().id, store.getActive().settings], [second.id, defaults]);
  assert.deepEqual(byId(second.id).messages.map(message => [message.role, message.content]), [['user', '你好']]);
  store.deleteSession(second.id);
  assert.equal(store.getActive().id, first.id);
  store.deleteSession(first.id);
  assert.deepEqual([state.sessions.length, stored().sessions.length], [1, 1]);
  state.sessions = []; // Other devices deleted every chat.
  assert.equal(store.getActive().messages[0].content, GREETING);
});

for (const [name, raw] of [['broken text', '{broken'], ['nothing usable', 'null'],
  ['a broken message', JSON.stringify({ sessions: [{ ...chat('s'), messages: [null] }] })]]) {
  test(`a damaged record (${name}) is never overwritten, and is set aside when saving resumes`, () => {
    openBrowser(raw);
    localStorage.values.set(`${CHAT_KEY}.backup`, JSON.stringify({ sessions: [chat('s_old', [{ content: '旧消息' }])] }));
    store.loadState();
    assert.equal(byId('s_old').messages[0].content, '旧消息', 'the previous copy is shown');
    assert.equal(saveState(), false);
    assert.deepEqual([localStorage.getItem(CHAT_KEY), store.getDamagedSessionData()], [raw, raw]);
    assert.deepEqual([getStorageStatus().ok, getStorageStatus().damaged], [false, true]);
    assert.equal(resumeLocalSaving(), true);
    assert.deepEqual([setAside(), stored().sessions[0].id, getStorageStatus().damaged], [[raw], 's_old', false]);
    assert.equal(stored(`${CHAT_KEY}.backup`).sessions[0].id, 's_old', 'the damaged text is not the spare copy');
  });
}

test('when saving cannot resume, the damaged record stays and leaves no stray copy', () => {
  openBrowser('{broken');
  localStorage.limit = 0;
  assert.throws(resumeLocalSaving, /无法另存原始记录/);
  localStorage.limit = 30; // Room for the copy, not for the chats.
  assert.equal(resumeLocalSaving(), false);
  localStorage.limit = Infinity;
  localStorage.setItem(CHAT_KEY, 'other tab');
  assert.equal(resumeLocalSaving(), false);
  assert.match(getStorageStatus().message, /另一网页已修改/);
  assert.deepEqual([localStorage.values.size, localStorage.getItem(CHAT_KEY)], [1, 'other tab']);
  assert.deepEqual([store.getDamagedSessionData(), getStorageStatus().damaged], ['{broken', true]);
});

test('a browser that blocks storage still opens, and says to export a backup', () => {
  const blocked = () => { throw new Error('blocked'); };
  globalThis.localStorage = { getItem: blocked, setItem: blocked };
  store.loadState();
  assert.deepEqual([state.sessions.length, getStorageStatus().ok], [1, false]);
  assert.match(getStorageStatus().message, /导出聊天备份/);
});

test('changes made in another tab are not overwritten; deleting a chat takes only that chat out of them', () => {
  openBrowser([chat('s_mine', [{ content: '本页' }])]);
  const others = [['s_a', 5], ['s_b', 9], ['s_c', 3]].map(([id, updatedAt]) => chat(id, [], { updatedAt }));
  const other = { sessions: [chat('s_mine'), ...others], activeId: 's_mine' };
  localStorage.setItem(CHAT_KEY, JSON.stringify(other));
  state.sessions[0].title = '本页未保存';
  assert.deepEqual([store.storageChangedByAnotherPage(), saveState()], [true, false]);
  assert.match(getStorageStatus().message, /另一个页面改动了聊天记录.*刷新本页/);
  assert.deepEqual(stored(), other);
  store.deleteSession('s_mine');
  assert.deepEqual([stored().sessions.map(session => session.id), stored().activeId], [['s_a', 's_b', 's_c'], 's_b']);
  assert.equal(saveState(), false);
});

const talk = (count, size = 40) => Array.from({ length: count }, (_, i) => (
  { role: i % 2 ? 'assistant' : 'user', content: '词'.repeat(size) }));

test('a full browser first gives up the oldest chats that can be loaded again, as few as needed', () => {
  const failed = { content: '没发出去', failed: { error: '超时' } };
  openBrowser([
    chat('s_now', talk(2), { updatedAt: 1 }),
    chat('s_failed', [...talk(10), failed], { updatedAt: 2 }),
    ...Array.from({ length: 30 }, (_, i) => chat(`s_${i}`, [
      ...talk(10), { role: 'assistant', ...(i ? { content: `尾${i}` } : { japanese: 'ただいま。' }) },
    ], { updatedAt: 10 + i })),
  ], 's_now');
  localStorage.setItem(`${CHAT_KEY}.backup`, 'x'.repeat(500));
  localStorage.limit = localStorage.getItem(CHAT_KEY).length + 500;
  byId('s_now').messages.push(...chat('new', talk(1, 100)).messages);
  assert.equal(saveState(), true);
  assert.equal(localStorage.getItem(`${CHAT_KEY}.backup`), null, 'the spare copy goes first');
  const sizeOfOne = JSON.stringify(byId('s_5').messages).length;
  byId('s_now').messages.push(...chat('more', talk(1, Math.floor(sizeOfOne * 5.5))).messages);
  assert.equal(saveState(), true);
  const cleared = state.sessions.filter(session => !session.messages.length);
  assert.deepEqual(cleared.map(session => session.id), ['s_0', 's_1', 's_2', 's_3', 's_4', 's_5']);
  assert.deepEqual(cleared.map(session => session.lastLine), ['ただいま。', '尾1', '尾2', '尾3', '尾4', '尾5']);
  assert.ok(cleared.every(session => session.hasServerMessages));
  assert.deepEqual([stored().sessions, getStorageStatus().ok], [JSON.parse(JSON.stringify(state.sessions)), true]);
});

test('with one long chat, only its older saved messages leave the browser copy', () => {
  const messages = talk(40).map((message, i) => ({ ...message, id: `m_${i + 1}` }));
  openBrowser([chat('s_long', [...messages, { id: 'mine', content: '没发出去', failed: { error: '超时' } }])]);
  localStorage.limit = Math.floor(localStorage.getItem(CHAT_KEY).length * 0.8);
  state.sessions[0].title = '长聊';
  assert.equal(saveState(), true);
  assert.equal(state.sessions[0].messages.length, 41, 'the page itself still shows them');
  const [kept] = stored().sessions;
  assert.deepEqual([kept.messages.length, kept.messages.at(-1).id], [21, 'mine']);
  assert.deepEqual([kept.hasMoreHistory, kept.hasServerMessages, kept.oldestMessageId], [true, true, 21]);
});

test('when nothing helps, the save fails and no chat loses anything', () => {
  openBrowser([chat('s_now', talk(1)), chat('s_a', talk(2), { lastLine: '摘要' }), chat('s_b', talk(2))], 's_b');
  const before = structuredClone(state.sessions);
  const raw = localStorage.getItem(CHAT_KEY);
  localStorage.limit = 0;
  for (let i = 0; i < 2; i++) assert.equal(saveState(), false);
  assert.deepEqual([state.sessions, localStorage.getItem(CHAT_KEY), getStorageStatus().ok], [before, raw, false]);
  localStorage.limit = Infinity;
  assert.deepEqual([saveState(), getStorageStatus().ok, stored().activeId], [true, true, 's_b']);
});

test('an old how-to greeting is shown in the current words, but nobody else\'s text is touched', () => {
  const [old] = LEGACY_GREETINGS;
  openBrowser([
    ...LEGACY_GREETINGS.map((content, i) => chat(`s_${i}`, [{ role: 'assistant', content, noVoice: true }])),
    chat('s_row', [{ id: 'm_1', role: 'assistant', content: old }]),
  ]);
  assert.deepEqual(state.sessions.map(session => session.messages[0].content),
    [...LEGACY_GREETINGS.map(() => GREETING), old]);
  assert.equal(store.isStarterGreeting(state.sessions[0].messages[0]), true);
});

test('the first real words name a chat, and no emoji is cut in half', () => {
  const title = (...contents) => {
    const session = { title: '新对话', messages: contents.map(content => ({ role: 'user', content })) };
    return store.autoTitle(session) && session.title;
  };
  assert.deepEqual([title('……'), title('……', '刚下班\n……')], [false, '刚下班 ……']);
  assert.equal(title(`${'字'.repeat(19)}😭还有`), `${'字'.repeat(19)}😭…`);
  assert.equal(store.autoTitle({ title: '我起的名', messages: [{ role: 'user', content: '你好' }] }), false);
  openBrowser([chat('s', [], { title: '坏\ud83d…' })]);
  assert.equal(state.sessions[0].title, '坏…', 'a title an old version cut is healed');
});

test('a chat named after its first words is named after what it is about, once', async () => {
  const asked = [];
  const nameChat = createChatNamer({ onNamed() {}, request: async (_url, { body }) => { asked.push(JSON.parse(body).current); return { title: '天文台的初见' }; } });
  const session = { id: 's', title: '你好', messages: ['你好', '在吗'].map(content => ({ role: 'user', content })) };
  await nameChat(session);
  assert.equal(session.title, '你好', 'two messages say too little');
  session.messages.push({ role: 'user', content: '去天文台吧' });
  await nameChat(session);
  await nameChat(session);
  assert.deepEqual([session.title, asked], ['天文台的初见', ['你好']]);
  await nameChat({ ...session, id: 't', title: '我起的名' });
  assert.equal(asked.length, 1);
});

test('a setting outside its range falls back, alone', () => {
  for (const [key, valid, invalid] of [
    ['advPlayerName', ['小明', '👩‍💻'.repeat(40)], ['  ', '字'.repeat(41), 3]],
    ['advPrimaryLanguage', ['zh'], ['en', 'none']], ['advSubtitleLanguage', ['none'], ['en']],
    ['advWindowOpacity', [0, 100], [-1, 101, 1.5]], ['advAutoBaseMs', [6000], [6001]],
    ['advInterruptVoice', [false], ['false']],
    ['advOutfit', ['', 'school uniform', 'x'.repeat(200)], ['.', ' ', '../a', 'a/b', 'a\nb', 'x'.repeat(201)]],
    ['advBackground', ['', 'none', 'cafe/stella'], ['cafe', '../cafe', 'a/b/c', 1]], ['advBgTime', ['night'], ['dawn']],
    ['advWeather', ['rain'], ['hail', true]],
    ['voiceProfileId', [3, null], [0, '3']], ['temperature', [0], [NaN, '1']], ['removedSetting', [], [1]],
  ]) {
    for (const value of valid) assert.equal(pickSettings({ [key]: value }, defaults)[key], value, key);
    for (const value of invalid) assert.deepEqual(pickSettings({ [key]: value }, defaults), defaults, key);
  }
  for (const old of [undefined, { advPlayerName: 'Player' }]) assert.deepEqual(pickSettings(old, defaults), defaults);
  for (const [primary, subtitle] of [['ja', 'zh'], ['zh', 'ja']]) {
    const same = { advPrimaryLanguage: primary, advSubtitleLanguage: primary };
    assert.equal(pickSettings(same, defaults).advSubtitleLanguage, subtitle);
  }
});

test('stored lines are cleaned, and what belongs to this browser or server stays out of a portable copy', () => {
  const chunks = [{ audio_url: '/a.wav' }];
  const audio = { status: 'ready', chunks, generated_at: 9, voice_profile_id: 2, voice_name: '栞' };
  const line = { index: 0, zh: '好', ja: 'はい', emotion: 'happy', act: { face: 'smile' }, audio };
  assert.deepEqual(normalizeLines([null, { ...line, index: -1 }, { ...line, zh: 1 }, line, { ...line, act: 'x' }]),
    [line, { ...line, act: {} }]);
  assert.deepEqual([{ ...audio, status: 'pending' }, { status: 'odd', chunks: [] }, null].map(value =>
    normalizeLines([{ ...line, audio: value }])[0].audio.status), ['failed', 'skipped', 'skipped']);
  const extra = { characterName: ' 栞 ', lastLine: '摘要', hasServerMessages: true, unconfirmedSettingsVersion: 3 };
  const reply = { role: 'assistant', content: '好', japanese: 'はい', picture: 'a.jpg', noVoice: true, lines: [line] };
  const sessions = [chat('s', [
    { ...reply, serverMessageId: 5, serverUserMessageId: 4, turnConflict: true, audioUrls: ['/a.wav'], secret: 1 },
  ], extra)];
  const local = normalizeSnapshot({ sessions, activeId: 'gone' }, defaults, store.DEFAULT_GLOBAL);
  assert.deepEqual([local.activeId, local.sessions[0].lastLine], ['s', '摘要']);
  assert.equal(local.sessions[0].messages[0].serverMessageId, 5);
  const [portable] = portableSnapshot(local).sessions;
  assert.deepEqual({ ...portable, settings: {}, messages: [] }, chat('s', [], { characterName: '栞' }));
  assert.deepEqual(portable.messages[0],
    { id: 's_0', ts: 1, ...reply, lines: [{ ...line, audio: { status: 'skipped', chunks: [] } }] });
  const time = Date.UTC(2024, 2, 2, 1, 2, 3);
  for (const text of ['2024-03-02 01:02:03', '2024-03-02T09:02:03+08:00']) assert.equal(serverTimestamp(text), time);
  assert.equal(serverTimestamp(null, 7), 7);
});

// The server's side of the chat list: every request waits until `answer` is called.
function server(t) {
  const calls = [];
  t.mock.method(globalThis, 'fetch', (url, { method = 'GET', body } = {}) => new Promise((resolve, reject) => {
    calls.push({ url: String(url), method, body: body && JSON.parse(body), reject,
      answer: async (data = {}, status = 200) => {
        resolve(Response.json(data, { status }));
        await tick();
      } });
  }));
  return calls;
}

const USES = [api.deletePersistedSession, id => api.persistSession({ id }), id => api.renamePersistedSession(id, 'x'),
  id => api.forkPersistedSession(id)];

test('saves of a chat go out in order, and deleting it waits for them and is final', async t => {
  const calls = server(t);
  const session = { id: 's/1', title: '旧\ud83d', settings: { voiceProfileId: 3 } };
  const failed = assert.rejects(api.persistSession(session));
  session.title = '新';
  const saved = api.persistSession(session);
  session.title = '没保存的草稿';
  assert.equal(calls.length, 1);
  calls[0].reject(new Error('offline'));
  await failed;
  await tick();
  assert.deepEqual(calls.map(call => [call.method, call.url, call.body]), ['旧\ufffd', '新'].map(title =>
    ['POST', '/api/chat/sessions', { id: 's/1', title, voice_profile_id: 3, settings: { voiceProfileId: 3 } }]));
  const removal = api.deletePersistedSession('s/1');
  assert.deepEqual([api.deletePersistedSession('s/1') === removal, api.isSessionDeleting('s/1')], [true, true]);
  assert.throws(() => api.reserveSessionImport(['s/1']), /正在保存或删除/);
  await tick();
  assert.equal(calls.length, 2, 'the delete waits for the last save');
  await calls[1].answer();
  await saved;
  assert.deepEqual([calls[2].method, calls[2].url], ['DELETE', '/api/chat/sessions/s%2F1']);
  await calls[2].answer();
  await removal;
  assert.equal(api.isSessionDeleting('s/1'), false);
  for (const use of USES.slice(1)) await assert.rejects(use('s/1'), /已删除/);
});

test('nothing touches a chat while it is being imported, and a failed delete can be tried again', async t => {
  const calls = server(t);
  const release = api.reserveSessionImport(['s_in']);
  assert.throws(() => api.reserveSessionImport(['s_in']), /请稍后重试/);
  for (const use of USES) await assert.rejects(use('s_in'), /正在导入中/);
  release();
  const removal = assert.rejects(api.deletePersistedSession('s_in'));
  await tick();
  await calls[0].answer({}, 500);
  await removal;
  assert.deepEqual([api.isSessionDeleting('s_in'), api.isSessionImporting('s_in')], [false, false]);
  for (const [i, use] of USES.slice(1, 3).entries()) {
    const saving = use('s_in');
    await calls[i + 1].answer();
    await saving;
    api.reserveSessionImport(['s_in'])(); // A finished save is no longer in the way.
  }
});

test('renaming a chat changes its title only once the server has it', async t => {
  const calls = server(t), session = { id: 's_r', title: '旧', settings: {} }, shown = [];
  const rename = api.createSessionRenamer({
    getSession: id => (id === 's_r' ? session : null), showToast: text => shown.push(text),
    saveState: () => shown.push('saved'), onUpdated: () => shown.push('updated'),
    onRevert: () => shown.push('reverted'),
  });
  for (const [id, title] of [['s_r', ' '], ['s_r', '长'.repeat(121)], ['gone', '新']]) {
    assert.equal(await rename(id, title), false);
  }
  assert.equal(await rename('s_r', '旧 '), true, 'nothing to do');
  assert.deepEqual(shown.splice(0), ['对话标题不能为空', 'reverted', '对话标题不能超过 120 个字符', 'reverted']);
  const renaming = rename('s_r', ' 新 ');
  assert.equal(await rename('s_r', '又一个'), false);
  assert.deepEqual([calls[0].method, calls[0].url, calls[0].body], ['PATCH', '/api/chat/sessions/s_r', { title: '新' }]);
  assert.equal(session.title, '旧');
  await calls[0].answer({}, 404); // The server has not seen this chat yet: save it whole.
  assert.deepEqual([calls[1].method, calls[1].body.title], ['POST', '新']);
  await calls[1].answer({ title: '新' });
  assert.deepEqual([await renaming, session.title, shown.splice(0)], [true, '新', ['saved', 'updated', '已重命名为「新」']]);
  const refused = rename('s_r', '第三个');
  await calls[2].answer({ detail: '不行' }, 400);
  assert.deepEqual([await refused, session.title, shown], [false, '新', ['重命名失败：不行', 'reverted']]);
});

test('a branch opens at the message it was made from', async t => {
  const calls = server(t), steps = [], toasts = [];
  const fork = api.createSessionForker({
    insertSession: session => steps.push(session.id) && session, switchSession: async id => steps.push(id) < 4,
    showHistoryMessage: hit => steps.push(hit), showToast: text => toasts.push(text),
  });
  const forking = fork({ sessionId: 's_f', messageId: 10, title: ' 分支 ' });
  assert.equal(await fork({ sessionId: 's_f' }), null, 'one at a time');
  assert.equal(calls[0].url, '/api/chat/sessions/s_f/fork');
  assert.deepEqual(calls[0].body, { up_to_message_id: 10, title: '分支' });
  await calls[0].answer({ session: { id: 's_new', title: '分支' }, message_id_map: { 10: 99 } });
  assert.equal((await forking).session.id, 's_new');
  assert.deepEqual(steps, ['s_new', 's_new', { message_id: 99 }]);
  for (const [i, data] of [{}, { session: { id: 's_3' } }].entries()) {
    const failing = fork({ sessionId: 's_f' });
    await calls[i + 1].answer(data);
    assert.equal(await failing, null);
  }
  assert.deepEqual(toasts, ['已创建分支会话「分支」', '创建分支失败：服务端未返回分支会话信息',
    '创建分支失败：切换到分支会话失败']);
});

test('a save opens as a new chat at its last line', async t => {
  const calls = server(t), steps = [], toasts = [];
  const open = api.createSessionForker({
    insertSession: session => steps.push(session.id) && session, switchSession: async id => steps.push(id),
    showHistoryMessage: hit => steps.push(hit), showToast: text => toasts.push(text),
  });
  const opening = open({ saveId: 4 });
  assert.deepEqual([calls[0].method, calls[0].url], ['POST', '/api/saves/4/load']);
  await calls[0].answer({ session: { id: 's_new' }, last_message_id: 9 });
  await opening;
  assert.deepEqual(steps, ['s_new', 's_new', { message_id: 9 }]);
  const refused = open({ saveId: 5 });
  await calls[1].answer({ detail: '这个存档已经删掉了。' }, 404);
  assert.equal(await refused, null);
  assert.deepEqual(toasts, ['已回到存档的那一刻，原来的对话还在', '没有读成：这个存档已经删掉了。']);
});

test('the chat list and older messages are read page by page', async t => {
  const calls = server(t), deletedIds = new Set();
  const all = api.fetchAllSessions({ deletedIds });
  await calls[0].answer({ sessions: [{ id: 'a' }], has_more: true, deleted_session_ids: ['x'] });
  await calls[1].answer({ sessions: [{ id: 'b' }] });
  assert.deepEqual([await all, [...deletedIds]], [[{ id: 'a' }, { id: 'b' }], ['x']]);
  const broken = assert.rejects(api.fetchAllSessions(), /对话列表无法读取/);
  await calls[2].answer({});
  await broken;
  const older = api.fetchSessionHistoryPage('s 1', { beforeId: 15 });
  await calls[3].answer({ messages: [1] });
  assert.deepEqual(await older, { messages: [1] });
  assert.deepEqual([calls[1].url, calls[3].url],
    ['/api/chat/sessions?limit=200&offset=200', '/api/chat/history?session_id=s+1&limit=100&before_id=15']);
  assert.equal(api.earliestServerMessageId([{ id: 'm_stream_1' }, { id: 'm_42' }, { id: 'm_15' }]), 15);
  assert.equal(api.earliestServerMessageId([{ id: 'local' }]), null);
});
