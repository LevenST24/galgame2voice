import assert from 'node:assert/strict';
import test from 'node:test';
import {
  createLineFavoritesStore, makeLineFavoriteKey, migrateFavoriteMessageKeys,
} from '../frontend/src/adv/line_favorites.js';
import { SAVED_LINES_KNOWN_KEY, createSavedLines } from '../frontend/src/adv/saved_lines.js';
import { createStageStar } from '../frontend/src/adv/stage_star.js';
import { microtasks } from './helpers/adv_dom.mjs';
import { memoryStorage, openLog } from './helpers/adv_log_app.mjs';

const line = (message_id, line_index, zh, more) => ({ message_id, line_index, zh, ja: `${zh}ja`, session_id: 's1',
  character_name: '栞', said_at: '2026-12-20 04:00:00', audio_url: `/audio/favorites/${message_id}.wav`, ...more });

/** A server that remembers stars; `gone` lines cannot be starred. */
function server(lines = [], gone = []) {
  const s = { lines, asked: [], fail: null };
  s.request = async (url, { method = 'GET' } = {}) => {
    s.asked.push(`${method} ${url}`);
    if (s.fail) throw new Error(s.fail);
    const [id, index] = url.split('/').slice(-2).map(Number);
    if (method === 'PUT') {
      if (gone.includes(id)) throw Object.assign(new Error('没有了'), { status: 404 });
      s.lines = [line(id, index, `新${id}`), ...s.lines];
    }
    if (method === 'DELETE') s.lines = s.lines.filter(l => l.message_id !== id || l.line_index !== index);
    return { lines: s.lines };
  };
  return s;
}
const settle = async () => { for (let i = 0; i < 8; i += 1) await microtasks(); };

test('stars from before this version go to the server once, and stars taken off elsewhere go away', async () => {
  const s = server([line(9, 0, '别处收藏的')], [3]), store = createLineFavoritesStore(memoryStorage());
  const storage = memoryStorage({ [SAVED_LINES_KNOWN_KEY]: '["srv:5:0"]' });
  for (const key of ['srv:1:0', 'srv:2:legacy', 'srv:3:0', 'srv:5:0', 'loc:s:m:0:x']) store.toggle(key);
  const saved = createSavedLines({ store, request: s.request, storage });
  await saved.load();
  assert.deepEqual(s.asked.slice(1, 4), ['1/0', '2/-1', '3/0'].map(id => `PUT /api/saved-lines/${id}`));
  assert.deepEqual(store.keys().sort(), ['loc:s:m:0:x', 'srv:1:0', 'srv:2:legacy', 'srv:9:0']);
  s.asked = [];
  await saved.load();
  assert.deepEqual(s.asked, ['GET /api/saved-lines']);
});

test('a star the server did not take is put back and says why', async () => {
  const s = server(), notices = [], store = createLineFavoritesStore(memoryStorage());
  const { favorites } = createSavedLines({ store, request: s.request, storage: memoryStorage(),
    onToast: text => notices.push(text) });
  s.fail = '连不上';
  assert.equal(favorites.toggle('srv:1:0'), true);
  await settle();
  assert.deepEqual([store.has('srv:1:0'), notices], [false, ['没有收藏成功：连不上']]);
  s.fail = null;
  favorites.toggle('srv:1:0');
  favorites.toggle('srv:1:0');
  await settle();
  assert.deepEqual([store.has('srv:1:0'), s.lines], [false, []], 'on and off quickly ends as it looks');
});

test('stars are found again after a reload, keep to their line, and work without browser storage', () => {
  const storage = memoryStorage();
  createLineFavoritesStore(storage).toggle('srv:42:1');
  assert.equal(createLineFavoritesStore(storage).has(makeLineFavoriteKey({ messageId: 'm_42', lineIndex: 1 })), true);
  const local = { sessionId: 's', messageId: 'live', lineIndex: 0, zh: '晚安', ja: 'おやすみ' };
  const keys = [{}, {}, { lineIndex: 1 }, { zh: '早安' }].map(other => makeLineFavoriteKey({ ...local, ...other }));
  assert.deepEqual([keys[0] === keys[1], new Set(keys).size], [true, 3]);
  const broken = () => { throw new Error('SecurityError'); };
  const store = createLineFavoritesStore({ getItem: broken, setItem: broken, removeItem: broken });
  for (const lineIndex of [0, null]) store.toggle(makeLineFavoriteKey({ ...local, lineIndex }));
  const move = toMessage => migrateFavoriteMessageKeys(store, { sessionId: 's', fromMessageId: 'live', toMessage });
  assert.equal(move({ id: 'm_7', lines: [{ index: 0, zh: '晚安', ja: 'おやすみ' }] }), 1);
  assert.equal(move({ id: 'm_8', content: '晚安', japanese: 'おやすみ' }), 1);
  assert.deepEqual(store.keys().sort(), ['srv:7:0', 'srv:8:legacy']);
  const few = createLineFavoritesStore(memoryStorage(), 2);
  for (const key of ['a', 'b', 'c', '']) few.toggle(key);
  assert.deepEqual(few.keys(), ['b', 'c'], 'the oldest star makes room');
});

