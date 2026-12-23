import test from 'node:test';
import assert from 'node:assert/strict';
import { createDiaryView, dayLabel } from '../frontend/src/adv/diary.js';
import { createBacklog } from '../frontend/src/adv/backlog.js';
import { createLineFavoritesStore } from '../frontend/src/adv/line_favorites.js';
import { fakeDocument, microtasks } from './helpers/adv_dom.mjs';

const settle = async () => { for (let i = 0; i < 12; i += 1) await Promise.resolve(); };
const memory = () => { const m = new Map(); return { getItem: k => m.get(k) ?? null, setItem: (k, v) => m.set(k, v) }; };

function server(entries = [], lastDay = '2026-12-23') {
  const s = { entries, lastDay, stale: false, fail: null, asked: [], hold: null };
  s.request = async (url, options = {}) => {
    const method = options.method || 'GET';
    s.asked.push(`${method} ${url.split('?')[0]}`);
    if (method === 'GET') {
      s.query = new URLSearchParams(url.split('?')[1]);
      const written = s.entries.some(e => e.day === s.lastDay);
      return { character_name: '栞', voice_profile_id: 3, entries: [...s.entries], today: '2026-12-23', last_day: s.lastDay,
        writable_day: s.lastDay && (!written || s.stale) ? s.lastDay : null };
    }
    if (s.hold) await s.hold;
    if (s.fail) throw new Error(s.fail);
    const day = method === 'DELETE' ? url.split('/').at(-1) : s.lastDay;
    s.entries = s.entries.filter(e => e.day !== day);
    if (method === 'POST') { s.type = options.headers?.['Content-Type']; s.body = JSON.parse(options.body); s.entries.unshift({ day, text: '新写的一篇' }); }
    return {};
  };
  return s;
}

function open(s, more = {}) {
  const doc = fakeDocument(), listEl = doc.createElement('div'), countEl = doc.createElement('span');
  const view = createDiaryView({ doc, listEl, countEl, request: s.request,
    getSession: () => ({ id: 'chat', settings: { voiceProfileId: 3 } }), ...more });
  const buttons = () => listEl.querySelectorAll('button').map(b => b.textContent);
  const press = async text => { listEl.querySelectorAll('button').find(b => b.textContent === text).onclick({ stopPropagation() {} }); await settle(); };
  const texts = () => listEl.querySelectorAll('.adv-log-primary').map(el => el.textContent);
  return { view, listEl, countEl, buttons, press, texts, empty: () => listEl.querySelectorAll('.adv-log-empty').map(el => el.textContent) };
}

test('diary: days are named the way the player counts them', () => {
  assert.deepEqual(['2026-12-23', '2026-12-05', '2025-01-02'].map(day => dayLabel(day, '2026-12-23')), ['今天', '12月5日', '2025年1月2日']);
});

test('diary: the character writes about today, and the entry can be written again or deleted', async () => {
  const s = server([{ day: '2026-12-21', text: '旧的一篇' }]), h = open(s);
  await h.view.show('');
  assert.deepEqual([h.buttons(), h.texts(), h.countEl.textContent], [['请栞写今天的日记', '删除'], ['旧的一篇'], '共 1 篇']);
  assert.deepEqual([s.query.get('session_id'), s.query.get('voice_profile_id')], ['chat', '3']);
  let release;
  s.hold = new Promise(r => { release = r; });
  await h.press('请栞写今天的日记');
  assert.deepEqual(h.buttons(), ['栞正在写日记…']);
  assert.equal(h.listEl.querySelector('button').disabled, true);
  release(); await settle(); s.hold = null;
  assert.deepEqual([h.buttons(), h.texts()], [['重写', '删除', '删除'], ['新写的一篇', '旧的一篇']]);
  assert.deepEqual([s.body.session_id, s.type], ['chat', 'application/json']);

  s.asked = [];
  await h.press('重写');
  assert.deepEqual(s.asked, [], 'the first click only asks');
  await h.press('再点一次，换掉这篇');
  assert.deepEqual(s.asked, ['POST /api/diary', 'GET /api/diary']);
  await h.press('删除'); await h.press('再点一次删除');
  assert.deepEqual([h.texts(), h.buttons()], [['旧的一篇'], ['请栞写今天的日记', '删除']]);
  h.view.hide();
});

test('diary: chatting on after the entry is said on its button', async () => {
  const s = server([{ day: '2026-12-23', text: '早上写的' }]), h = open(s);
  s.stale = true;
  await h.view.show('');
  assert.deepEqual(h.buttons(), ['后来又聊了，重写', '删除']);
});

test('diary: a failure is shown and the button is there to try again', async () => {
  const s = server(), h = open(s);
  await h.view.show('');
  assert.deepEqual(h.empty(), ['栞还没有写过日记。写好的会一直留在这里']);
  s.fail = '模型写得太久了，稍后再试一次。';
  await h.press('请栞写今天的日记');
  assert.deepEqual([h.empty(), h.buttons()], [[s.fail], ['请栞写今天的日记']]);
  const none = open(server([], null));
  await none.view.show('');
  assert.deepEqual([none.buttons(), none.empty()], [[], ['和栞聊过天以后，可以请栞写一篇当天的日记']]);
});

