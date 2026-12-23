// Chat backups: what the file holds, and putting it back on this or another computer without loss or copies.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { mergeChatBackup } from '../frontend/src/chat_backup.js';
import { packPictures, restorePictures } from '../frontend/src/chat_pictures.js';
import { backupFileStamp, initSessionBackup } from '../frontend/src/controllers/session_backup.js';
import * as api from '../frontend/src/session_api.js';
import * as store from '../frontend/src/store.js';
import { fakeDocument } from './helpers/adv_dom.mjs';
import { CHAT_KEY, chat, openBrowser } from './helpers/browser_storage.mjs';

const { state, saveState, GREETING, LEGACY_GREETINGS } = store;
const backup = (sessions, extra = {}) => ({ format: 'galgame2voice.chat', version: 1, global: {}, sessions, ...extra });
const settled = () => new Promise(resolve => setImmediate(resolve));
const question = { content: '你好' };
const reply = { role: 'assistant', content: '你好呀。', japanese: 'こんにちは。' };
const spoken = { index: 0, zh: '你好呀。', ja: 'こんにちは。', emotion: 'happy', act: { face: 'smile' },
  audio: { status: 'skipped', chunks: [] } };
const unanswered = { content: '等等', failed: { error: '对话已中断', code: 'cancelled' } };

for (const [name, server, browser, copies] of [
  ['the server has more of the chat', [question, reply, question, reply], [reply, question], 0],
  ['a question in the browser got no answer', [question, reply, question], [question, reply, unanswered, question], 0],
  ['the browser opens with the how-to greeting', [question], [GREETING, ...LEGACY_GREETINGS].map(content =>
    ({ role: 'assistant', content, noVoice: true })).concat(question), 0],
  ['the browser has one more equal line', [question, question], [question, question, question], 1],
  ['the browser has a line the server never got', [question], [question, { content: '没同步' }], 1],
  ['the browser has a reply without voice', [], [{ ...reply, noVoice: true }], 1],
  ['the Japanese differs', [question, reply], [question, { ...reply, japanese: '違う。' }], 1],
]) {
  test(`a full backup when ${name} ${copies ? 'keeps both versions' : 'holds the chat once'}`, () => {
    const data = [backup([chat('s', server)]), { sessions: [chat('s', browser)], activeId: 's', global: {} }];
    const before = structuredClone(data);
    const result = mergeChatBackup(...data);
    const { sessions } = JSON.parse(result.content);
    assert.deepEqual([result.browserCopies, result.count, sessions.length], [copies, 1 + copies, 1 + copies]);
    assert.equal(sessions[0].messages.length, server.length);
    if (copies) {
      assert.equal(sessions[1].title, 's（浏览器副本）');
      assert.deepEqual(sessions[1].messages.map(message => message.content), browser.map(message => message.content));
    }
    assert.deepEqual(data, before);
  });
}

test('a full backup takes the title and settings changed last, and chats that are only in the browser', () => {
  const facts = { companion: { memories: [{ text: '海边' }] }, savedLines: [{ id: 'm_5', line: 0 }] };
  const stored = chat('s', [question], { updatedAt: 5, characterName: '旧角色', settings: { voiceProfileId: 1 } });
  const server = backup([stored], facts);
  const merged = extra => {
    const local = chat('s', [question], { title: '新对话', settings: { voiceProfileId: 2 }, ...extra });
    const own = chat('s_own', [question, unanswered], { settings: { apiKey: 'secret' } });
    own.messages[0].audioUrls = ['/audio/mine.wav'];
    const browser = { sessions: [local, own], activeId: 's_own', global: { voiceMode: false } };
    const { content } = mergeChatBackup(server, browser);
    assert.doesNotMatch(content, /secret|mine\.wav|failed/);
    const data = JSON.parse(content);
    assert.deepEqual([data.activeId, data.global.voiceMode, data.sessions[1].messages.length], ['s_own', false, 2]);
    assert.deepEqual([data.companion, data.savedLines], [facts.companion, facts.savedLines]);
    const [{ title, characterName, settings }] = data.sessions;
    return [title, characterName, settings.voiceProfileId];
  };
  assert.deepEqual(merged({ updatedAt: 1 }), ['s', '旧角色', 1]);
  assert.deepEqual(merged({ updatedAt: 9 }), ['s', undefined, 2]);
  assert.deepEqual(merged({ updatedAt: 9, title: '新名字', characterName: '新角色' }), ['新名字', '新角色', 2]);
});

