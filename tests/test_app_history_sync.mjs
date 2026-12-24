// Opening the page: this browser's copy of the chats is reconciled with the server's.
import assert from 'node:assert/strict';
import test from 'node:test';
import { fakeServer, openPage, chat, local, saved, onServer, row, texts, textOf, settle, gate, json, T0 }
  from './helpers/app_page.mjs';
import { audioStore } from '../frontend/src/voice.js';
import { playUserVoice } from '../frontend/src/controllers/audio_player_ui.js';
import { GREETING } from '../frontend/src/store.js';
import { isManagedEngineUrl } from '../frontend/src/session_sync.js';

const LOST = { error: '网络连接失败', code: 'NETWORK_ERROR' };
const asked = (id, text, extra) => local(id, 'user', text, extra);
const failed = (id, text, extra) => asked(id, text, { failed: { ...LOST }, ...extra });
const heard = (id, text, question) => local(id, 'assistant', text, { serverUserMessageId: question });
const greeting = local('m_greet', 'assistant', GREETING, { noVoice: true });
// A question shown as unanswered is written with a leading '!'.
const shown = messages => messages.map(m => (m.failed ? '!' : '') + m.content);

const LONG = Array.from({ length: 150 }, (_, i) => `第${i + 1}句`);
const lastPage = LONG.slice(50).map((text, i) => saved(51 + i, text));

for (const [name, mine, server, expected] of [
  ['a reply saved after the page closed is loaded', [asked('u', '今天去哪')], ['今天去哪', '去江边走走吧'],
    ['今天去哪', '去江边走走吧']],
  ['a half reply gives way to the whole one', [saved(1, '今天去哪'), local('half', 'assistant', '去公园')],
    ['今天去哪', '去公园散步吧。', '几点', '两点'], ['今天去哪', '去公园散步吧。', '几点', '两点']],
  ['an unsent question stays last after new messages', [saved(1, '一'), saved(2, '二'), failed('u', '没发出去')],
    ['一', '二', '三', '四'], ['一', '二', '三', '四', '!没发出去']],
  ['a question the server dropped is marked unanswered', [saved(1, '一'), saved(2, '二'), asked('u', '刚问的')],
    ['一', '二'], ['一', '二', '!刚问的']],
  ['a question the server still counts is not marked', [local('m_1', 'user', '提问')], ['提问'], ['提问']],
  ['an unsent repeat after a stopped reply stays',
    [saved(1, '你好'), saved(2, '你好呀'), asked('u3', '继续'), heard('a4', '那我接着说', 3), failed('u5', '继续')],
    ['你好', '你好呀', '继续', '那我接着说……'], ['你好', '你好呀', '继续', '那我接着说……', '!继续']],
  ['only the unsaved one of two failed questions stays failed', [saved(2, '早'), failed('u1', '甲'), failed('u2', '乙')],
    [row(2, '早'), row(3, '甲'), row(4, '答甲')], ['早', '甲', '答甲', '!乙']],
  ['every unanswered first question is kept when the server holds none',
    [greeting, failed('u1', '你好'), asked('u2', '在吗')], [], [GREETING, '!你好', '!在吗']],
  ['a chat cleared on the server keeps only the question still waiting',
    [saved(1, '旧问'), saved(2, '旧答'), asked('u', '等回复')], [], ['!等回复']],
  ['an earlier failed question stays before the answered retry',
    [failed('u1', '你好'), asked('u2', '你好'), saved(4, '在呀', { id: 'a', serverUserMessageId: 3 })],
    [row(3, '你好'), row(4, '在呀'), row(5, '你好'), row(6, '又见面了')], ['!你好', '你好', '在呀', '你好', '又见面了']],
  ['earlier failed questions stay ahead of a newer page',
    [failed('u1', '甲'), failed('u2', '乙'), saved(1, '第1句'), saved(2, '第2句')],
    LONG, ['!甲', '!乙', ...LONG.slice(50)]],
  ['a long chat keeps the unanswered question at its end', [...lastPage, asked('u', '刚问的')], LONG,
    [...LONG.slice(50), '!刚问的']],
  ['a reply only this browser saved stays with its question',
    [saved(1, '继续'), heard('a1', '她推开了门。', 1), asked('u2', '继续'), heard('a2', '门外有人。', 3), saved(5, '是谁')],
    [row(1, '继续'), row(3, '继续'), row(5, '是谁'), row(6, '是我')],
    ['继续', '她推开了门。', '继续', '门外有人。', '是谁', '是我']],
  ['a question the server saved without a reply can be sent again', [], [row(2, '早'), row(3, '刚才的问题')],
    ['早', '!刚才的问题']],
]) {
  test(`startup: ${name}`, async t => {
    const page = await openPage(t, { chats: [chat('a', mine)], sessions: [onServer('a', server)] });
    const messages = page.live().messages;
    assert.deepEqual(shown(messages), expected);
    assert.deepEqual(shown(page.stored().messages), expected, 'the browser copy is saved the same way');
    assert.equal(new Set(messages.map(m => m.id)).size, messages.length);
    const last = messages.at(-1);
    for (const m of messages) assert.equal(page.app.conversation.canRetry(m), m === last && Boolean(m.failed));
    await page.app.switchSession('a', { enterFromHome: true });
    assert.equal(page.stageButtons().includes('重新发送'), Boolean(last?.failed), 'the stage offers the same retry');
  });
}

