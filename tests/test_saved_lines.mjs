import assert from 'node:assert/strict';
import test from 'node:test';
import { createSavesView } from '../frontend/src/adv/save_slots.js';
import { createDiaryView, dayLabel } from '../frontend/src/adv/diary.js';
import {
  createLineFavoritesStore, makeLineFavoriteKey, migrateFavoriteMessageKeys,
} from '../frontend/src/adv/line_favorites.js';
import { SAVED_LINES_KNOWN_KEY, createSavedLines } from '../frontend/src/adv/saved_lines.js';
import { createStageStar } from '../frontend/src/adv/stage_star.js';
import { saveVoiceFile, voiceFilename } from '../frontend/src/adv/voice_file.js';
import { GREETING } from '../frontend/src/store.js';
import { fakeDocument, microtasks } from './helpers/adv_dom.mjs';
import { memoryStorage, openLog } from './helpers/adv_log_app.mjs';

/** A server that remembers stars; line 3 is gone and cannot be starred. */
function server(...lines) {
  const line = (message_id, line_index, zh, more) => ({ message_id, line_index, zh, ja: `${zh}ja`, session_id: 's1',
    character_name: '栞', said_at: '2026-12-20 04:00:00', audio_url: `/audio/favorites/${message_id}.wav`, ...more });
  const s = { lines: lines.map(entry => line(...entry)), asked: [], fail: null };
  s.request = async (url, { method = 'GET' } = {}) => {
    s.asked.push(`${method} ${url}`);
    if (s.fail) throw new Error(s.fail);
    const [id, index] = url.split('/').slice(-2).map(Number);
    if (method === 'PUT' && id === 3) throw Object.assign(new Error('没有了'), { status: 404 });
    if (method === 'PUT') s.lines = [line(id, index, `新${id}`), ...s.lines];
    if (method === 'DELETE') s.lines = s.lines.filter(l => l.message_id !== id || l.line_index !== index);
    return { lines: s.lines };
  };
  return s;
}
const settle = async () => { for (let i = 0; i < 8; i += 1) await microtasks(); };

test('stars from before this version go to the server once, and stars taken off elsewhere go away', async () => {
  const s = server([9, 0, '别处收藏的']), store = createLineFavoritesStore(memoryStorage());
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
  favorites.toggle('srv:1:0');
  await settle();
  assert.deepEqual([store.has('srv:1:0'), notices], [false, ['没有收藏成功：连不上']]);
  s.fail = null;
  for (let i = 0; i < 2; i += 1) favorites.toggle('srv:1:0');
  await settle();
  assert.deepEqual([store.has('srv:1:0'), s.lines], [false, []], 'on and off quickly ends as it looks');
});

test('stars are found again after a reload, keep to their line, and work without browser storage', () => {
  const storage = memoryStorage(), broken = () => { throw new Error('SecurityError'); };
  createLineFavoritesStore(storage).toggle('srv:42:1');
  assert.equal(createLineFavoritesStore(storage).has(makeLineFavoriteKey({ messageId: 'm_42', lineIndex: 1 })), true);
  const local = { sessionId: 's', messageId: 'live', lineIndex: 0, zh: '晚安', ja: 'おやすみ' };
  const keys = [{}, {}, { lineIndex: 1 }, { zh: '早安' }].map(other => makeLineFavoriteKey({ ...local, ...other }));
  assert.deepEqual([keys[0] === keys[1], new Set(keys).size], [true, 3]);
  const store = createLineFavoritesStore({ getItem: broken, setItem: broken, removeItem: broken });
  for (const lineIndex of [0, null]) store.toggle(makeLineFavoriteKey({ ...local, lineIndex }));
  for (const toMessage of [{ id: 'm_7', lines: [{ index: 0, zh: '晚安', ja: 'おやすみ' }] },
    { id: 'm_8', content: '晚安', japanese: 'おやすみ' }]) {
    assert.equal(migrateFavoriteMessageKeys(store, { sessionId: 's', fromMessageId: 'live', toMessage }), 1);
  }
  assert.deepEqual(store.keys().sort(), ['srv:7:0', 'srv:8:legacy']);
});