test('a backup that could not be imported again is refused, and a long history still fits', () => {
  const nobody = { sessions: [], activeId: null, global: {} };
  const line = { ...spoken, zh: '今天的天气真好呢，要不要一起去公园散步？', ja: '今日はいい天気だね、一緒に散歩に行かない？' };
  const said = { ...reply, lines: Array(5).fill(line) };
  const long = count => backup([chat('s', Array(count).fill(said)), chat('s_2', Array(9000).fill(said))]);
  assert.throws(() => mergeChatBackup({ format: 'other', version: 1 }, nobody), /备份格式无法识别/);
  assert.throws(() => mergeChatBackup(backup(Array.from({ length: 10001 }, (_, i) => chat(`s_${i}`))), nobody), /导入上限/);
  assert.throws(() => mergeChatBackup(long(9500), nobody), /超过 20 MB/);
  const { content } = mergeChatBackup(long(100), nobody);
  assert.deepEqual(store.prepareSessionImport(content).sessions.map(session => session.messages.length), [100, 9000]);
  const browser = { ...nobody, sessions: [chat('s', [question], { title: '😀'.repeat(150) })] };
  const { data } = mergeChatBackup(backup([chat('s')]), browser);
  assert.equal(data.sessions[1].title, `${'😀'.repeat(90)}（浏览器副本）`, 'the title of a copy stays within the limit');
});

// The backup page of one browser, in front of the local service of one computer.
function backupPage(t, { profiles = [], computer = {} } = {}) {
  const doc = fakeDocument();
  const page = { files: [], posts: [], reloads: 0, opened: 0, imports: 0, busy: false, ...computer };
  t.mock.restoreAll();
  t.mock.method(globalThis, 'setTimeout', () => 0);
  t.mock.method(URL, 'createObjectURL', blob => page.files.push(blob));
  globalThis.document = doc;
  t.after(() => { globalThis.document = { getElementById: () => null }; }); // No toast timers between tests.
  globalThis.window = { location: { reload: () => { page.reloads++; } } };
  const names = { toasts: 'toastRoot', input: 'gImportChatFile', button: 'gImportChats', resume: 'gResumeChatSaving',
    exportAll: 'gExportChats', exportLocal: 'gExportLocalChats', exportDamaged: 'gExportDamagedChats' };
  for (const [name, id] of Object.entries(names)) {
    page[name] = doc.createElement(name === 'input' ? 'input' : 'button');
    page[name].id = id;
    doc.body.append(page[name]);
  }
  const rows = new Set();
  const importChats = async sent => {
    page.posts.push(sent);
    if (page.answer) return page.answer();
    if (sent.sessions.some(({ id }) => rows.has(id))) return Response.json({ detail: '已存在' }, { status: 409 });
    let row = 7;
    const message_ids = {}, restored_sessions = [];
    for (const { id, messages, characterName } of sent.sessions) {
      rows.add(id);
      message_ids[id] = messages.map(() => row++);
      const voice = profiles.find(profile => profile.name === characterName);
      if (voice) restored_sessions.push({ id, voice_profile_id: voice.id });
    }
    if (page.loseAnswer) throw Object.assign(new Error('timeout'), { code: 'REQUEST_TIMEOUT' });
    return Response.json({ message_ids, restored_sessions, ...page.restored });
  };
  t.mock.method(globalThis, 'fetch', async (url, { method, body, headers } = {}) => {
    const name = url.split('/').at(-1);
    if (name === 'import') return importChats(JSON.parse(body));
    if (name === 'export') return Response.json(page.exported);
    if (name === 'pictures') page.posts.push([headers['Content-Type'], new Uint8Array(await body.arrayBuffer())]);
    const picture = page.pictures?.[name];
    if (url.startsWith('/audio/')) return new Response(picture, { status: picture ? 200 : 404 });
    if (method === 'DELETE') await page.slowDelete;
    if (method === 'DELETE') rows.delete(name);
    return Response.json({});
  });
  initSessionBackup({
    onImport: () => { page.imports++; }, onOpenBackupTab: () => { page.opened++; },
    isBusy: () => page.busy, getVoiceProfiles: () => profiles,
  });
  page.said = () => page.toasts.children.splice(0).map(toast => toast.dataset.msg);
  page.choose = async (data, extra = {}) => {
    const text = typeof data === 'string' ? data : JSON.stringify(data);
    page.input.files = [{ name: 'backup.json', size: text.length, text: async () => text, ...extra }];
    const [handler] = page.input.listeners.get('change');
    await handler();
    assert.equal(page.button.disabled, false);
  };
  return page;
}