test('diary: the character reads an entry aloud, making the next sentence while one is heard', async () => {
  const s = server([{ day: '2026-12-23', text: '两句话', written_at: 'x' }, { day: '2026-12-22', text: '昨天' }]);
  const plain = s.request, voiced = [], heard = [];
  let ended, failOn = null;
  const request = async (url, options) => {
    if (url.endsWith('/reading')) { s.asked.push(url); return { lines: [{ emotion: 'shy', ja: '一つ目。' }, { emotion: 'happy', ja: '二つ目。' }] }; }
    if (!url.startsWith('/api/voice')) return plain(url, options);
    const body = JSON.parse(options.body);
    voiced.push(body);
    if (failOn === body.text) throw new Error('语音引擎没有启动');
    return { audio: { chunks: [{ audio_url: `/audio/${body.line_index}.wav` }] } };
  };
  const state = { replaySequence: 0 };
  const replay = { state, stop: () => { state.replaySequence += 1; ended?.('stopped'); },
    audio: { playLine: (_i, chunks) => { heard.push(chunks[0].audio_url); return new Promise(r => { ended = r; }); } } };
  const h = open(s, { request, replay, voiceEnabled: () => true });
  await h.view.show('');
  assert.deepEqual(h.buttons(), ['念给我听', '重写', '删除', '念给我听', '删除']);
  await h.press('念给我听'); await settle();
  assert.deepEqual([h.buttons()[0], heard, voiced.map(v => [v.text, v.emotion, v.voice_profile_id, v.session_id, v.message_id])],
    ['停下', ['/audio/0.wav'], [['一つ目。', 'shy', 3, 'chat', undefined], ['二つ目。', 'happy', 3, 'chat', undefined]]]);
  ended('ended'); await settle();
  assert.deepEqual(heard, ['/audio/0.wav', '/audio/1.wav']);
  ended('ended'); await settle();
  assert.equal(h.buttons()[0], '念给我听');

  await h.press('念给我听'); await settle();
  assert.equal(voiced.length, 2, 'heard again without making the voice again');
  await h.press('停下'); await settle();
  assert.deepEqual([h.buttons()[0], heard.length, h.empty()], ['念给我听', 3, []]);

  await h.press('念给我听'); await settle();
  h.view.hide(); await settle();
  assert.equal(heard.length, 4, 'leaving the page stops it');

  const other = open(server([{ day: '2026-12-23', text: '话' }]), { request, replay, voiceEnabled: () => true });
  await other.view.show('');
  failOn = '一つ目。';
  await other.press('念给我听'); await settle();
  assert.deepEqual([other.empty(), other.buttons()[0]], [['没有念成：语音引擎没有启动'], '念给我听']);
  failOn = null;
  await other.press('念给我听'); await settle();
  assert.equal(other.buttons()[0], '停下', 'a voice that failed is made again');
});

test('diary: the pictures of the day stand under the entry, and one that is gone leaves no gap', async () => {
  const s = server([{ day: '2026-12-23', text: '海', pictures: ['a.jpg', 'b.jpg'] }, { day: '2026-12-05', text: '旧', pictures: [] }]);
  const h = open(s);
  await h.view.show('');
  const images = () => h.listEl.querySelectorAll('img');
  assert.deepEqual(images().map(image => image.src), ['/audio/pictures/a.jpg', '/audio/pictures/b.jpg']);
  images()[0].onerror();
  assert.deepEqual(images().map(image => image.dataset.picture), ['b.jpg']);
  assert.equal(h.listEl.querySelectorAll('.adv-diary-pictures').length, 1);
});

test('diary: search looks through the entries', async () => {
  const s = server([{ day: '2026-12-23', text: '一起看了雪' }, { day: '2026-12-21', text: '下雨了' }]), h = open(s);
  await h.view.show('');
  await h.view.show('雪');
  assert.deepEqual([h.texts(), h.countEl.textContent], [['一起看了雪'], '匹配 1 / 2']);
  await h.view.show('没有的');
  assert.deepEqual(h.empty(), ['日记里没有找到']);
  assert.equal(s.asked.length, 1);
});

test('diary: an entry that arrives after leaving does not take over the list', async () => {
  const s = server(), h = open(s);
  await h.view.show('');
  let release;
  s.hold = new Promise(r => { release = r; });
  await h.press('请栞写今天的日记');
  h.view.hide();
  h.listEl.replaceChildren();
  release(); await settle();
  assert.deepEqual(h.texts(), []);
  await h.view.show('');
  assert.deepEqual(h.texts(), ['新写的一篇']);
});

test('LOG: 日记 opens beside 已收藏, and the offline demo has none', async () => {
  const doc = fakeDocument(), root = doc.createElement('div');
  doc.body.appendChild(root);
  const s = server([{ day: '2026-12-23', text: '今天的事' }]);
  const store = createLineFavoritesStore(memory());
  const deps = { getSession: () => ({ id: 'chat', messages: [] }), getSettings: () => ({}), audio: { playLine() {}, stopLine() {} } };
  const log = createBacklog(root, { ...deps, diary: { request: s.request }, savedLines: { store, request: async () => ({ lines: [] }), storage: memory() } });
  const tab = async name => { log.element.querySelector(`[data-log-filter="${name}"]`).onclick({ stopPropagation() {} }); await settle(); };
  const texts = () => log.element.querySelectorAll('.adv-log-primary').map(el => el.textContent);
  await settle();
  await tab('diary');
  assert.deepEqual(texts(), ['今天的事']);
  assert.equal(log.element.querySelector('[data-log-filter="global"]').getAttribute('aria-pressed'), 'false');
  await tab('favorites');
  assert.deepEqual(texts(), []);
  await tab('diary');
  assert.deepEqual(texts(), ['今天的事']);
  await tab('all');
  assert.deepEqual(texts(), []);
  const demo = createBacklog(root, { ...deps, favoritesStore: store });
  assert.equal(demo.element.querySelector('[data-log-filter="diary"]'), null);
});
