// 角色行为配置: editing rules, eggs and story events, trying events out, exporting with unsaved edits.
import assert from 'node:assert/strict';
import test from 'node:test';
import { createBehaviorSettings } from '../frontend/src/controllers/behavior_settings.js';
import { showToast } from '../frontend/src/ui.js';
import {
  attr, click, deferred, enter, fire, packResponse, page, reply, settle, shows, textOf, tick,
} from './helpers/session_panel.mjs';

const LOAD = 'GET /api/characters/7/behavior';
const SAVE = 'PUT /api/characters/7/behavior';
const RESET = 'DELETE /api/characters/7/behavior';
const TRY = 'POST /api/characters/7/behavior/story-preview';
const EXPORT = 'GET /api/characters/7/export?include_weights=false';
const CHECK = 'GET /api/characters/7/check?include_weights=false';

const event = (id, title, more = {}) => ({
  id, title, min_level: 1, keywords: [], scene: null, prompt_hint: '提示', once: true, ...more,
});
const config = (more = {}) => ({
  version: '1.0', inherit_default_compliments: true, base_turn_points: 1, max_turn_points: 10, min_turn_points: -10,
  positive_keywords: [{ id: null, keywords: ['红茶'], delta: 3, reason: 'taste', check_teasing: true }],
  negative_keywords: [{ id: 'neg_1', keywords: ['香菜'], delta: -3 }],
  easter_eggs: [{ id: '', title: '茶会', triggers: ['红茶'], chinese: '香。', japanese: '香り。', emotion: 'smirk',
    min_level: 2, bonus_delta: 2, reaction_hint: '轻笑' }],
  lore: [{ keywords: ['花店'], content: '花店在三楼。' }],
  openings: [{ title: '雨天', text: '下雨了。' }],
  relationship_stages: [{ min_score: 0, title: '初识' }], milestones: [{ id: 'ms_1', level: 2 }],
  story_events: [event('rain', '雨夜', { max_level: 3, scene: 'cafe/rain', choices: ['点红茶', '看雨'] }),
    event('', '观星', { min_level: 2, keywords: ['星星'], once: false })],
  ...more,
});

async function editor(t, saved = config()) {
  const h = page(t);
  const info = { character_name: '澄川 栞', source: 'pack', writable: true };
  h.routes.otherwise = (body) => h.answerWith(body ?? saved);
  const details = h.make('details', 'details');
  const body = details.appendChild(h.doc.createElement('div'));
  const ctl = createBehaviorSettings({ detailsEl: details, bodyEl: body, getCharacterId: () => h.id, showToast });
  t.after(() => ctl.dispose());
  Object.assign(h, {
    ctl, body, id: 7, answerWith: (draft, more) => ({ ...info, ...more, config: draft }),
    find: (name, value, root = body) => attr(root, `data-${name}`, value),
    button: (name, root) => h.find('behavior-action', name, root),
    click: (name, root) => click(h.button(name, root)),
    field: (name) => h.find('behavior-field', name),
    type: (name, value) => enter(h.field(name), value, 'input'),
    cards: (kind = 'event') => body.querySelectorAll(`[data-behavior-rule="${kind}"]`),
    rule: (card, name) => h.find('rule-field', name, card),
    fill: (card, values) => Object.entries(values).forEach(([key, value]) => enter(h.rule(card, key), value, 'input')),
    error: () => textOf(h.find('behavior-error', 'true')),
    report: () => textOf(h.find('pack-check-result', 'true') ?? {}),
    preview: async () => {
      await click(h.find('story-preview-action', 'run'));
      return textOf(h.find('story-preview-error', 'true'));
    },
    toggle: (open) => { details.open = open; return fire(details, 'toggle'); },
  });
  await h.toggle(true);
  return h;
}