test('a full backup made on one computer brings everything back on another', async t => {
  const pictures = { [`${'a'.repeat(32)}.jpg`]: Uint8Array.from({ length: 70000 }, (_, i) => i % 256) };
  const [picture] = Object.keys(pictures);
  const messages = [
    { id: 'hello', role: 'assistant', content: GREETING, noVoice: true },
    { ...question, id: 'm_101', picture },
    { ...reply, id: 'm_102', lines: [spoken] },
    { content: '还有一张', id: 'm_103', picture: `${'b'.repeat(32)}.png` }, // Its file is gone.
  ];
  const companion = { memories: [{ fact_value: '周末去看海' }], affection: [{ score: 48 }] };
  const savedLines = [{ id: 'm_102', line: 0 }, { id: 'm_102', line: -1 }];
  const settings = { voiceProfileId: 3, advPlayerName: '小明' };
  const exported = backup([chat('s_1', messages), chat('s_2', messages)], { companion, savedLines });
  openBrowser([chat('s_1', messages.slice(1), { title: '海边', updatedAt: 9, settings })]);
  const first = backupPage(t, { profiles: [{ id: 3, name: ' 芳乃 ' }], computer: { pictures, exported } });
  first.exportAll.click();
  await settled();
  assert.deepEqual([first.exportAll.disabled, first.said()], [false, ['已导出 2 个会话。']]);
  const file = await first.files[0].text();

  openBrowser([chat('s_here', [question])]);
  const restored = { restored_memories: 1, restored_affection: 2, restored_stars: 3 };
  const second = backupPage(t, { profiles: [{ id: 8, name: '芳乃' }], computer: { restored } });
  await second.choose(file);
  assert.deepEqual(second.posts[0], ['image/jpeg', pictures[picture]]);
  const posted = second.posts[1];
  assert.deepEqual(posted.companion, companion);
  assert.deepEqual(posted.sessions[0].messages.slice(0, 2), [
    { role: 'user', content: '你好', japanese: '', ts: 2, picture },
    { role: 'assistant', content: '你好呀。', japanese: 'こんにちは。', ts: 3, lines: [spoken], starred: [0, -1] }]);
  assert.deepEqual([posted.sessions[0].characterName, posted.sessions[0].settings.voiceProfileId], ['芳乃', null]);
  assert.equal(posted.sessions[1].messages[1].starred, undefined, 'a star is not put back twice');
  const [back, other, here] = state.sessions;
  assert.deepEqual([back.title, back.settings.advPlayerName, back.settings.voiceProfileId], ['海边', '小明', 8]);
  assert.deepEqual([other.settings.voiceProfileId, here.id, state.activeId], [null, 's_here', back.id]);
  assert.deepEqual(back.messages.map(message => [message.id, message.serverMessageId, message.content]),
    [['hello', undefined, GREETING], ['m_7', 7, '你好'], ['m_8', 8, '你好呀。'], ['m_9', 9, '还有一张']]);
  assert.deepEqual([back.oldestMessageId, back.hasMoreHistory, back.hasServerMessages], [7, false, true]);
  assert.deepEqual([second.imports, JSON.parse(localStorage.getItem(CHAT_KEY)).sessions.length], [1, 3]);
  const [said] = second.said();
  assert.match(said, /已导入 2 个会话.*其中 1 个会话已按名字找回角色.*恢复了 1 条长期记忆、2 项好感进度与 3 句收藏的台词。$/);
});

test('a browser-only backup keeps a character this computer does not have, for the next backup', async t => {
  openBrowser([chat('s_here', [question])]);
  const page = backupPage(t, { profiles: [{ id: 4, name: '夏目' }] });
  const named = (id, characterName) => chat(id, [question], { characterName });
  await page.choose(backup([named('s_1', '宁宁'), named('s_2', '夏目')]));
  assert.match(page.said()[0], /其中 1 个会话已按名字找回角色，其余请在「角色与会话」中重新选择/);
  page.exportLocal.click();
  const data = JSON.parse(await page.files[0].text());
  assert.deepEqual(data.sessions.map(session => session.characterName), ['宁宁', '夏目', undefined]);
  await page.choose(backup([named('s_3', '夏目')]));
  assert.match(page.said().at(-1), /已导入 1 个会话，原有会话保留。角色已按名字自动选好。/);
});

const status = (code, data = {}) => () => Response.json(data, { status: code });
for (const [name, message, data, file, computer] of [
  ['a character pack', /这是压缩包.*「导入角色包」/, 'PK', { name: 'Pack.ZIP', size: 3e7 }],
  ['a file that is too large', /超过 20 MB/, '{}', { size: 20 * 1024 * 1024 + 1 }],
  ['no JSON', /无法读取 JSON/, '{broken'],
  ['another version', /版本不受支持/, { ...backup([chat('s')]), version: 2 }],
  ['no chats', /没有聊天会话/, backup([])],
  ['damaged chats', /当前聊天记录未修改/, backup([chat('s'), chat('s')])],
  ['chats the service refuses', /备份有误/, backup([chat('s')]), {}, { answer: status(422, { detail: '备份有误' }) }],
  ['chats that are there already', /已存在，整份备份这次都没有写入/, backup([chat('s')]), {}, { answer: status(409) }],
  ['a file chosen while a reply is running', /当前回复正在生成/, backup([chat('s')]), {}, { busy: true }],
]) {
  test(`importing ${name} says so and changes nothing`, async t => {
    openBrowser([chat('s_here', [question])]);
    const before = structuredClone(state.sessions);
    const page = backupPage(t, { computer });
    await page.choose(data, file);
    const said = page.said();
    assert.equal(said.length, 1);
    assert.match(said[0], message);
    assert.deepEqual([state.sessions, page.imports], [before, 0]);
  });
}

