import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import {
  EMPTY_MEMORY_MESSAGE,
  createMemorySettingsController,
  resolveMemoryLayer,
} from '../frontend/src/controllers/memory_settings.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

const settle = () => new Promise(resolve => setImmediate(resolve));
const okJson = (data, status = 200) => ({ ok: status < 400, status, json: async () => data });
const html = fs.readFileSync(new URL('../frontend/index.html', import.meta.url), 'utf8');
const memories = (...rows) => ({ character_id: 2, character_name: '芳乃', memories: rows });

function setup(t, fetchImpl) {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const saved = { document: globalThis.document, fetch: globalThis.fetch };
  globalThis.document = fakeDocument();
  globalThis.fetch = fetchImpl;
  const dom = {};
  for (const id of ['gMemoryTitle', 'gMemoryNote', 'gMemoryError', 'gMemoryList']) {
    assert.match(html, new RegExp(`id="${id}"`));
    dom[id] = document.createElement('div');
  }
  const toasts = [];
  const ctl = createMemorySettingsController(dom, {
    getActiveSession: () => ({ id: 's1', settings: { voiceProfileId: 2 } }),
    showToast: msg => toasts.push(msg),
  });
  t.after(() => { ctl.dispose(); Object.assign(globalThis, saved); });
  const rows = () => dom.gMemoryList.querySelectorAll('.memory-item');
  const pills = () => dom.gMemoryList.querySelectorAll('.memory-layer-pill');
  const groups = () => dom.gMemoryList.querySelectorAll('.memory-layer-group');
  const button = () => dom.gMemoryList.querySelector('.memory-del');
  return { dom, ctl, toasts, rows, pills, groups, button };
}

test('the memory tab lists what the chat character remembers, or how memories are made', async t => {
  const urls = [];
  let data = memories(
    { id: 1, category: 'nickname', fact_value: '小路' },
    { id: 2, category: 'preference', fact_value: '红茶' },
    { id: 3, category: 'taboo', fact_value: '香菜' },
  );
  const { dom, ctl, rows, pills, groups } = setup(t, async url => { urls.push(url); return okJson(data); });
  ctl.onTabChange('memory');
  await settle();
  assert.deepEqual(urls, ['/api/characters/memories?session_id=s1&character_id=2']);
  assert.equal(dom.gMemoryTitle.textContent, '芳乃记住的事');
  assert.match(dom.gMemoryNote.textContent, /芳乃在所有对话里记住的关于你的事。删掉一条后，之后的回复不会再用到它。/);
  assert.deepEqual(rows().map(r => r.children[0].children.map(c => c.textContent).join('')),
    ['称呼：小路', '喜欢：红茶', '讨厌：香菜']);
  assert.deepEqual(pills().map(p => p.textContent), ['全部 (3)', '玩家档案 (3)']);
  assert.deepEqual(groups().map(g => g.querySelector('.memory-layer-title').textContent), ['玩家档案']);

  data = memories();
  ctl.onTabChange('memory');
  await settle();
  assert.equal(rows().length, 0);
  assert.equal(pills().length, 0);
  assert.equal(dom.gMemoryList.querySelector('.memory-empty').textContent, EMPTY_MEMORY_MESSAGE);
  assert.match(EMPTY_MEMORY_MESSAGE, /经历/);
  assert.match(EMPTY_MEMORY_MESSAGE, /开心难过/);
});

