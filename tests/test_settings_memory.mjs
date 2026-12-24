// 设置中心 → 记忆: what the character remembers, and how close the two are.
import assert from 'node:assert/strict';
import test from 'node:test';
import { EMPTY_MEMORY_MESSAGE, resolveMemoryLayer } from '../frontend/src/controllers/memory_settings.js';
import { flush, offline, refuse, reply, settingsPage } from './helpers/settings_page.mjs';

const LIST = 'GET /api/characters/memories';
const RELATION = 'GET /api/characters/relationship';
const one = (method, id) => `${method} /api/characters/2/memories/${id}`;
const GONE = () => refuse('这条记忆不存在或已被删除', 404);
const NAME = { id: 1, category: 'nickname', fact_value: '小路' };
const TEA = { id: 2, category: 'preference', fact_value: '红茶' };
const PROMISE = { id: 3, category: 'promise', fact_value: '周末吃甜品', layer: 'promise', fulfilled: false };
const relation = (extra = {}) => ({
  character_id: 2, levels: ['初识', '熟络', '亲近', '信赖', '挚爱'],
  affection: { level: 3, stage_name: '亲近', next_level_score: 60, progress_percent: 50 },
  milestones: [{ level: 1, title: '初识', unlocked: true }, { level: 4, title: '信赖', unlocked: false }],
  promises: { active: 1, fulfilled: 1 }, ...extra,
});

async function memoryPage(t, rows, relationship = null) {
  const data = { rows, relationship };
  const p = await settingsPage(t, { tab: 'memory',
    callbacks: { getActiveSession: () => ({ id: 's 1', settings: { voiceProfileId: 2 } }) },
    before: server => {
      server.on[LIST] = () => ({ character_id: 2, character_name: '芳乃', memories: data.rows.map(row => ({ ...row })) });
      server.on[RELATION] = () => (data.relationship ? data.relationship : refuse('Not Found', 404));
    } });
  const press = async selector => { all(selector)[0].click(); await flush(); };
  const all = selector => p.dom.gMemoryList.querySelectorAll(selector);
  return { ...p, data, all, one: selector => all(selector)[0],
    error: () => p.dom.gMemoryError.textContent,
    rows: () => all('.memory-item').map(row => row.children[0].children.map(el => el.textContent).join('')),
    press, remove: async () => { await press('.memory-del'); await press('.memory-del'); } };
}

test('memories are grouped, labelled and can be filtered', async t => {
  const { dom, ...p } = await memoryPage(t, [PROMISE, NAME, { ...PROMISE, id: 6, fulfilled: true },
    { id: 4, category: 'taboo', fact_value: '香菜' }, { id: 5, category: 'event', fact_value: '去过海边' },
    { id: 7, category: 'x', fact_value: '怕黑', layer: 'emotional' }]);
  assert.equal(dom.gMemoryTitle.textContent, '芳乃记住的事');
  assert.match(dom.gMemoryNote.textContent, /^这些是芳乃在所有对话里记住的关于你的事/);
  assert.deepEqual(p.rows(), ['称呼：小路', '讨厌：香菜', '经历：去过海边', '约定：周末吃甜品', '约定：周末吃甜品已完成', '记忆：怕黑']);
  assert.deepEqual(p.all('.memory-layer-heading').map(el => el.children.map(part => part.textContent).join()),
    ['玩家档案,2 条', '共同经历,1 条', '未完成约定,2 条', '情绪记忆,1 条']);
  const pressed = el => (el.classList.contains('is-active') ? '*' : '');
  const pills = () => p.all('.memory-layer-pill').map(el => el.textContent + pressed(el));
  assert.deepEqual(pills(), ['全部 (6)*', '玩家档案 (2)', '共同经历 (1)', '未完成约定 (2)', '情绪记忆 (1)']);
  p.all('.memory-layer-pill')[4].click();
  assert.deepEqual(p.rows(), ['记忆：怕黑']);
  // Deleting the last one of a filtered group goes back to all.
  await p.remove();
  assert.deepEqual(pills(), ['全部 (5)*', '玩家档案 (2)', '共同经历 (1)', '未完成约定 (2)']);
  p.all('.memory-layer-pill')[1].click();
  await p.open(null);
  assert.equal(pills()[0], '全部 (6)*', 'a new visit starts with all of them');
});