test('startup: a recording stays on the first of two equal questions, and stops when the chat is left', async t => {
  t.after(() => audioStore.clear() || delete globalThis.Audio);
  audioStore.set('u1', { url: 'blob:u1' });
  const page = await openPage(t, { chats: [chat('a', [asked('u1', '今天去哪', { voiceKey: 'user_u1', dur: 2 }),
    local('a1', 'assistant', '去公园吧'), asked('u2', '今天去哪')])],
  sessions: [onServer('a', ['今天去哪', '去公园吧', '今天去哪', '不是刚去过吗'])] });
  const [first, ...others] = page.stored().messages;
  assert.deepEqual([first.id, first.voiceKey, first.dur], ['m_1', 'user_u1', 2]);
  assert.deepEqual(others.map(m => m.voiceKey), [undefined, undefined, undefined]);
  const sound = { play: async () => { sound.on = true; }, pause: () => { sound.on = false; } };
  globalThis.Audio = function Sound(url) { return Object.assign(sound, { url }); };
  await playUserVoice(page.live().messages[0]);
  assert.deepEqual([sound.url, sound.on], ['blob:u1', true]);
  page.app.actions.startNew();
  assert.equal(sound.on, false);
});

test('a chat with newer messages on the server shows its last line and loads when it is opened', async t => {
  let down = true;
  const lines = [{ index: 0, zh: '吃拉面吧', ja: 'ラーメン', emotion: 'gentle', act: {}, audio: { status: 'pending' } }];
  const reply = row(2, '吃拉面吧', { lines, audio_url: '/audio/2.wav', picture: 'noodles' });
  const server = fakeServer({ sessions: [onServer('a', ['你好', '你好呀']), onServer('b', ['晚饭吃什么', reply])],
    route: path => (path === '/api/chat/history' && down ? json({ detail: '数据库忙' }, 503) : undefined) });
  const page = await openPage(t, { server, chats: [chat('a', [saved(1, '你好'), saved(2, '你好呀')]),
    chat('b', [saved(1, '晚饭吃什么')])] });
  const listed = page.app.actions.listSessions().find(s => s.id === 'b');
  assert.deepEqual([listed.lastLine, listed.excerpt.zh, listed.excerpt.user], ['吃拉面吧', '吃拉面吧', '晚饭吃什么']);
  await page.app.switchSession('b');
  assert.deepEqual(texts(page.live().messages), ['晚饭吃什么'], 'a failed read keeps what is here');
  assert.match(page.notices().at(-1), /^历史记录暂时无法读取：数据库忙.*点击当前对话可重试/);
  down = false;
  await page.app.switchSession('b');
  assert.deepEqual(texts(page.stored('b').messages), ['晚饭吃什么', '吃拉面吧']);
  const { audioUrls, picture, lines: [line] } = page.live().messages[1];
  assert.deepEqual([audioUrls, picture, line.ja, line.audio.status], [['/audio/2.wav'], 'noodles', 'ラーメン', 'failed']);
  assert.match(textOf(page.dom.advRoot), /吃拉面吧/, 'the stage shows the line that was missing');
});