test('5-layer memories render grouped with Chinese labels, legacy fallback, and interactive layer filter pills', async t => {
  const data = memories(
    { id: 1, category: 'nickname', fact_value: '昂晴', layer: 'profile' },
    { id: 2, category: 'dislike', fact_value: '苦瓜' }, // legacy record omitting `layer`
    { id: 3, category: 'fact', fact_value: '住在东京', layer: 'profile' },
    { id: 4, category: 'relationship', fact_value: '咖啡馆搭档', layer: 'relationship' },
    { id: 5, category: 'event', fact_value: '一起去过海边' }, // legacy `event` omits `layer` -> shared_event
    { id: 6, category: 'shared_event', fact_value: '一起看过烟花', layer: 'shared_event' },
    { id: 7, category: 'promise', fact_value: '周末一起吃甜品', layer: 'promise' },
    { id: 8, category: 'emotional', fact_value: '提到离别会让你难过', layer: 'emotional' },
  );
  const { dom, ctl, rows, pills, groups } = setup(t, async () => okJson(data));
  ctl.onTabChange('memory');
  await settle();

  // Filter pills show 全部 + all 5 layers in canonical order with accurate counts
  assert.deepEqual(
    pills().map(p => [p.dataset.layer, p.textContent, p.getAttribute('aria-pressed')]),
    [
      ['all', '全部 (8)', 'true'],
      ['profile', '玩家档案 (3)', 'false'],
      ['relationship', '角色关系 (1)', 'false'],
      ['shared_event', '共同经历 (2)', 'false'],
      ['promise', '未完成约定 (1)', 'false'],
      ['emotional', '情绪记忆 (1)', 'false'],
    ],
  );
  assert.deepEqual(
    groups().map(g => g.querySelector('.memory-layer-title').textContent),
    ['玩家档案', '角色关系', '共同经历', '未完成约定', '情绪记忆'],
  );
  assert.deepEqual(
    rows().map(r => r.children[0].children.map(c => c.textContent).join('')),
    [
      '称呼：昂晴',
      '讨厌：苦瓜',
      '事实：住在东京',
      '关系：咖啡馆搭档',
      '经历：一起去过海边',
      '经历：一起看过烟花',
      '约定：周末一起吃甜品',
      '情绪：提到离别会让你难过',
    ],
  );

  // Filter to 共同经历
  pills().find(p => p.dataset.layer === 'shared_event').click();
  assert.equal(pills().find(p => p.dataset.layer === 'shared_event').getAttribute('aria-pressed'), 'true');
  assert.equal(pills().find(p => p.dataset.layer === 'all').getAttribute('aria-pressed'), 'false');
  assert.deepEqual(groups().map(g => g.dataset.layer), ['shared_event']);
  assert.deepEqual(rows().map(r => r.dataset.id), ['5', '6']);

  // Filter to 情绪记忆
  pills().find(p => p.dataset.layer === 'emotional').click();
  assert.deepEqual(rows().map(r => r.dataset.id), ['8']);
  assert.equal(dom.gMemoryList.querySelector('.memory-layer-filters').getAttribute('role'), 'group');

  // Switch back to 全部
  pills().find(p => p.dataset.layer === 'all').click();
  assert.equal(rows().length, 8);
});

test('resolveMemoryLayer falls back cleanly for legacy records and fact_key prefixes', () => {
  assert.equal(resolveMemoryLayer({ category: 'shared_event' }), 'shared_event');
  assert.equal(resolveMemoryLayer({ category: 'event' }), 'shared_event');
  assert.equal(resolveMemoryLayer({ category: 'emotional' }), 'emotional');
  assert.equal(resolveMemoryLayer({ category: 'relationship' }), 'relationship');
  assert.equal(resolveMemoryLayer({ category: 'promise' }), 'promise');
  assert.equal(resolveMemoryLayer({ category: 'dislike' }), 'profile');
  assert.equal(resolveMemoryLayer({ category: 'custom', fact_key: 'emotional_rain' }), 'emotional');
  assert.equal(resolveMemoryLayer({ category: 'custom', fact_key: 'event_park' }), 'shared_event');
  assert.equal(resolveMemoryLayer({ category: 'custom', fact_key: 'promise_tea' }), 'promise');
  assert.equal(resolveMemoryLayer({ category: 'unknown' }), 'profile');
  assert.equal(resolveMemoryLayer({ category: 'nickname', layer: 'invalid_layer' }), 'profile');
});

test('deleting the last item in a filtered layer updates counts and returns cleanly to 全部', async t => {
  const deletes = [];
  const { ctl, toasts, rows, pills, button } = setup(t, async (url, options = {}) => {
    if (options.method !== 'DELETE') {
      return okJson(memories(
        { id: 10, category: 'nickname', fact_value: '小路', layer: 'profile' },
        { id: 12, category: 'emotional', fact_value: '下雨会难过', layer: 'emotional' },
      ));
    }
    deletes.push(url);
    return okJson({ status: 'deleted' });
  });
  ctl.onTabChange('memory');
  await settle();

  // Only present layers appear in filter bar
  assert.deepEqual(pills().map(p => p.dataset.layer), ['all', 'profile', 'emotional']);

  // Switch to emotional filter and delete its only item
  pills().find(p => p.dataset.layer === 'emotional').click();
  assert.deepEqual(rows().map(r => r.dataset.id), ['12']);

  // Switching pill while delete confirm is armed resets confirmation cleanly
  button().click();
  assert.equal(button().textContent, '确认删除');
  pills().find(p => p.dataset.layer === 'all').click();
  assert.equal(button().textContent, '删除');

  // Re-filter emotional and confirm delete
  pills().find(p => p.dataset.layer === 'emotional').click();
  button().click();
  button().click();
  await settle();

  assert.deepEqual(deletes, ['/api/characters/2/memories/12?session_id=s1']);
  assert.deepEqual(toasts, ['已删除这条记忆']);
  // Emotional pill disappears, filter falls back to 全部, remaining profile item stays visible
  assert.deepEqual(pills().map(p => [p.dataset.layer, p.textContent, p.getAttribute('aria-pressed')]), [
    ['all', '全部 (1)', 'true'],
    ['profile', '玩家档案 (1)', 'false'],
  ]);
  assert.deepEqual(rows().map(r => r.dataset.id), ['10']);
});