test('records from older versions still land in a sensible group', () => {
  for (const [item, layer] of [
    [{ layer: ' Relationship ' }, 'relationship'], [{ layer: 'unknown', category: 'mood' }, 'emotional'],
    [{ category: 'todo' }, 'promise'], [{ category: 'custom', fact_key: 'event_park' }, 'shared_event'],
    [{ fact_key: 'promise_tea' }, 'promise'], [{ category: 'custom' }, 'profile'], [null, 'profile'],
  ]) assert.equal(resolveMemoryLayer(item), layer, JSON.stringify(item));
});

test('an empty list explains how memories are made, a failed read says why', async t => {
  const { dom, server, ...p } = await memoryPage(t, [], relation());
  assert.ok(p.one('.rel-card'));
  assert.equal(p.one('.memory-empty').textContent, EMPTY_MEMORY_MESSAGE);
  const answer = server.hold(LIST);
  await p.open();
  assert.deepEqual([p.one('.memory-empty').textContent, dom.gMemoryTitle.textContent],
    ['正在读取记忆…', '当前角色记住的事']);
  assert.ok(server.calls.some(call => call.url === '/api/characters/memories?session_id=s+1&character_id=2'));
  await answer(refuse('数据库忙，请稍后重试', 503));
  assert.deepEqual([p.error(), dom.gMemoryError.classList.contains('hidden'), p.one('.memory-empty')],
    ['数据库忙，请稍后重试', false, undefined]);
});

test('a memory is deleted only by a second click within 5 seconds', async t => {
  const { server, ...p } = await memoryPage(t, [NAME, TEA, PROMISE], relation());
  const label = () => p.one('.memory-del').textContent;
  await p.press('.memory-del');
  assert.equal(label(), '确认删除');
  await p.tick(5000);
  assert.equal(label(), '删除');
  await p.press('.memory-del');
  p.all('.memory-del')[1].click();
  assert.equal(label(), '删除', 'asking for another row takes the first question back');
  assert.equal(server.calls.some(call => call.key.startsWith('DELETE')), false);
  await p.remove();
  assert.equal(server.calls.at(-1).url, '/api/characters/2/memories/1?session_id=s%201');
  assert.deepEqual([p.rows(), p.toasts()], [['喜欢：红茶', '约定：周末吃甜品'], ['success: 已删除这条记忆']]);

  const answer = server.hold(one('DELETE', 2));
  await p.remove();
  assert.deepEqual([label(), p.one('.memory-del').disabled], ['删除中…', true]);
  await answer(refuse('数据库忙，请稍后重试', 500));
  assert.deepEqual([p.rows().length, label(), p.error()], [2, '删除', '数据库忙，请稍后重试']);
  // A finished reply already removed the row: the list is read again instead of failing forever.
  server.on[one('DELETE', 2)] = GONE;
  p.data.rows = [PROMISE];
  await p.remove();
  assert.deepEqual([p.rows(), p.error()], [['约定：周末吃甜品'], '']);
  assert.equal(p.toasts().at(-1), 'info: 这条记忆已经不在了，已刷新列表');
  await p.remove();
  assert.equal(p.all('.rel-stat')[1].textContent, '约定 0 待完成 / 1 已完成');
});

