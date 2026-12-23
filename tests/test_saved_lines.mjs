import assert from 'node:assert/strict';
import test from 'node:test';
import { createBacklog } from '../frontend/src/adv/backlog.js';
import { createLineFavoritesStore } from '../frontend/src/adv/line_favorites.js';
import { createSavedLines, createSavedLinesView, SAVED_LINES_KNOWN_KEY } from '../frontend/src/adv/saved_lines.js';
import { fakeDocument, microtasks } from './helpers/adv_dom.mjs';

const memory = (entries = {}) => {
  const map = new Map(Object.entries(entries));
  return { getItem: k => map.get(k) ?? null, setItem: (k, v) => map.set(k, String(v)), known: () => JSON.parse(map.get(SAVED_LINES_KNOWN_KEY)) };
};
const line = (message_id, line_index, zh, more = {}) => ({
  message_id, line_index, zh, ja: `${zh}ja`, character_name: '栞', said_at: '2026-12-20 04:00:00', session_id: 's1', audio_url: `/audio/favorites/${message_id}.wav`, ...more });

/** A server that remembers stars; `gone` lines cannot be starred. */
function server(lines = [], gone = []) {
  const s = { lines, asked: [], fail: null };
  s.request = async (url, { method = 'GET' } = {}) => {
    s.asked.push(`${method} ${url}`);
    if (s.fail) throw new Error(s.fail);
    const [, id, index] = /saved-lines\/(\d+)\/(-?\d+)/.exec(url) || [];
    if (method === 'PUT') {
      if (gone.includes(Number(id))) throw Object.assign(new Error('没有了'), { status: 404 });
      s.lines = [line(Number(id), Number(index), `新${id}`), ...s.lines];
    }
    if (method === 'DELETE') s.lines = s.lines.filter(l => !(l.message_id === Number(id) && l.line_index === Number(index)));
    return { lines: s.lines };
  };
  return s;
}
const settle = async () => { for (let i = 0; i < 8; i += 1) await microtasks(); };

test('saved lines: stars from before this version go to the server once, and stars taken off elsewhere go away', async () => {
  const s = server([line(9, 0, '别处收藏的')], [3]);
  const store = createLineFavoritesStore(memory()), storage = memory({ [SAVED_LINES_KNOWN_KEY]: '["srv:5:0"]' });
  for (const key of ['srv:1:0', 'srv:2:legacy', 'srv:3:0', 'srv:5:0', 'loc:s:m:0:x']) store.toggle(key);
  const saved = createSavedLines({ store, request: s.request, storage });
  await saved.load();
  assert.deepEqual(s.asked.filter(a => a.startsWith('PUT')), ['/1/0', '/2/-1', '/3/0'].map(p => `PUT /api/saved-lines${p}`));
  assert.deepEqual(store.keys().sort(), ['loc:s:m:0:x', 'srv:1:0', 'srv:2:legacy', 'srv:9:0']);
  assert.deepEqual(storage.known().sort(), ['srv:1:0', 'srv:2:legacy', 'srv:9:0']);
  s.asked = [];
  await saved.load();
  assert.deepEqual(s.asked, ['GET /api/saved-lines']);
});

test('saved lines: a star the server did not take is put back and says why', async () => {
  const s = server(), notices = [];
  let changes = 0;
  const store = createLineFavoritesStore(memory());
  const saved = createSavedLines({ store, request: s.request, storage: memory(), onChange: () => { changes += 1; }, onToast: t => notices.push(t) });
  s.fail = '连不上';
  assert.equal(saved.favorites.toggle('srv:1:0'), true);
  await settle();
  assert.deepEqual([store.has('srv:1:0'), changes, notices], [false, 1, ['没有收藏成功：连不上']]);
  s.fail = null;
  saved.favorites.toggle('srv:1:0'); saved.favorites.toggle('srv:1:0');
  await settle();
  assert.deepEqual([store.has('srv:1:0'), s.lines], [false, []], 'on and off quickly ends as it looks');
});

test('saved lines: a reply starred while it was written is saved once it has an id', async () => {
  const s = server(), store = createLineFavoritesStore(memory());
  const saved = createSavedLines({ store, request: s.request, storage: memory() });
  saved.favorites.toggle('loc:s:m:0:x');
  await settle();
  assert.deepEqual(s.asked, []);
  saved.favorites.replaceKey('loc:s:m:0:x', 'srv:8:0');
  await settle();
  assert.deepEqual(s.asked, ['PUT /api/saved-lines/8/0']);
});