test('deleting a memory takes a second click within 5 s; a failed delete keeps the row', async t => {
  const deletes = [];
  let deleteStatus = 200;
  const { dom, ctl, toasts, rows, button } = setup(t, async (url, options = {}) => {
    if (options.method !== 'DELETE') {
      return okJson(memories({ id: 10, category: 'nickname', fact_value: '小路' }, { id: 11, category: 'preference', fact_value: '红茶' }));
    }
    deletes.push(url);
    return deleteStatus === 200 ? okJson({ status: 'deleted' }) : okJson({ detail: '数据库忙，请稍后重试' }, deleteStatus);
  });
  ctl.onTabChange('memory');
  await settle();

  button().click();
  assert.equal(button().textContent, '确认删除');
  t.mock.timers.tick(5000);
  assert.equal(button().textContent, '删除');
  assert.equal(deletes.length, 0);

  button().click();
  button().click();
  await settle();
  assert.deepEqual(deletes, ['/api/characters/2/memories/10?session_id=s1']);
  assert.deepEqual(rows().map(r => r.dataset.id), ['11']);
  assert.deepEqual(toasts, ['已删除这条记忆']);

  deleteStatus = 500;
  button().click();
  button().click();
  await settle();
  assert.deepEqual(rows().map(r => r.dataset.id), ['11']);
  assert.equal(button().textContent, '删除');
  assert.equal(dom.gMemoryError.textContent, '数据库忙，请稍后重试');
});

test('leaving the tab drops a read that answers late', async t => {
  let answerLate;
  let aborted = false;
  let reads = 0;
  const { dom, ctl } = setup(t, async (url, options = {}) => {
    reads += 1;
    if (reads > 1) return okJson({ character_id: 3, character_name: '夏目', memories: [] });
    options.signal?.addEventListener('abort', () => { aborted = true; });
    return new Promise(resolve => { answerLate = resolve; });
  });
  ctl.onTabChange('memory');
  await settle();
  ctl.onTabChange('dashboard');
  await settle();
  assert.equal(aborted, true);
  ctl.onTabChange('memory');
  await settle();
  answerLate(okJson(memories({ id: 10, category: 'nickname', fact_value: '旧数据' })));
  await settle();
  assert.equal(dom.gMemoryTitle.textContent, '夏目记住的事');
  assert.equal(dom.gMemoryList.querySelectorAll('.memory-item').length, 0);
});

test('a memory a finished reply already removed leaves the list instead of failing every delete', async t => {
  // 「其实我喜欢香菜」: when that reply is kept, the server drops 讨厌：香菜 the open list still shows.
  let rows = [{ id: 20, category: 'taboo', fact_value: '香菜' }, { id: 21, category: 'preference', fact_value: '红茶' }];
  const deletes = [];
  const { dom, ctl, toasts, rows: shown, button } = setup(t, async (url, options = {}) => {
    if (options.method === 'DELETE') {
      deletes.push(url);
      return okJson({ detail: '这条记忆不存在或已被删除' }, 404);
    }
    return okJson(memories(...rows));
  });
  ctl.onTabChange('memory');
  await settle();
  assert.deepEqual(shown().map(r => r.dataset.id), ['20', '21']);

  rows = [{ id: 22, category: 'preference', fact_value: '香菜' }, { id: 21, category: 'preference', fact_value: '红茶' }];
  button().click();
  button().click();
  await settle();
  await settle();
  assert.deepEqual(deletes, ['/api/characters/2/memories/20?session_id=s1']);
  assert.deepEqual(shown().map(r => r.dataset.id), ['22', '21']);
  assert.equal(dom.gMemoryError.textContent, '');
  assert.deepEqual(toasts, ['这条记忆已经不在了，已刷新列表']);
});