test('edits to rules, eggs and events are saved in their order, and what the form does not show is kept', async (t) => {
  const h = await editor(t);
  shows(h.body, '栞 角色包自定义 高级 继承默认夸奖 每轮基础好感 单轮好感上限 单轮好感下限 喜好关键词 1.条 添加规则 规则.#1 删除 关键词 '
    + '好感加成 触发原因 彩蛋回复 1.条 添加彩蛋 egg_1 删除 彩蛋标题 触发词 中文台词 日语台词 情绪 smirk 最低好感 额外好感加成 剧情事件 2.条 '
    + '添加事件 按从上到下 rain 上移 下移 删除 事件标题 事件.ID 最低好感 最高好感 触发关键词 限定场景 导演提示 玩家选项 仅触发一次 event_2 '
    + '试一试 好感等级 当前场景 玩家说的话 已触发过 雨夜 试触发 保存 恢复默认 导出 检查 导出角色包 导入 轻量包');
  tick(h.field('inherit_default_compliments'), false);
  h.type('base_turn_points', '2');
  h.type('max_turn_points', '15');
  h.type('max_turn_points', 'abc');
  h.type('min_turn_points', '-4');
  for (const kind of ['positive', 'egg', 'lore', 'lore', 'opening', 'opening', 'event']) await h.click(`add-${kind}`);
  h.fill(h.cards('lore').find((card) => !h.rule(card, 'content').value), { keywords: '年糕、猫', content: '年糕是橘猫。' });
  h.fill(h.cards('opening')[1], { text: ' 灯塔下，「你来啦」。 ' });
  h.fill(h.cards('positive')[1], { keywords: '可丽饼、冰淇淋, 可丽饼；', delta: '5', reason: ' sweet ' });
  const [oldEgg, egg] = h.cards('egg');
  h.fill(egg, { title: '秘密', triggers: '灯塔', chinese: '记得。', japanese: '覚えてる。', min_level: '3', bonus_delta: '4' });
  enter(h.rule(egg, 'emotion'), 'shy');
  const chosen = h.rule(oldEgg, 'emotion').children.filter((option) => option.selected);
  assert.deepEqual(chosen.map((option) => option.value), ['smirk'], 'an emotion outside the list stays selected');
  const [first, second, third] = h.cards();
  assert.deepEqual([first, second, third].map((card) => h.rule(card, 'once').checked), [true, false, true]);
  h.fill(first, { max_level: '', choices: '' });
  h.fill(third, { title: ' 谈心 ', keywords: '下雨，雨伞', scene: ' cafe/rain ', prompt_hint: '放柔', choices: '回家、留下' });
  tick(h.rule(third, 'once'), false);
  await h.click('save');
  const before = config();
  const saved = {
    ...before, inherit_default_compliments: false, base_turn_points: 2, max_turn_points: 15, min_turn_points: -4,
    positive_keywords: [before.positive_keywords[0],
      { id: 'rule_1', keywords: ['可丽饼', '冰淇淋'], delta: 5, reason: 'sweet' }],
    easter_eggs: [{ ...before.easter_eggs[0], id: 'egg_2' }, { id: 'egg_1', title: '秘密', triggers: ['灯塔'],
      chinese: '记得。', japanese: '覚えてる。', emotion: 'shy', min_level: 3, bonus_delta: 4 }],
    lore: [{ keywords: ['年糕', '猫'], content: '年糕是橘猫。' }, ...before.lore],
    openings: [...before.openings, { title: '', text: '灯塔下，「你来啦」。' }],
    story_events: [event('rain', '雨夜', { scene: 'cafe/rain' }), { ...before.story_events[1], id: 'event_2' },
      event('event_1', '谈心', { keywords: ['下雨', '雨伞'], scene: 'cafe/rain', prompt_hint: '放柔',
        choices: ['回家', '留下'], once: false })],
  };
  assert.deepEqual(h.sent(SAVE)[0], saved, 'a rule without an ID gets one that no other rule uses');
  assert.deepEqual([h.toast().msg, h.toast().kind], ['已保存角色行为配置到角色包', 'success']);

  const disabled = (card) => ['move-event-up', 'move-event-down'].map((name) => h.button(name, card).disabled);
  assert.deepEqual(h.cards().map(disabled), [[true, false], [false, false], [false, true]]);
  const titles = () => h.cards().map((card) => h.rule(card, 'title').value.trim());
  await h.click('move-event-up', h.cards()[2]);
  assert.deepEqual(titles(), ['雨夜', '谈心', '观星']);
  await h.click('move-event-down', h.cards()[0]);
  assert.deepEqual(titles(), ['谈心', '雨夜', '观星']);
  await h.click('save');
  assert.deepEqual(h.sent(SAVE)[1].story_events.map(({ id }) => id), ['event_1', 'rain', 'event_2']);
  h.fill(h.cards('lore')[0], { keywords: '' });
  await h.click('save');
  assert.match(h.error(), /设定资料第 1 条还没有关键词/);
  assert.equal(h.sent(SAVE).length, 2);
  h.fill(h.cards('lore')[0], { keywords: '年糕' });
  h.fill(h.cards('opening')[0], { text: '' });
  await h.click('save');
  assert.match(h.error(), /第 1 个开场还没有内容/);
  assert.equal(h.sent(SAVE).length, 2);
  for (const kind of ['positive', 'egg', 'lore', 'opening', 'event']) {
    while (h.cards(kind).length) await h.click(`remove-${kind}`);
  }
  assert.match(textOf(h.body), /暂无自定义喜好关键词规则.*暂无彩蛋回复配置.*暂无剧情事件配置/s);
});