test('a memory can be corrected in place', async t => {
  const { server, ...p } = await memoryPage(t, [NAME]);
  const PATCH = one('PATCH', 1);
  const input = () => p.one('.memory-edit-input');
  server.on[PATCH] = body => ({ ...NAME, ...body, layer: 'profile', fulfilled: false });
  const key = (name, extra) => input().dispatchEvent({ type: 'keydown', key: name, ...extra });
  for (const leave of [() => p.press('.memory-edit-cancel'), () => key('Escape'),
    () => { input().value = ' 小路 '; return p.press('.memory-edit-save'); }]) {
    await p.press('.memory-edit');
    assert.deepEqual([input().value, p.doc.activeElement], ['小路', input()]);
    input().value = '';
    await p.press('.memory-edit-save');
    input().value = '临时';
    await leave();
    assert.deepEqual([input(), p.rows(), p.error()], [undefined, ['称呼：小路'], '']);
  }
  await p.press('.memory-edit');
  for (const [value, message] of [['  ', /不能为空/], ['长'.repeat(201), /最多 200 字/]]) {
    input().value = value;
    await p.press('.memory-edit-save');
    assert.match(p.error(), message);
  }
  assert.equal(server.sent(PATCH).length, 0);
  input().value = ' 阿路 ';
  key('Enter', { isComposing: true });
  key('Enter', { keyCode: 229 });
  const answer = server.hold(PATCH);
  key('Enter');
  await p.press('.memory-edit-save');
  const form = () => [input().disabled, p.one('.memory-edit-cancel').disabled, p.one('.memory-edit-save').textContent];
  assert.deepEqual(form(), [true, true, '保存中…']);
  await answer();
  assert.deepEqual(server.sent(PATCH), [{ fact_value: '阿路' }]);
  assert.deepEqual([p.rows(), p.error(), p.toasts()], [['称呼：阿路'], '', ['success: 已更新这条记忆']]);

  server.on[PATCH] = () => refuse('记忆内容无效', 422);
  await p.press('.memory-edit');
  input().value = '新';
  await p.press('.memory-edit-save');
  assert.deepEqual([p.error(), input().value, ...form()], ['记忆内容无效', '新', false, false, '保存']);
  server.on[PATCH] = GONE;
  p.data.rows = [TEA];
  await p.press('.memory-edit-save');
  assert.deepEqual(p.rows(), ['喜欢：红茶']);
});

test('the player can write a memory down', async t => {
  const { server, ...p } = await memoryPage(t, [], relation());
  const POST = 'POST /api/characters/2/memories';
  const input = () => p.one('.memory-add-input');
  await p.press('.memory-add');
  assert.equal(server.sent(POST).length, 0, 'nothing written, nothing sent');
  input().value = ' 周末去看海 ';
  p.one('.memory-add-kind').value = 'promise';
  server.on[POST] = () => refuse('数据库忙，请稍后重试', 500);
  await p.press('.memory-add');
  assert.deepEqual([p.error(), input().value, input().disabled], ['数据库忙，请稍后重试', ' 周末去看海 ', false]);
  const added = { ...PROMISE, id: 9, fact_value: '周末去看海' };
  server.on[POST] = () => ({ ...added });
  input().dispatchEvent({ type: 'keydown', key: 'Enter', isComposing: true });
  for (const _twice of [1, 2]) {
    input().value = '周末去看海';
    input().dispatchEvent({ type: 'keydown', key: 'Enter' });
    await flush();
    assert.deepEqual([p.rows(), input().value, p.error()], [['约定：周末去看海'], '', '']);
    assert.equal(p.all('.rel-stat')[1].textContent, '约定 2 待完成 / 1 已完成');
  }
  assert.deepEqual(server.sent(POST).at(-1), { category: 'promise', fact_value: '周末去看海' });
  assert.equal(server.sent(POST).length, 3);
  assert.equal(p.doc.activeElement, input(), 'ready for the next one');
});