function open(t, s) {
  const line = { index: 0, zh: '这段聊天的话', ja: 'x', emotion: 'happy', act: {}, audio: { status: 'skipped', chunks: [] } };
  const h = openLog(t, { id: 's2', messages: [{ id: 'm_70', role: 'assistant', ts: Date.now(), lines: [line] }] },
    { savedLines: { store: createLineFavoritesStore(memoryStorage()), request: s.request, storage: memoryStorage() } });
  const go = async name => {
    h.tab(name);
    await settle();
  };
  return { ...h, go };
}

test('已收藏 lists the starred lines of every chat, plays them and opens their chat', async t => {
  const s = server([line(1, 0, '早安'), line(2, 1, '晚安', { session_id: null, audio_url: null })]), h = open(t, s);
  await settle();
  await h.go('favorites');
  assert.deepEqual([h.texts(), h.pressed()], [['早安', '晚安'], ['favorites']]);
  assert.equal(h.all('.adv-log-replay-btn').length, 1, 'a line without a voice has no button for it');
  const voice = h.button('语音');
  voice.click();
  assert.equal(h.audio.played[0][2], '/audio/favorites/1.wav');
  assert.equal(voice.classList.contains('is-playing'), true);
  await h.audio.finish('ended');
  assert.equal(voice.classList.contains('is-playing'), false);
  h.search('晚');
  assert.deepEqual(h.texts(), ['晚安']);
  h.search('');
  h.all('.adv-log-fav')[1].click();
  await settle();
  assert.deepEqual([h.texts(), s.lines.length], [['早安'], 1]);
  h.button('去这段对话').click();
  assert.deepEqual([h.calls.jumps, h.calls.closed], [[['s1', 1]], 1]);
});

test('the other filters come back to this chat from 已收藏, and a new star shows there', async t => {
  const h = open(t, server());
  await settle();
  for (const name of ['all', 'assistant', 'voiced']) {
    await h.go('favorites');
    assert.match(h.empty(), /还没有收藏/);
    h.tab(name);
    assert.deepEqual([h.texts(), h.pressed()], [name === 'voiced' ? [] : ['这段聊天的话'], [name]]);
  }
  await h.go('favorites');
  h.tab('global');
  assert.deepEqual(h.pressed(), ['all', 'global']);
  await h.go('favorites');
  h.tab('all');
  const star = h.one('.adv-log-fav');
  star.click();
  assert.deepEqual([star.textContent, star.title], ['★', '取消收藏']);
  await h.go('favorites');
  assert.deepEqual(h.texts(), ['新70']);
  const broken = server();
  broken.fail = '连不上';
  const offline = open(t, broken);
  await offline.go('favorites');
  assert.equal(offline.empty(), '收藏没有打开：连不上');
});

test('a line starred while it is still being said is saved once the reply is stored', async t => {
  const s = server(), previous = globalThis.localStorage, LINE = { index: 1, zh: '一起走吧', ja: '行こう' };
  globalThis.localStorage = memoryStorage();
  t.after(() => { globalThis.localStorage = previous; });
  const getTurn = () => ({ sessionId: 's', turnId: 'live_1' });
  const star = createStageStar({ getTurn, savedLines: { request: s.request } });
  star.toggle(LINE);
  await settle();
  assert.deepEqual([star.has(LINE), s.asked], [true, []]);
  star.settle({ id: 'm_7', serverMessageId: 7, lines: [{ index: 0, zh: '嗯', ja: 'うん' }, LINE] });
  await settle();
  assert.deepEqual([star.has(LINE), s.asked], [true, ['PUT /api/saved-lines/7/1']]);
  createLineFavoritesStore().toggle('srv:7:1');
  star.refresh();
  assert.deepEqual([star.has(LINE), star.has(null)], [false, null], 'the star was taken off in the log');
});
