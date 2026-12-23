// The same chats open on another device or in another tab: nothing newer is overwritten by this page.
import assert from 'node:assert/strict';
import test from 'node:test';
import { fakeServer, openPage, chat, saved, onServer, settle, gate, json, textOf, KEY } from './helpers/app_page.mjs';
import { openSessionSettings } from '../frontend/src/controllers/voice_settings.js';
import { serverTimestamp } from '../frontend/src/session_data.js';

const PROFILES = [{ id: 7, name: '芳乃' }, { id: 8, name: '丛雨' }];
const TALK = [saved(1, '你好'), saved(2, '晚安')];
const MINE = { voiceProfileId: 7, temperature: 0.7, advPlayerName: '我', advWindowOpacity: 80 };

function twoChats(options = {}) {
  const server = fakeServer({ profiles: PROFILES, activeProfile: 7, ...options, sessions: ['a', 'b'].map(id =>
    onServer(id, ['你好', '晚安'], { voice_profile_id: 7, settings: { ...MINE } })) });
  /** On the phone: another character, a higher temperature, a new player name. */
  server.editOnPhone = () => Object.assign(server.find('a'), { voice_profile_id: 8, updated_at: '2030-01-01 00:00:00',
    settings: { ...server.find('a').settings, voiceProfileId: 8, temperature: 1.2, advPlayerName: '小明' } });
  server.settingsOf = id => {
    const { voiceProfileId, temperature, advPlayerName, advWindowOpacity } = server.find(id).settings;
    return [voiceProfileId, temperature, advPlayerName, advWindowOpacity];
  };
  return server;
}
const open = (t, server, options) => openPage(t, { server, home: false,
  chats: ['a', 'b'].map(id => chat(id, TALK, { settings: MINE })), ...options });
const holdList = server => {
  const list = gate();
  server.route = async (path, { method }) => {
    if (path === '/api/chat/sessions' && method === 'GET') await list.promise;
  };
  return list;
};
function setOpacity(page, value) {
  const panel = page.app.adv.configPanel;
  if (!panel.isOpen) panel.open();
  panel.controls.advWindowOpacity.value = value;
  return panel;
}

for (const [name, mine, theirs, { refuse = false, title, player, posted, unconfirmed }] of [
  ['settings this page could not confirm win and are sent', { unconfirmedSettingsVersion: 1 }, {},
    { title: '本地名', player: '本地', posted: 1 }],
  ['a second refusal keeps them waiting', { unconfirmedSettingsVersion: 1 }, {},
    { refuse: true, title: '本地名', player: '本地', posted: 1, unconfirmed: 1 }],
  ['the server wins otherwise, even over a later local reply', { updatedAt: 1.9e12 }, {},
    { title: '手机上改的名', player: '手机', posted: 0 }],
  ['an unnamed chat takes the name from the server', { title: '新对话', unconfirmedSettingsVersion: 1 }, {},
    { title: '手机上改的名', player: '本地', posted: 1 }],
  ['a placeholder name on the server is ignored', {}, { title: '新对话' }, { title: '本地名', player: '手机', posted: 0 }],
]) {
  test(`startup: ${name}`, async t => {
    const server = fakeServer({ sessions: [onServer('a', ['你好', '晚安'],
      { title: '手机上改的名', settings: { advPlayerName: '手机' }, ...theirs })] });
    let posts = 0;
    server.route = (path, { method }) => {
      if (path !== '/api/chat/sessions' || method !== 'POST') return undefined;
      posts++;
      return refuse ? json({ detail: '数据库忙' }, 503) : undefined;
    };
    const page = await openPage(t, { server, chats: [chat('a', TALK,
      { title: '本地名', settings: { advPlayerName: '本地' }, ...mine })] });
    for (const session of [page.live(), page.stored()]) {
      assert.deepEqual([session.title, session.settings.advPlayerName], [title, player]);
      assert.equal(session.unconfirmedSettingsVersion, unconfirmed);
      if (!posted) assert.equal(session.updatedAt, serverTimestamp('2023-11-14 22:15:00'));
    }
    assert.equal(posts, posted);
    const { title: sent, settings } = server.find('a');
    if (posted && !refuse) assert.deepEqual([sent, settings.advPlayerName], [title, player]);
  });
}

test('settings changed while the startup save is on its way are not marked as confirmed by it', async t => {
  const server = twoChats(), first = gate();
  let posts = 0;
  server.route = async (path, { method }) => {
    if (path !== '/api/chat/sessions' || method !== 'POST') return undefined;
    if (++posts === 1) return first.promise.then(() => json({}));
    return json({ detail: '忙' }, 503);
  };
  const page = await open(t, server, { chats: [chat('a', TALK, { settings: MINE, unconfirmedSettingsVersion: 1 })] });
  const saving = setOpacity(page, '30').save(); await settle();
  first.open();
  assert.equal(await saving, false, 'the panel reports the refused save');
  assert.equal(page.stored().unconfirmedSettingsVersion, 2);
  assert.equal(page.stored().settings.advWindowOpacity, 30);
});