function open(t, s, id = 'm_70') {
  const line = { index: 0, zh: '这段聊天的话', ja: 'x', act: {}, audio: { status: 'skipped', chunks: [] } };
  const h = openLog(t, { id: 's2', messages: [{ id, role: 'assistant', ts: Date.now(), lines: [line] }] },
    { savedLines: { store: createLineFavoritesStore(memoryStorage()), request: s.request, storage: memoryStorage() } });
  return { ...h, async go(name) {
    h.tab(name);
    await settle();
  } };
}

test('已收藏 lists the starred lines of every chat, plays them and opens their chat', async t => {
  const s = server([1, 0, '早安'], [2, 1, '晚安', { session_id: null, audio_url: null }]), h = open(t, s);
  await h.go('favorites');
  assert.deepEqual([h.texts(), h.pressed()], [['早安', '晚安'], ['favorites']]);
  const voice = h.button('语音');
  voice.click();
  assert.deepEqual([h.audio.played[0][2], h.all('.is-playing')], ['/audio/favorites/1.wav', [voice]]);
  await h.audio.finish('ended');
  assert.equal(h.all('.is-playing').length, 0);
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
  for (const [name, shown, pressed] of [['voiced', [], ['voiced']], ['assistant', ['这段聊天的话'], ['assistant']],
    ['all', ['这段聊天的话'], ['all']]]) {
    await h.go('favorites');
    assert.match(h.empty(), /还没有收藏/);
    h.tab(name);
    assert.deepEqual([h.texts(), h.pressed()], [shown, pressed]);
  }
  await h.go('favorites');
  assert.deepEqual([h.one('.adv-log-title').getAttribute('aria-pressed'), h.one('[data-log-filter="voiced"]').hidden], ['false', true]);
  h.one('.adv-log-title').click();
  assert.deepEqual([h.texts(), h.pressed(), h.one('[data-log-filter="voiced"]').hidden], [['这段聊天的话'], ['all'], false]);
  const star = h.one('.adv-log-fav');
  star.click();
  assert.deepEqual([star.textContent, star.title], ['★', '取消收藏']);
  await h.go('favorites');
  assert.deepEqual(h.texts(), ['新70']);
  const speaking = open(t, server(), 'live');
  speaking.one('.adv-log-fav').click();
  await speaking.go('favorites');
  assert.match(speaking.empty(), /等角色把话说完就会出现/);
  const offline = open(t, Object.assign(server(), { fail: '连不上' }));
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

test('导出剧本 saves the chat, with the reply being written, as a readable Markdown file', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const blobs = [], toasts = [], links = [], favoritesStore = createLineFavoritesStore(null);
  t.mock.method(URL, 'createObjectURL', blob => `blob:${blobs.push(blob)}`);
  t.mock.method(URL, 'revokeObjectURL', () => {});
  favoritesStore.toggle('srv:42:1');
  const greeting = { id: 'g', role: 'assistant', content: GREETING, noVoice: true };
  const session = { id: 's', title: '放学后: <教室>', messages: [greeting] };
  let live = null;
  const { doc, button } = openLog(t, session, { favoritesStore, getSettings: () => ({ advPlayerName: '主角' }),
    getLiveMessage: () => live, wallNow: () => Date.UTC(2026, 11, 15, 2, 3, 4), onToast: text => toasts.push(text) });
  const create = doc.createElement;
  doc.createElement = tag => Object.assign(create(tag), tag === 'a' && {
    click() { links.push([this.href, this.download]); } });
  button('导出剧本').click();
  assert.deepEqual([links, toasts], [[], ['当前会话暂无可导出的对话']]);
  session.messages.push({ id: 'u1', role: 'user', content: '一起回去吧。<img onerror=alert(1)>' },
    { id: 'u2', role: 'user', content: '  ' }, { id: 'a1', serverMessageId: 42, role: 'assistant', lines: [
      { index: 0, zh: '好呀！', ja: 'うん！' }, { index: 1, zh: '同じ', ja: '同じ' }, { index: 2, zh: ' ', ja: '' }] });
  live = { id: 'a2', role: 'assistant', content: '旧的回复', japanese: '旧い' };
  button('导出剧本').click();
  assert.deepEqual(links, [['blob:1', '放学后-教室-script.md']]);
  assert.equal(await blobs[0].text(), [
    '# 放学后: &lt;教室&gt;', '> 角色：栞 · 导出时间：2026-12-15 02:03:04 UTC · 共 4 句',
    '**主角**: 一起回去吧。&lt;img onerror=alert(1)&gt;', '**栞**: 好呀！\n> うん！', '**栞** ★: 同じ',
    '**栞**: 旧的回复\n> 旧い\n',
  ].join('\n\n'));
  session.hasMoreHistory = true;
  button('导出剧本').click();
  assert.deepEqual(toasts.slice(1), ['已导出对话剧本', '已导出对话剧本（仅含当前已加载记录）']);
});

test('the voice of a line is saved under who said what; a refusal saves nothing', async t => {
  const named = (character_name, zh, audio_url, ja) => voiceFilename({ character_name, zh, ja, audio_url });
  assert.equal(named('栞', '真的吗？ 那/好:吧', '/a.wav?v=2'), '栞 真的吗？ 那 好 吧.wav');
  assert.equal(named('', '', '/a.ogg', 'うん...'), '角色 うん.ogg');
  assert.ok(named('栞', '好'.repeat(200), '/a.wav').length < 60);
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const answers = [new Response('RIFF'), new Response('', { status: 404 })], saved = [];
  t.mock.method(globalThis, 'fetch', async () => answers.shift());
  const link = { click() { saved.push([this.download, this.href.startsWith('blob:')]); }, remove() {} };
  const save = () => saveVoiceFile({ createElement: () => link, body: { appendChild() {} } },
    { character_name: '栞', zh: '晚安', audio_url: '/audio/favorites/a.wav' });
  await save();
  t.mock.timers.tick(30000);
  await assert.rejects(save(), /404/);
  assert.deepEqual(saved, [['栞 晚安.wav', true]]);
});

function diaryServer(entries = [], last_day = '2026-12-23') {
  const s = { entries, stale: false, fail: null, asked: [], hold: null };
  s.request = async (url, { method = 'GET' } = {}) => {
    s.asked.push(`${method} ${url}`);
    if (method === 'GET') {
      const done = !s.stale && s.entries.some(e => e.day === last_day);
      return { character_name: '栞', voice_profile_id: 3, entries: [...s.entries], today: '2026-12-23', last_day,
        writable_day: done ? null : last_day };
    }
    await s.hold;
    if (s.fail) throw new Error(s.fail);
    const day = method === 'DELETE' ? url.split('/').at(-1) : last_day;
    s.entries = s.entries.filter(e => e.day !== day);
    if (method === 'POST') s.entries.unshift({ day, text: '新写的一篇' });
  };
  return s;
}

function openDiary(s, more) {
  const doc = fakeDocument(), listEl = doc.createElement('div'), countEl = doc.createElement('span');
  const view = createDiaryView({ doc, listEl, countEl, request: s.request,
    getSession: () => ({ id: 'chat', settings: { voiceProfileId: 3 } }), ...more });
  const contents = selector => listEl.querySelectorAll(selector).map(el => el.textContent);
  return { view, listEl, countEl, buttons: () => contents('button'), texts: () => contents('.adv-log-primary'),
    empty: () => contents('.adv-log-empty'),
    async press(text) {
      listEl.querySelectorAll('button').find(b => b.textContent === text).click();
      await microtasks();
      await microtasks();
    } };
}

test('the character writes about today; the entry can be written again or deleted after a second click', async () => {
  const s = diaryServer([{ day: '2026-12-21', text: '旧的一篇' }]), h = openDiary(s);
  await h.view.show('');
  assert.deepEqual([h.buttons(), h.texts(), h.countEl.textContent], [['请栞写今天的日记', '删除'], ['旧的一篇'], '共 1 篇']);
  assert.match(s.asked[0], /session_id=chat&.*voice_profile_id=3/);
  let release;
  s.hold = new Promise(resolve => { release = resolve; });
  await h.press('请栞写今天的日记');
  assert.deepEqual([h.buttons(), h.listEl.querySelector('button').disabled], [['栞正在写日记…'], true]);
  h.view.hide();
  h.listEl.replaceChildren();
  release();
  await microtasks();
  assert.deepEqual(h.texts(), [], 'an entry that arrives after leaving does not take over the list');
  await h.view.show('');
  assert.deepEqual([h.buttons(), h.texts()], [['重写', '删除', '删除'], ['新写的一篇', '旧的一篇']]);
  s.asked = [];
  await h.press('重写');
  await h.press('再点一次，换掉这篇');
  assert.equal(s.asked[0], 'POST /api/diary');
  await h.press('删除');
  await h.press('再点一次删除');
  assert.deepEqual([h.texts(), h.buttons()], [['旧的一篇'], ['请栞写今天的日记', '删除']]);
});

test('the page says what can be written, what went wrong and what a search found', async () => {
  const s = diaryServer(), h = openDiary(s);
  await h.view.show('');
  assert.deepEqual(h.empty(), ['栞还没有写过日记。写好的会一直留在这里']);
  s.fail = '模型写得太久了，稍后再试一次。';
  await h.press('请栞写今天的日记');
  assert.deepEqual([h.empty(), h.buttons()], [[s.fail], ['请栞写今天的日记']]);
  s.stale = true;
  s.entries = [{ day: '2026-12-23', text: '一起看了雪' }, { day: '2025-01-02', text: '下雨了' }];
  const later = openDiary(s);
  await later.view.show('');
  assert.equal(later.buttons()[0], '后来又聊了，重写');
  await later.view.show('雪');
  assert.deepEqual([later.texts(), later.countEl.textContent], [['一起看了雪'], '匹配 1 / 2']);
  await later.view.show('没有的');
  assert.deepEqual(later.empty(), ['日记里没有找到']);
  assert.deepEqual(['2026-12-05', '2025-01-02'].map(day => dayLabel(day, '2026-12-23')), ['12月5日', '2025年1月2日']);
});

test('the pictures of the day stand under the entry, and one that is gone leaves no gap', async () => {
  const h = openDiary(diaryServer([{ day: '2026-12-23', text: '海', pictures: ['a.jpg', 'b.jpg'] }]));
  await h.view.show('');
  const images = () => h.listEl.querySelectorAll('img').map(image => image.src);
  assert.deepEqual(images(), ['/audio/pictures/a.jpg', '/audio/pictures/b.jpg']);
  h.listEl.querySelector('img').onerror();
  assert.deepEqual(images(), ['/audio/pictures/b.jpg']);
});

test('the character reads an entry aloud, making the next sentence while one is heard', async () => {
  const s = diaryServer([{ day: '2026-12-23', text: '两句话' }]), voiced = [], heard = [];
  let ended, broken = true;
  const request = async (url, options) => {
    if (url.endsWith('/reading')) return { lines: [{ emotion: 'shy', ja: '一つ目。' }, { emotion: 'happy', ja: '二つ目。' }] };
    if (!url.startsWith('/api/voice')) return s.request(url, options);
    if (broken) throw new Error('语音引擎没有启动');
    const body = JSON.parse(options.body);
    voiced.push([body.text, body.emotion, body.voice_profile_id, body.session_id]);
    return { audio: { chunks: [{ audio_url: `/audio/${body.line_index}.wav` }] } };
  };
  const replay = { state: { replaySequence: 0 }, audio: { playLine(_index, chunks) {
    heard.push(chunks[0].audio_url);
    return new Promise(resolve => { ended = resolve; });
  } },
  stop() {
    this.state.replaySequence += 1;
    ended?.('stopped');
  } };
  const h = openDiary(s, { request, replay, voiceEnabled: () => true });
  await h.view.show('');
  await h.press('念给我听');
  assert.deepEqual([h.empty(), h.buttons()[0]], [['没有念成：语音引擎没有启动'], '念给我听']);
  broken = false;
  await h.press('念给我听');
  assert.deepEqual([h.buttons()[0], heard], ['停下', ['/audio/0.wav']]);
  assert.deepEqual(voiced, [['一つ目。', 'shy', 3, 'chat'], ['二つ目。', 'happy', 3, 'chat']]);
  for (const played of [2, 2]) {
    ended('ended');
    await microtasks();
    assert.equal(heard.length, played);
  }
  await h.press('念给我听');
  await h.press('停下');
  assert.deepEqual([h.buttons()[0], heard.length, voiced.length], ['念给我听', 3, 2], 'the voice is not made twice');
  await h.press('念给我听');
  h.view.hide();
  await microtasks();
  assert.equal(heard.length, 4, 'leaving the page stops it');
});

test('the recap of a long chat stands on top of the diary and can be corrected', async () => {
  const { request: get } = diaryServer(), saved = [];
  let fail = '断网了';
  const h = openDiary({ request: async (url, options = {}) => {
    if (options.method !== 'PUT') return { ...await get(url, options), recap: '说好了去看海。' };
    saved.push([url, JSON.parse(options.body)]);
    if (fail) throw new Error(fail);
    return { recap: '说好了去爬山。' };
  } });
  const box = () => h.listEl.querySelector('textarea');
  await h.view.show('');
  assert.deepEqual(h.texts(), ['说好了去看海。']);
  await h.press('修改');
  assert.equal(box().value, '说好了去看海。');
  box().value = ' 说好了去爬山。';
  box().dispatchEvent({ type: 'input' });
  await h.press('保存');
  assert.match(h.empty()[0], /断网了/);
  assert.equal(box().value, ' 说好了去爬山。', 'what was typed is still there');
  fail = '';
  await h.press('保存');
  assert.deepEqual(saved.at(-1), ['/api/diary/recap', { session_id: 'chat', text: '说好了去爬山。' }]);
  assert.deepEqual(h.texts(), ['说好了去爬山。']);
  await h.view.show('山');
  assert.deepEqual(h.texts(), [], 'searching looks through the diary only');
});

test('日记 is a page of 记录', async t => {
  const { request } = diaryServer([{ day: '2026-12-23', text: '今天的事' }]);
  const h = openLog(t, { id: 'chat', messages: [] }, { diary: { request } });
  for (const [tab, shown] of [['diary', ['今天的事']], ['all', []], ['diary', ['今天的事']]]) {
    h.tab(tab);
    await microtasks();
    assert.deepEqual(h.texts(), shown);
  }
});

test('a moment is saved, opened and deleted after a second click', async () => {
  const doc = fakeDocument(), listEl = doc.createElement('div'), countEl = doc.createElement('span');
  const asked = [], opened = [];
  let saves = [], busy = true, fail = '';
  const view = createSavesView({ doc, listEl, countEl, getSession: () => ({ id: 'chat' }), isBusy: () => busy,
    takePicture: () => 'pic', onLoad: id => opened.push(id), request: async (url, { method = 'GET', body } = {}) => {
      if (method === 'GET') return { saves };
      asked.push([method, url, body && JSON.parse(body)]);
      if (fail) throw new Error(fail);
      saves = method === 'POST' ? [{ id: 3, character_name: '栞', title: '雨天', last_line: '走吧。', picture: 'pic', message_count: 2,
        saved_at: '2026-12-24 06:00:00' }, ...saves] : [];
    } });
  const contents = selector => listEl.querySelectorAll(selector).map(el => el.textContent);
  const press = async text => {
    listEl.querySelectorAll('button').find(b => b.textContent === text).click();
    await microtasks();
    await microtasks();
  };
  await view.show('');
  await press('存下现在这一刻');
  assert.deepEqual([contents('.adv-log-empty'), asked], [['角色还在回答，等说完再存。'], []]);
  busy = false;
  await press('存下现在这一刻');
  assert.deepEqual(asked.splice(0), [['POST', '/api/saves', { session_id: 'chat', picture: 'pic' }]]);
  assert.deepEqual([contents('button'), contents('.adv-log-primary'), countEl.textContent],
    [['存下现在这一刻', '读档', '删除'], ['走吧。'], '共 1 个']);
  await press('读档');
  assert.deepEqual(opened, [3]);
  await press('删除');
  assert.deepEqual(asked, []);
  fail = '断网';
  await press('再点一次删除');
  assert.deepEqual([contents('.adv-log-primary'), contents('.adv-log-empty')], [['走吧。'], ['没有删掉：断网']]);
  await view.show('没有的');
  assert.equal(countEl.textContent, '匹配 0 / 1');
  view.hide();
});