function openLog(s) {
  const doc = fakeDocument(), root = doc.createElement('div');
  doc.body.appendChild(root);
  const calls = { played: [], jumps: [], closed: 0 };
  let finish;
  const log = createBacklog(root, {
    getSession: () => ({ id: 's2', messages: [{ id: 'm_70', role: 'assistant', serverMessageId: 70, ts: Date.now(), lines: [
      { index: 0, zh: '这段聊天的话', ja: 'x', emotion: 'happy', act: {}, audio: { status: 'skipped', chunks: [] } }] }] }),
    getSettings: () => ({ advPrimaryLanguage: 'zh', advSubtitleLanguage: 'ja' }), getCharacter: () => ({ name: '琉璃' }),
    audio: { playLine: (_i, chunks) => { calls.played.push(chunks[0].audio_url); return new Promise(r => { finish = r; }); }, stopLine() {} },
    onJumpSession: (id, hit) => calls.jumps.push([id, hit.message_id]), onClose: () => { calls.closed += 1; },
    savedLines: { store: createLineFavoritesStore(memory()), request: s.request, storage: memory() },
  });
  const click = el => el.onclick({ stopPropagation() {} });
  const tab = name => click(log.element.querySelector(`[data-log-filter="${name}"]`));
  const texts = () => log.element.querySelectorAll('.adv-log-primary').map(el => el.textContent);
  const button = text => log.element.querySelectorAll('button').find(b => b.textContent === text);
  const pressed = () => log.element.querySelectorAll('[data-log-filter]').filter(b => b.getAttribute('aria-pressed') === 'true').map(b => b.dataset.logFilter);
  return { log, calls, click, tab, texts, button, pressed, finish: r => finish(r) };
}

test('LOG: 已收藏 lists the starred lines of every chat, plays them and opens their chat', async () => {
  const s = server([line(1, 0, '早安'), line(2, 1, '晚安', { session_id: null, audio_url: null })]);
  const h = openLog(s);
  await settle();
  h.tab('favorites'); await settle();
  assert.deepEqual([h.texts(), h.pressed()], [['早安', '晚安'], ['favorites']]);
  assert.equal(h.log.element.querySelectorAll('.adv-log-replay-btn').length, 1, 'a line without a voice has no button for it');
  const voice = h.button('语音');
  h.click(voice);
  assert.deepEqual([h.calls.played, voice.classList.contains('is-playing')], [['/audio/favorites/1.wav'], true]);
  h.finish('ended'); await settle();
  assert.equal(voice.classList.contains('is-playing'), false);

  h.log.searchInput.value = '晚'; h.log.searchInput.dispatchEvent({ type: 'input' });
  assert.deepEqual(h.texts(), ['晚安']);
  h.log.searchInput.value = ''; h.log.searchInput.dispatchEvent({ type: 'input' });
  h.click(h.log.element.querySelectorAll('.adv-log-fav')[1]); await settle();
  assert.deepEqual([h.texts(), s.lines.length], [['早安'], 1]);
  h.click(h.button('去这段对话'));
  assert.deepEqual([h.calls.jumps, h.calls.closed], [[['s1', 1]], 1]);
});

test('LOG: the other filters come back to this chat from 已收藏, and a new star shows there', async () => {
  const h = openLog(server([line(1, 0, '早安')]));
  await settle();
  for (const name of ['all', 'assistant', 'voiced']) {
    h.tab('favorites'); await settle();
    h.tab(name);
    assert.deepEqual([h.texts(), h.pressed()], [['这段聊天的话'], [name]]);
  }
  h.tab('all'); h.tab('favorites'); await settle(); h.tab('global');
  assert.deepEqual(h.pressed(), ['all', 'global']);
  h.tab('favorites'); await settle(); h.tab('all');
  h.click(h.log.element.querySelector('.adv-log-fav')); await settle();
  h.tab('favorites'); await settle();
  assert.deepEqual(h.texts(), ['新70', '早安']);
});

test('LOG: an empty collection says how to star, and a failure says why', async () => {
  const s = server(), h = openLog(s);
  await settle();
  h.tab('favorites'); await settle();
  assert.match(h.log.element.querySelector('.adv-log-empty').textContent, /还没有收藏/);
  const broken = server(); broken.fail = '连不上';
  const h2 = openLog(broken);
  await settle();
  h2.tab('favorites'); await settle();
  assert.equal(h2.log.element.querySelector('.adv-log-empty').textContent, '收藏没有打开：连不上');
});

test('LOG: a line starred while it is still being said shows up in 已收藏 once it is stored', async () => {
  const s = server(), store = createLineFavoritesStore(memory());
  const doc = fakeDocument(), listEl = doc.createElement('div'), countEl = doc.createElement('div');
  const saved = createSavedLines({ store, request: s.request, storage: memory() });
  const view = createSavedLinesView({ doc, listEl, countEl, saved, getSettings: () => ({}), voiceEnabled: () => true, onOpen() {}, replay: {} });
  saved.favorites.toggle('loc:s:m:0:x');
  await view.show('');
  assert.match(listEl.querySelector('.adv-log-empty').textContent, /等角色把话说完/);
  saved.favorites.replaceKey('loc:s:m:0:x', 'srv:8:0'); await settle();
  assert.equal(listEl.querySelector('.adv-log-primary').textContent, '新8');
  view.hide(); listEl.replaceChildren();
  saved.favorites.toggle('srv:9:0'); await settle();
  assert.equal(listEl.children.length, 0, 'a list that is not on screen is left alone');
});