test('importing the same file again after a lost answer cannot make a second copy; a newer file is new', async t => {
  openBrowser([chat('s_here', [question])]);
  const page = backupPage(t, { computer: { loseAnswer: true } });
  const old = backup([chat('s_a', [question], { createdAt: undefined, updatedAt: undefined })]);
  await page.choose(old);
  assert.match(page.said()[0], /导入结果未确认.*不会重复写入/);
  page.loseAnswer = false;
  await page.choose(old);
  assert.match(page.said()[0], /已存在/);
  assert.deepEqual([page.posts[0].sessions[0].id, page.imports], [page.posts[1].sessions[0].id, 0]);
  await page.choose(backup([chat('s_a', [question, reply])]));
  assert.deepEqual([page.imports, state.sessions.length], [1, 2]);
  assert.notEqual(state.sessions[0].id, page.posts[0].sessions[0].id);
});

test('a chat cannot be imported while its deletion is running, but can be brought back after it', async t => {
  openBrowser([chat('s_here', [question])]);
  const page = backupPage(t), data = backup([chat('s_a', [question])]);
  await page.choose(data);
  const [{ id }] = state.sessions;
  let finish;
  page.slowDelete = new Promise(resolve => { finish = resolve; });
  const removal = api.deletePersistedSession(id).then(() => store.deleteSession(id));
  page.said();
  await page.choose(data);
  assert.match(page.said()[0], /正在保存或删除中/);
  finish();
  await removal;
  assert.equal(store.getSession(id), null);
  await page.choose(data);
  assert.equal(state.sessions.filter(session => session.id === id).length, 1);
  await api.persistSession(store.getSession(id)); // Deleted before, but it is back.
});

test('pictures go into the file latest first while there is room, and strange entries are passed over', async t => {
  const name = digit => `${digit.repeat(32)}.jpg`;
  const pictures = Object.fromEntries(['1', '2', '3'].map(digit => [name(digit), new Uint8Array(3000)]));
  const page = backupPage(t, { computer: { pictures } });
  const shown = chat('s', ['1', '2', '3', '2'].map(digit => ({ picture: name(digit) })));
  const packed = await packPictures({ sessions: [shown] }, 9000);
  assert.deepEqual([Object.keys(packed.pictures), packed.leftOut], [[name('2'), name('3')], 1]);
  for (const entries of [undefined, 'x', { '../a.jpg': 'aaaa', [name('1')]: 5, [name('2')]: '%%%' }]) {
    await restorePictures(JSON.stringify({ pictures: entries }));
  }
  assert.deepEqual(page.posts, []);
});

test('a full backup that fails points to the browser-only one', async t => {
  openBrowser([chat('s_here', [question])]);
  const page = backupPage(t, { computer: { exported: { format: 'other' }, busy: true } });
  page.exportAll.click();
  await settled();
  page.button.click();
  const [failed, busy] = page.said();
  assert.match(failed, /完整备份未导出.*「仅导出浏览器记录」/);
  assert.match(busy, /请等待当前回复完成/);
  assert.deepEqual([page.files.length, page.exportAll.disabled], [0, false]);
});

test('a damaged browser record can be saved to a file before local saving resumes', async t => {
  openBrowser('{broken');
  const page = backupPage(t);
  assert.equal(page.exportDamaged.hidden, false);
  page.toasts.children[0].querySelector('button').click();
  assert.deepEqual([page.opened, page.reloads], [1, 0]);
  page.exportDamaged.click();
  assert.equal(await page.files[0].text(), '{broken');
  globalThis.confirm = () => false;
  page.resume.click();
  assert.equal(store.getStorageStatus().damaged, true);
  globalThis.confirm = () => true;
  page.resume.click();
  assert.deepEqual([store.getStorageStatus().ok, page.exportDamaged.hidden, page.said()], [true, true, ['本地保存已恢复']]);
  localStorage.setItem(CHAT_KEY, '{}');
  assert.equal(saveState(), false);
  page.toasts.children[0].querySelector('button').click();
  assert.deepEqual([page.opened, page.reloads], [1, 1], 'after a change in another tab the button reloads the page');
});

test('the backup file is named after the local date and time', () => {
  assert.equal(backupFileStamp(new Date(2026, 0, 5, 7, 8, 9)), '2026-01-05T07-08-09');
});