test('an event the server would refuse is marked on its card and not saved', async (t) => {
  const h = await editor(t);
  const summary = () => h.body.querySelector('[data-story-validation-summary]');
  const [first, second] = h.cards();
  h.fill(second, { id: 'rain2' });
  for (const [name, value, message, card = first] of [
    ['title', '  ', /标题不能为空/], ['title', '长'.repeat(101), /100/], ['prompt_hint', '', /导演提示不能为空/],
    ['prompt_hint', '长'.repeat(301), /300/], ['id', 'rain2', /重复/, second], ['id', 'x'.repeat(65), /64/],
    ['min_level', '6', /最低好感等级须为/], ['min_level', '4', /不能高于/], ['max_level', '9', /最高好感等级须/],
    ['keywords', Array.from({ length: 33 }, (_, i) => i).join(','), /32/], ['keywords', '词'.repeat(65), /单个关键词/],
    ['scene', 'a'.repeat(129), /128/], ['choices', '只有一个', /不能只有 1 项/], ['choices', '一、二、三、四、五', /最多 4 项/],
    ['choices', `${'长'.repeat(81)}、短`, /80/],
  ]) {
    const input = h.rule(first, name);
    const before = input.value;
    enter(input, value, 'input');
    assert.match(textOf(h.find('story-card-errors', 'true', card)), message);
    assert.equal(card.getAttribute('data-story-invalid'), 'true');
    assert.match(textOf(summary()), /还剩 1 处要改/);
    enter(input, before, 'input');
    assert.equal(summary().hidden, true);
  }
  h.fill(first, { title: '' });
  await h.click('save');
  assert.match(h.error(), /剧情事件「rain」：事件标题不能为空/);
  assert.equal(h.doc.activeElement, first);
  h.fill(first, { title: '雨' });
  assert.deepEqual([h.error(), h.sent(SAVE).length], ['', 0]);
});

test('JSON mode keeps edits both ways and refuses what cannot be read or saved', async (t) => {
  const h = await editor(t);
  h.fill(h.cards()[0], { max_level: '' });
  await h.click('toggle-mode');
  const edited = JSON.parse(h.field('raw_json').value);
  assert.equal('max_level' in edited.story_events[0], false);
  edited.story_events[0].scene = ` ${'x'.repeat(128)} `;
  for (const [text, message] of [['[]', /根节点必须是对象/], [JSON.stringify(edited), /128/], ['{bad', /JSON 格式错误/]]) {
    h.type('raw_json', text);
    await h.click('save');
    assert.match(h.error(), message);
  }
  await h.click('toggle-mode');
  assert.equal(h.field('raw_json').value, '{bad', 'the form is not opened over text it cannot read');
  edited.story_events[0].scene = 'x'.repeat(128);
  edited.base_turn_points = 4;
  h.type('raw_json', JSON.stringify(edited));
  h.routes[SAVE] = () => reply(422, { detail: [{ loc: ['body', 'easter_eggs', 0, 'title'], msg: '太长' }] });
  await h.click('save');
  assert.equal(h.error(), '配置校验失败：easter_eggs.0.title: 太长');
  await h.click('toggle-mode');
  assert.equal(h.field('base_turn_points').value, '4');
  delete h.routes[SAVE];
  await h.click('save');
  assert.deepEqual(h.sent(SAVE).map((sent) => sent.base_turn_points), [4, 4]);
});