test('a promise can be marked done and undone, and the counts follow', async t => {
  const { server, ...p } = await memoryPage(t, [NAME, PROMISE], relation());
  const PATCH = one('PATCH', 3);
  server.on[PATCH] = body => ({ ...PROMISE, ...body });
  const state = () => [p.one('.memory-promise-toggle').textContent, p.all('.rel-stat')[1].textContent];
  assert.equal(p.all('.memory-promise-toggle').length, 1);
  await p.press('.memory-promise-toggle');
  assert.deepEqual(state(), ['已完成', '约定 0 待完成 / 2 已完成']);
  await p.press('.memory-promise-toggle');
  assert.deepEqual(state(), ['标记完成', '约定 1 待完成 / 1 已完成']);
  assert.deepEqual(server.sent(PATCH), [{ fulfilled: true }, { fulfilled: false }]);
  assert.deepEqual(p.toasts(), ['success: 已标记约定完成', 'success: 已恢复为未完成约定']);
  const answer = server.hold(PATCH);
  await p.press('.memory-promise-toggle');
  assert.equal(state()[0], '更新中…');
  await answer(refuse('更新失败', 500));
  assert.deepEqual([p.error(), p.one('.memory-promise-toggle').disabled, state()[0]], ['更新失败', false, '标记完成']);
  server.on[PATCH] = GONE;
  p.data.rows = [NAME];
  await p.press('.memory-promise-toggle');
  assert.deepEqual([p.rows(), p.toasts().at(-1)], [['称呼：小路'], 'info: 这条记忆已经不在了，已刷新列表']);
  p.data.rows = [{ ...PROMISE, fulfilled: true }];
  await p.open();
  await p.remove();
  assert.equal(p.all('.rel-stat')[1].textContent, '约定 1 待完成 / 0 已完成');
});

test('the card shows how close the two are, and the player can choose the level', async t => {
  const { server, ...p } = await memoryPage(t, [NAME], relation());
  const text = selector => p.all(selector).map(el => el.textContent);
  assert.deepEqual([text('.rel-lv'), text('.rel-name'), text('.rel-pct'), p.one('.rel-fill').style.width],
    [['Lv.3'], ['亲近'], ['50%'], '50%']);
  assert.deepEqual(text('.rel-stat'), ['里程碑 1/2', '约定 1 待完成 / 1 已完成']);
  assert.deepEqual([text('.rel-mile'), text('.is-on')], [['Lv.1 初识', 'Lv.4 信赖'], ['Lv.1 初识']]);
  const PUT = 'PUT /api/characters/2/relationship';
  const picker = () => p.one('.rel-level');
  assert.deepEqual([picker().value, picker().children.at(-1).textContent], ['3', 'Lv.5 挚爱']);
  const pick = async level => { picker().value = level; picker().dispatchEvent({ type: 'change' }); await flush(); };
  const affection = { level: 5, stage_name: '挚爱', next_level_score: null, progress_percent: 140 };
  server.on[PUT] = () => relation({ affection });
  await pick('5');
  assert.deepEqual(server.sent(PUT), [{ level: 5 }]);
  assert.deepEqual([text('.rel-lv'), text('.rel-pct'), picker().value], [['Lv.5'], ['100% · 已满级'], '5']);
  assert.match(p.toasts()[0], /你们现在是「挚爱」了/);
  server.on[PUT] = () => refuse('数据库正忙', 503);
  await pick('1');
  assert.deepEqual([picker().value, picker().disabled, p.error()], ['5', false, '数据库正忙']);
  // A chat without a character has no card.
  p.data.relationship = { affection: null };
  await p.open();
  assert.deepEqual([p.one('.rel-card'), p.rows().length], [undefined, 1]);
});

test('leaving the page cancels reads and changes, and late answers are ignored', async t => {
  const { dom, server, ...p } = await memoryPage(t, [NAME, PROMISE], relation());
  for (const [key, start] of [
    [LIST, () => p.goTo('memory')], [one('DELETE', 1), () => p.remove()],
    [one('PATCH', 3), () => p.press('.memory-promise-toggle')], ['PUT /api/characters/2/relationship',
      () => p.one('.rel-level').dispatchEvent({ type: 'change' })],
    [one('PATCH', 1), async () => {
      await p.press('.memory-edit');
      p.one('.memory-edit-input').value = '新';
      await p.press('.memory-edit-save');
    }],
  ]) {
    for (const late of [offline(), null]) {
      const answer = server.hold(key);
      await start();
      const { signal } = server.calls.findLast(call => call.key === key);
      await p.goTo('update');
      if (key === LIST) assert.equal(signal.aborted, true);
      await p.goTo('memory');
      const shown = p.rows();
      await answer(late);
      assert.deepEqual([p.rows(), p.error(), p.toasts()], [shown, '', []], key);
    }
  }
});