test('a question retried while its chat loads is kept, and the history loads on the next visit', async t => {
  const history = gate();
  const server = fakeServer({ sessions: [onServer('a', ['你好', '你好呀']), onServer('b', ['旧问', '旧答'])],
    route: async path => { if (path === '/api/chat/history') await history.promise; } });
  const page = await openPage(t, { server, chats: [chat('a', [saved(1, '你好'), saved(2, '你好呀')]),
    chat('b', [failed('u', '接着聊')])] });
  const opening = page.app.switchSession('b'), [question] = page.live().messages; await settle(2);
  assert.equal(page.app.conversation.retry(question), true);
  await settle(2);
  history.open();
  await opening;
  assert.deepEqual([shown(page.live().messages), page.app.conversation.busy], [['接着聊'], true]);
  await server.stream.requests[0].onEnd('好');
  assert.deepEqual(texts(page.stored().messages), ['接着聊', '好'], 'a page read before the retry must not replace it');
  server.find('b').history.push(row(3, '接着聊'), row(4, '好'));
  await page.app.switchSession('b');
  assert.deepEqual(texts(page.live().messages), ['旧问', '旧答', '接着聊', '好']);
});

test('older history loads by page, waits for a running reply and survives coming back to the page', async t => {
  let fail = false;
  const server = fakeServer({ sessions: [onServer('a', Array.from({ length: 250 }, (_, i) => `第${i + 1}句`))],
    route: path => (path === '/api/chat/history' && fail ? json({}, 500) : undefined) });
  const page = await openPage(t, { server, home: false, chats: [chat('a')] });
  const { app } = page, a = page.live();
  const range = () => [a.messages.length, a.messages[0].content, a.hasMoreHistory];
  assert.deepEqual(range(), [100, '第151句', true]);
  fail = true;
  page.type('写到一半');
  await app.loadOlderSessionHistory(a);
  assert.match(page.notices().at(-1), /加载更早消息失败.*重试/);
  assert.deepEqual([a.messages.length, app.adv.textbox.draft], [100, '写到一半']);
  fail = false;
  app.adv.action('log');
  app.adv.backlog.moreButton.click(); await settle();
  await page.away();
  assert.deepEqual(range(), [200, '第51句', true], 'the refresh on return keeps the page the player scrolled to');
  app.sendMessage('提问'); await settle(2);
  const reads = server.count('GET /api/chat/history');
  await app.loadOlderSessionHistory(a);
  assert.equal(server.count('GET /api/chat/history'), reads);
  assert.match(page.notices().at(-1), /回复完成后即可查看更早/);
  app.conversation.stop();
  await app.loadOlderSessionHistory(a);
  assert.deepEqual([a.messages[0].content, a.hasMoreHistory], ['第1句', false]);
});

const YUKATA = { voiceProfileId: 2, advOutfit: 'yukata' };
const oldChat = () => chat('old', [greeting, asked('u1', '明天去神社吧', { voiceKey: 'user_u1' }),
  local('a1', 'assistant', '好的，我等你。', { serverMessageId: 4, serverUserMessageId: 3 }), saved(5, '记得穿浴衣'),
  heard('a2', '嗯，一定——', 5)], { title: '和芳乃的约定', settings: YUKATA });
const OLD_LINES = ['明天去神社吧', '好的，我等你。', '记得穿浴衣', '嗯，一定——'];

function newInstall({ refuse = false } = {}) {
  const imports = [];
  const server = fakeServer({ profiles: [{ id: 1, name: '丛雨' }, { id: 2, name: '茉子' }], activeProfile: 2, imports,
    route: async (path, { body }) => {
      if (path === '/api/chat/sessions') await settle(5);
      if (path !== '/api/chat/import') return undefined;
      imports.push(body);
      if (refuse) return json({ detail: 'invalid' }, 422);
      const [{ id, title, messages }] = body.sessions;
      server.sessions.push(onServer(id, messages.map(m => m.content), { title }));
      return json({ status: 'ok', message_ids: { [id]: messages.map((_, i) => i + 1) } });
    } });
  return server;
}