test('trying an event out sends the draft and what already happened, and explains each answer', async (t) => {
  const h = await editor(t, { positive_keywords: [{ keywords: ['茶'] }], easter_eggs: [{ title: '蛋' }],
    story_events: [event('', '甲'), event('', '乙'), { id: 'event_1', title: '丙', prompt_hint: '提示' }] });
  const checks = [['triggered', '已触发'], ['once_seen', '已触发过'], ['level_low', '好感不足'], ['new_reason', undefined]];
  h.routes[TRY] = () => ({
    triggered: { id: 'event_2', title: '乙', prompt_hint: '递茶', choices: ['喝', '不喝'] },
    checks: checks.map(([reason]) => ({ id: reason, title: `事件 ${reason}`, reason, message: '说明' })),
  });
  for (const [name, value] of [['level', '3'], ['message', '星星好多'], ['scene', ' cafe/rain ']]) {
    enter(h.find('story-preview-field', name), value, 'input');
  }
  tick(h.find('story-preview-seen', 'event_2'));
  tick(h.find('story-preview-seen', 'event_1'));
  await h.click('move-event-down', h.cards()[0]);
  await h.preview();
  const [{ config: draft, ...asked }] = h.sent(TRY);
  assert.deepEqual(draft, {
    version: '1.0', inherit_default_compliments: true, base_turn_points: 1, max_turn_points: 10, min_turn_points: -10,
    positive_keywords: [{ id: null, keywords: ['茶'], delta: 3, reason: 'character_preference' }],
    easter_eggs: [{ id: 'egg_1', title: '蛋', triggers: [], chinese: '', japanese: '', emotion: null, min_level: 1,
      bonus_delta: 0 }],
    lore: [], openings: [],
    story_events: [event('event_2', '乙'), event('event_3', '甲'), event('event_1', '丙')],
  }, 'what a short file leaves out gets its default');
  assert.deepEqual(asked, { level: 3, message: '星星好多', scene: 'cafe/rain', seen_event_ids: ['event_3', 'event_1'] });
  const result = () => textOf(h.body.querySelector('[data-story-preview-result]'));
  assert.match(result(), /会触发：乙（event_2）.*递茶.*喝、不喝/s);
  const rows = h.body.querySelector('[data-story-preview-checks]').querySelectorAll('li');
  assert.deepEqual(rows.map(textOf), checks.map(([reason, label]) => (
    [`事件 ${reason}`, label, '说明'].filter(Boolean).join('\n'))));
  h.routes[TRY] = () => ({ triggered: null });
  await h.preview();
  assert.match(result(), /本次不会触发任何剧情事件/);
  h.routes[TRY] = () => reply(422, { detail: '行为配置校验失败' });
  assert.deepEqual([await h.preview(), result()], ['行为配置校验失败', '']);
  await h.click('add-event');
  assert.match(await h.preview(), /事件标题不能为空/);
});

test('恢复默认 needs a second press within five seconds', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const h = await editor(t);
  h.routes[RESET] = () => h.answerWith(config({ base_turn_points: 5 }), { source: 'builtin_natsume' });
  await h.click('reset');
  assert.equal(h.button('reset').textContent, '确认恢复默认');
  t.mock.timers.tick(5000);
  assert.equal(h.button('reset').textContent, '恢复默认');
  await h.click('reset');
  assert.equal(h.sent(RESET).length, 0);
  await h.click('reset');
  assert.equal(h.find('behavior-source', 'builtin_natsume').textContent, '内置预设');
  assert.deepEqual([h.field('base_turn_points').value, h.toast().msg], ['5', '已恢复默认行为配置']);
  h.routes[RESET] = () => { throw new TypeError('Failed to fetch'); };
  await h.click('reset');
  await h.click('reset');
  assert.match(h.error(), /无法连接本机服务/);
});

test('nothing is read while the section is closed; a failure, a broken file and a read-only pack say so', async (t) => {
  const h = await editor(t);
  await h.toggle(false);
  h.ctl.onTabChange('memory');
  h.ctl.refreshIfOpen();
  await h.ctl.refresh();
  assert.equal(h.calls.length, 1);
  for (const [status, message] of [[404, /暂不|不支持|当前版本/], [500, /磁盘读取失败/]]) {
    h.routes[LOAD] = () => reply(status, { detail: '磁盘读取失败' });
    await h.toggle(true);
    assert.match(textOf(h.body), message);
  }
  h.routes[LOAD] = () => h.answerWith(config(), { writable: false, validation_warning: '第 3 行解析失败' });
  await h.click('retry');
  shows(h.body, '校验异常，已回退默认行为 第.3.行解析失败 只读模式（自定义音色） 无法保存或重置');
  for (const name of ['save', 'reset', 'add-positive', 'add-egg', 'add-event', 'remove-event', 'import']) {
    assert.equal(h.button(name).disabled, true);
  }
  const fields = [h.field('base_turn_points'), h.find('story-preview-action', 'run')];
  assert.deepEqual(fields.map((el) => el.disabled), [true, false], 'events can still be tried out');
  h.routes[LOAD] = () => h.answerWith(config(), { writable: false, is_builtin: true });
  await h.ctl.refresh();
  assert.match(textOf(h.body), /内置角色仅可查看默认行为/);
  assert.deepEqual([h.button('check-pack').hidden, h.button('export-pack').hidden], [true, true]);
  h.id = null;
  h.ctl.refreshIfOpen();
  assert.deepEqual([h.cards().length, h.calls.length], [0, 5]);
});

