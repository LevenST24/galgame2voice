import assert from 'node:assert/strict';
import test from 'node:test';
import { createDiaryView, dayLabel } from '../frontend/src/adv/diary.js';
import { fakeDocument, microtasks } from './helpers/adv_dom.mjs';
import { createLineFavoritesStore } from '../frontend/src/adv/line_favorites.js';
import { memoryStorage, openLog } from './helpers/adv_log_app.mjs';

function server(entries = [], lastDay = '2026-12-23') {
  const s = { entries, stale: false, fail: null, asked: [], hold: null };
  s.request = async (url, options = {}) => {
    const method = options.method || 'GET';
    s.asked.push(`${method} ${url}`);
    if (method === 'GET') {
      const written = s.entries.some(e => e.day === lastDay);
      return { character_name: '栞', voice_profile_id: 3, entries: [...s.entries], today: '2026-12-23',
        last_day: lastDay, writable_day: lastDay && (!written || s.stale) ? lastDay : null };
    }
    await s.hold;
    if (s.fail) throw new Error(s.fail);
    const day = method === 'DELETE' ? url.split('/').at(-1) : lastDay;
    s.entries = s.entries.filter(e => e.day !== day);
    if (method === 'POST') s.entries.unshift({ day, text: '新写的一篇' });
    return {};
  };
  return s;
}

function open(s, more = {}) {
  const doc = fakeDocument(), listEl = doc.createElement('div'), countEl = doc.createElement('span');
  const view = createDiaryView({ doc, listEl, countEl, request: s.request,
    getSession: () => ({ id: 'chat', settings: { voiceProfileId: 3 } }), ...more });
  const contents = selector => listEl.querySelectorAll(selector).map(el => el.textContent);
  return { view, listEl, countEl, buttons: () => contents('button'), texts: () => contents('.adv-log-primary'),
    empty: () => contents('.adv-log-empty'),
    async press(text) {
      listEl.querySelectorAll('button').find(b => b.textContent === text).onclick({ stopPropagation() {} });
      await microtasks();
    } };
}

test('the character writes about today; the entry can be written again or deleted after a second click', async () => {
  const s = server([{ day: '2026-12-21', text: '旧的一篇' }]), h = open(s);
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
  assert.deepEqual(s.asked, []);
  await h.press('再点一次，换掉这篇');
  assert.equal(s.asked[0], 'POST /api/diary');
  await h.press('删除');
  await h.press('再点一次删除');
  assert.deepEqual([h.texts(), h.buttons()], [['旧的一篇'], ['请栞写今天的日记', '删除']]);
  h.view.hide();
});

test('the page says what can be written, what went wrong and what a search found', async () => {
  const s = server(), h = open(s);
  await h.view.show('');
  assert.deepEqual(h.empty(), ['栞还没有写过日记。写好的会一直留在这里']);
  s.fail = '模型写得太久了，稍后再试一次。';
  await h.press('请栞写今天的日记');
  assert.deepEqual([h.empty(), h.buttons()], [[s.fail], ['请栞写今天的日记']]);
  const never = open(server([], null));
  await never.view.show('');
  assert.deepEqual([never.buttons(), never.empty()], [[], ['和栞聊过天以后，可以请栞写一篇当天的日记']]);
  const later = server([{ day: '2026-12-23', text: '一起看了雪' }, { day: '2025-01-02', text: '下雨了' }]), found = open(later);
  later.stale = true;
  await found.view.show('');
  assert.equal(found.buttons()[0], '后来又聊了，重写');
  await found.view.show('雪');
  assert.deepEqual([found.texts(), found.countEl.textContent], [['一起看了雪'], '匹配 1 / 2']);
  await found.view.show('没有的');
  assert.deepEqual(found.empty(), ['日记里没有找到']);
  assert.deepEqual(['2026-12-05', '2025-01-02'].map(day => dayLabel(day, '2026-12-23')), ['12月5日', '2025年1月2日']);
});

test('the pictures of the day stand under the entry, and one that is gone leaves no gap', async () => {
  const h = open(server([{ day: '2026-12-23', text: '海', pictures: ['a.jpg', 'b.jpg'] }, { day: '2026-12-05', text: '旧' }]));
  await h.view.show('');
  const images = () => h.listEl.querySelectorAll('img').map(image => image.src);
  assert.deepEqual(images(), ['/audio/pictures/a.jpg', '/audio/pictures/b.jpg']);
  h.listEl.querySelector('img').onerror();
  assert.deepEqual(images(), ['/audio/pictures/b.jpg']);
});

test('the character reads an entry aloud, making the next sentence while one is heard', async () => {
  const s = server([{ day: '2026-12-23', text: '两句话', written_at: 'x' }]), voiced = [], heard = [];
  let ended, broken = true;
  const request = async (url, options) => {
    if (url.endsWith('/reading')) return { lines: [{ emotion: 'shy', ja: '一つ目。' }, { emotion: 'happy', ja: '二つ目。' }] };
    if (!url.startsWith('/api/voice')) return s.request(url, options);
    if (broken) throw new Error('语音引擎没有启动');
    const body = JSON.parse(options.body);
    voiced.push([body.text, body.emotion, body.voice_profile_id, body.session_id]);
    return { audio: { chunks: [{ audio_url: `/audio/${body.line_index}.wav` }] } };
  };
  const state = { replaySequence: 0 };
  const stop = () => {
    state.replaySequence += 1;
    ended?.('stopped');
  };
  const playLine = (_index, chunks) => {
    heard.push(chunks[0].audio_url);
    return new Promise(resolve => { ended = resolve; });
  };
  const h = open(s, { request, replay: { state, stop, audio: { playLine } }, voiceEnabled: () => true });
  await h.view.show('');
  await h.press('念给我听');
  await microtasks();
  assert.deepEqual([h.empty(), h.buttons()[0]], [['没有念成：语音引擎没有启动'], '念给我听']);
  broken = false;
  await h.press('念给我听');
  await microtasks();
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

test('日记 is a page of 记录, and the offline demo has none', async t => {
  const s = server([{ day: '2026-12-23', text: '今天的事' }]), chat = { id: 'chat', messages: [] };
  const h = openLog(t, chat, { diary: { request: s.request } });
  const texts = () => h.all('.adv-log-primary').map(el => el.textContent);
  for (const [tab, shown] of [['diary', ['今天的事']], ['all', []], ['diary', ['今天的事']]]) {
    h.tab(tab);
    await microtasks();
    assert.deepEqual(texts(), shown);
  }
  const demo = openLog(t, chat, { favoritesStore: createLineFavoritesStore(memoryStorage()) });
  assert.equal(demo.all('[data-log-filter="diary"]').length, 0);
});