test('a chat from another install is imported whole, unbound from the character that now has its id', async t => {
  const server = newInstall();
  const page = await openPage(t, { server, chats: [oldChat()] });
  assert.deepEqual(server.find('old').history.map(m => m.content_chinese), OLD_LINES);
  const old = page.live('old');
  assert.deepEqual([old.settings.voiceProfileId, old.settings.advOutfit], [null, '']);
  assert.deepEqual(server.switches, [], 'the voice of 茉子, who has the old id now, is not loaded');
  assert.match(textOf(page.dom.advRoot), /还没有选角色/, 'nor is 茉子 shown as the character of this chat');
  await page.close();
  server.find('old').history.push(row(5, '到了吗'), row(6, '到了'));
  const again = await openPage(t, { server, storage: page.storage });
  const messages = again.stored('old').messages;
  assert.deepEqual(texts(messages), [...OLD_LINES, '到了吗', '到了']);
  assert.deepEqual(messages.map(m => m.serverMessageId), [1, 2, 3, 4, 5, 6]);
  assert.deepEqual(messages.map(m => m.voiceKey).filter(Boolean), ['user_u1']);
  assert.equal(messages[0].voiceKey, 'user_u1');
  assert.equal(server.imports.length, 1);
});

test('a chat from another install that the server refuses stays in this browser only', async t => {
  const server = newInstall({ refuse: true });
  const page = await openPage(t, { server, chats: [{ ...oldChat(), unconfirmedSettingsVersion: 1 }] });
  assert.deepEqual(texts(page.stored('old').messages), [GREETING, ...OLD_LINES]);
  assert.equal(page.live('old').settings.voiceProfileId, null);
  assert.equal(server.find('old'), undefined, 'a settings save must not start it empty on the server');
});

test('a chat deleted on another device goes, one only this browser has stays, the most recent opens', async t => {
  const talk = [saved(1, '你好'), saved(2, '你好呀')];
  const server = fakeServer({ deleted: ['gone'], sessions: [onServer('b', ['你好', '你好呀']),
    onServer('a', ['你好', '你好呀'], { updated_at: '2023-11-14 23:00:00' })] });
  const page = await openPage(t, { server, activeId: 'gone', chats: [chat('a', talk),
    chat('b', talk, { updatedAt: T0 + 9e5 }), chat('gone', talk), chat('mine', [asked('u', '只在这里')]),
    chat('new', [], { unconfirmedSettingsVersion: 1 }), chat('empty')] });
  assert.deepEqual(page.state.sessions.map(s => s.id).sort(), ['a', 'b', 'mine', 'new']);
  assert.deepEqual(server.posts.map(s => s.id), ['new'], 'a new chat the server missed is sent again');
  assert.equal(page.stored('gone'), undefined);
  assert.equal(page.state.activeId, 'a', 'the server knows it was used last, on the other device');
  assert.deepEqual(shown(page.live('mine').messages), ['!只在这里']);
});

test('a question sent into a chat another tab deleted goes back to the input box with a notice', async t => {
  const message = '这个对话已经删除了，请刷新页面后新建对话。';
  const page = await openPage(t, { home: false, chats: [chat('a', [saved(1, '你好'), saved(2, '你好呀')])],
    sessions: [onServer('a', ['你好', '你好呀'])] });
  page.app.sendMessage('我叫什么？'); await settle(2);
  await page.server.stream.requests[0].onEnd('', { error: message, errorCode: 'session_deleted' });
  await settle();
  assert.deepEqual(page.notices(), [message]);
  assert.deepEqual(texts(page.live().messages), ['你好', '你好呀']);
  assert.equal(page.app.adv.textbox.draft, '我叫什么？');
});

test('the engine is only offered to start for a plain local address', () => {
  const accepted = ['http://127.0.0.1:9880', 'http://localhost:9880/', 'http://[::1]:9880', 'https://127.0.0.1:9880',
    'http://127.0.0.1:9880/proxy', 'http://192.168.1.5:9880', 'x', undefined].filter(isManagedEngineUrl);
  assert.deepEqual(accepted, ['http://127.0.0.1:9880', 'http://localhost:9880/', 'http://[::1]:9880']);
});