test('changing character drops the slow answer of the one before; unsaved edits survive leaving the tab', async (t) => {
  const h = await editor(t);
  h.ctl.onTabChange('memory');
  await settle(3);
  h.type('base_turn_points', '6');
  h.ctl.onTabChange('models');
  h.ctl.onTabChange('memory');
  await h.ctl.refresh();
  const slow = deferred();
  h.routes[SAVE] = () => slow.promise;
  h.routes['GET /api/characters/8/behavior'] = () => slow.promise;
  h.routes['GET /api/characters/9/behavior'] = () => h.answerWith(config({ base_turn_points: 3 }));
  const names = ['save', 'reset', 'toggle-mode', 'export', 'import', 'check-pack', 'export-pack', 'add-event'];
  const locked = () => names.filter((name) => h.button(name).disabled);
  await h.click('save');
  assert.deepEqual([locked(), h.button('save').textContent], [names, '处理中…']);
  h.ctl.onTabChange('models');
  assert.deepEqual([locked(), h.field('base_turn_points').value], [[], '6']);
  assert.equal(h.sent(LOAD).length, 2);
  for (h.id = 8; h.id < 10; h.id += 1) h.ctl.refreshIfOpen();
  await slow.resolve(h.answerWith(config({ base_turn_points: 9 })));
  assert.equal(h.field('base_turn_points').value, '3');
});

test('the draft goes out as a JSON file and comes back as an unsaved draft', async (t) => {
  const h = await editor(t);
  h.type('base_turn_points', '8');
  await h.click('export');
  const [[name, file]] = h.downloads;
  assert.equal(name, '澄川_栞-behavior.json');
  const text = await file.text();
  assert.equal(JSON.parse(text).base_turn_points, 8);
  const load = async (content) => {
    h.field('import_file').files = [new Blob([content])];
    await fire(h.field('import_file'));
  };
  for (const [content, message] of [['{bad', /JSON 格式无效/], ['[1]', /必须是对象/], ['x'.repeat(513 * 1024), /512 KiB/]]) {
    await load(content);
    assert.match(h.toast().msg, message);
    assert.equal(h.field('base_turn_points').value, '8');
  }
  await load(text.replace('"base_turn_points": 8', '"base_turn_points": 5'));
  assert.match(h.toast().msg, /保存至角色包/);
  h.ctl.onTabChange('memory');
  assert.deepEqual([h.calls.length, h.field('base_turn_points').value], [1, '5']);
});

test('exporting the pack with unsaved edits asks whether to save them first', async (t) => {
  const h = await editor(t);
  h.routes[EXPORT] = () => packResponse();
  tick(h.field('export_light_pack'));
  await h.click('check-pack');
  assert.match(h.report(), /没有发现问题/);
  await h.click('export-pack');
  assert.equal(h.sent(EXPORT).length, 1, 'without edits there is nothing to ask');
  h.type('base_turn_points', '3');
  const choices = () => h.find('behavior-prompt', 'export-pack')?.querySelectorAll('button').map((b) => b.textContent);
  await h.click('export-pack');
  assert.deepEqual(choices(), ['保存并导出', '导出上次保存版本', '取消']);
  await h.click('export-pack-cancel');
  assert.deepEqual([choices(), h.sent(EXPORT).length], [undefined, 1]);
  await h.click('export-pack');
  await h.click('export-pack-saved');
  assert.deepEqual([h.sent(SAVE).length, h.sent(EXPORT).length], [0, 2]);
  assert.match(h.report(), /有未保存的修改，没有包含在导出里/);
  assert.equal(h.field('base_turn_points').value, '3');
  await h.click('export-pack');
  await h.click('export-pack-save');
  assert.deepEqual(h.calls.slice(-3).map(({ call }) => call), [SAVE, CHECK, EXPORT]);
  assert.equal(h.sent(SAVE)[0].base_turn_points, 3);
});