test('coming back shows what the phone saved, and a save here changes only its own field', async t => {
  const server = twoChats(), page = await open(t, server);
  server.editOnPhone();
  const reads = server.count('GET /api/chat/sessions');
  await page.away(1000);
  assert.equal(server.count('GET /api/chat/sessions'), reads, 'a quick tab switch reads nothing');
  await page.away();
  assert.deepEqual(server.switches, [7, 8], 'the voice follows the character picked on the phone');
  page.app.adv.action('log');
  assert.match(textOf(page.dom.advRoot), /丛雨/);
  assert.match(textOf(page.dom.advRoot), /小明/);
  page.app.adv.action('log');
  await setOpacity(page, '50').save();
  assert.deepEqual(server.settingsOf('a'), [8, 1.2, '小明', 50]);
});

test('a tab opened in the background catches up when it is first shown', async t => {
  const server = twoChats(), page = await open(t, server, { hidden: true });
  server.editOnPhone();
  await page.away();
  assert.equal(page.live().settings.voiceProfileId, 8);
});

test('returning without a new character does not try a failed voice again or repeat its notice', async t => {
  const server = twoChats();
  let switches = 0;
  server.route = path => (path === '/api/voice/switch' ? (switches++, json({ detail: '引擎未启动' }, 502)) : undefined);
  const page = await open(t, server);
  const before = [switches, page.notices().length];
  await page.away();
  assert.deepEqual([switches, page.notices().length], before);
});

test('an editor left open keeps its draft, and saving it after return first reads the phone\'s changes', async t => {
  const server = twoChats(), page = await open(t, server);
  const panel = setOpacity(page, '40');
  server.editOnPhone();
  await page.away();
  assert.deepEqual([panel.isOpen, panel.controls.advWindowOpacity.value], [true, '40']);
  assert.equal(page.live().settings.advWindowOpacity, 80);
  await panel.save();
  assert.deepEqual(server.settingsOf('a').filter(value => value !== '我'), [8, 1.2, 40]);
});

test('the character window left open while away keeps the player name saved on the phone', async t => {
  const server = twoChats(), page = await open(t, server);
  await openSessionSettings();
  server.editOnPhone();
  await page.away();
  page.dom.sTtsSpeed.value = '1.2';
  page.dom.sSave.click(); await settle(20);
  assert.equal(server.find('a').settings.ttsSpeed, 1.2);
  assert.equal(server.find('a').settings.advPlayerName, '小明');
});

test('a save during the return refresh waits for it and lands in the chat it was made in', async t => {
  const server = twoChats(), page = await open(t, server);
  server.editOnPhone();
  const list = holdList(server);
  await page.away();
  const saving = setOpacity(page, '45').save(); await settle();
  assert.equal(server.posts.length, 0, 'the old copy is not posted before the phone\'s changes arrive');
  await page.app.switchSession('b');
  list.open();
  await saving; await settle();
  assert.deepEqual(server.settingsOf('a').filter(value => value !== '我'), [8, 1.2, 45]);
  assert.deepEqual(server.settingsOf('b'), [7, 0.7, '我', 80]);
});

test('settings of an empty chat deleted elsewhere are not saved into the chat that replaces it', async t => {
  const server = twoChats();
  server.find('a').history = [];
  const page = await open(t, server,
    { chats: [chat('a', [], { settings: MINE }), chat('b', TALK, { settings: MINE })] });
  server.sessions.shift();
  const list = holdList(server);
  await page.away();
  const saving = setOpacity(page, '45').save(); await settle();
  list.open();
  assert.equal(await saving, false);
  assert.deepEqual([server.posts.length, page.state.activeId], [0, 'b']);
  assert.deepEqual(server.settingsOf('b'), [7, 0.7, '我', 80]);
});

async function unnamedChat(t) {
  const server = twoChats();
  Object.assign(server.find('a'), { title: '新对话', history: [] });
  return [server, await open(t, server, { chats: [chat('a', [], { title: '新对话', settings: MINE })] })];
}
const otherTabSaves = page => {
  const data = JSON.parse(page.storage.get(KEY));
  Object.assign(data.sessions[0].settings, { advPlayerName: '新名', advWindowOpacity: 30 });
  page.storage.set(KEY, JSON.stringify(data));
};
for (const [name, act] of [
  ['sending the first message', page => page.app.sendMessage('你好')],
  ['saving display settings', async page => assert.equal(await setOpacity(page, '50').save(), false)],
  ['starting a new chat', page => page.app.actions.startNew()],
  ['coming back to it', page => page.away()],
]) {
  test(`${name} in a stale tab does not overwrite what another tab saved`, async t => {
    const [server, page] = await unnamedChat(t);
    otherTabSaves(page);
    const reads = server.count('GET /api/chat/sessions');
    await act(page); await settle();
    page.app.conversation.stop();
    assert.equal(server.posts.length, 0);
    assert.equal(server.count('GET /api/chat/sessions'), reads);
    assert.deepEqual([page.stored('a').settings.advPlayerName, page.stored('a').settings.advWindowOpacity], ['新名', 30]);
  });
}

test('with the browser storage full, the server still gets the new title and settings', async t => {
  const [server, page] = await unnamedChat(t);
  await openSessionSettings();
  globalThis.localStorage.setItem = () => { throw Object.assign(new Error('quota'), { name: 'QuotaExceededError' }); };
  page.dom.sTemp.value = '1.25';
  page.dom.sSave.click(); await settle(20);
  page.app.sendMessage('第一句话'); await settle();
  page.app.conversation.stop();
  assert.deepEqual([server.find('a').title, server.find('a').settings.temperature], ['第一句话', 1.25]);
  assert.equal(page.stored('a').settings.temperature, 0.7);
});
