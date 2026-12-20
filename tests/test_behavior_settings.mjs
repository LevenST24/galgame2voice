import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import {
  BEHAVIOR_SOURCE_META,
  MAX_BEHAVIOR_JSON_BYTES,
  UNBOUND_CHARACTER_HINT,
  UNSUPPORTED_BEHAVIOR_API_HINT,
  createBehaviorSettings,
  formatKeywordList,
  formatStoryEventChoices,
  nextUniqueId,
  parseKeywordList,
  parseStoryEventChoices,
  safeBehaviorFilename,
} from '../frontend/src/controllers/behavior_settings.js';
import { validateBehaviorDraft } from '../frontend/src/controllers/behavior_schema.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

const settle = () => new Promise((resolve) => setImmediate(resolve));
const html = fs.readFileSync(new URL('../frontend/index.html', import.meta.url), 'utf8');

function sampleConfig(overrides = {}) {
  return {
    version: '1.0',
    inherit_default_compliments: true,
    base_turn_points: 1,
    max_turn_points: 10,
    min_turn_points: -10,
    positive_keywords: [
      {
        id: 'pref_1',
        keywords: ['红茶', '抹茶'],
        delta: 3,
        reason: 'character_preference',
        check_teasing: true,
      },
    ],
    negative_keywords: [
      { id: 'neg_1', keywords: ['香菜'], delta: -3, reason: 'taboo' },
    ],
    easter_eggs: [
      {
        id: 'egg_existing',
        title: '午后茶会',
        triggers: ['红茶'],
        chinese: '今天的红茶真香。',
        japanese: '今日の紅茶はいい香りね。',
        emotion: 'gentle',
        min_level: 2,
        bonus_delta: 2,
        reaction_hint: '轻笑一下',
      },
    ],
    relationship_stages: [
      { min_score: 0, title: '初识', prompt_guidance: '礼貌克制' },
    ],
    custom_stages: [
      { min_score: 0, title: '保留自定义阶段' },
    ],
    milestones: [
      { id: 'ms_1', level: 2, title: '熟络', chinese: '谢谢你。', japanese: 'ありがとう。' },
    ],
    story_events: [
      {
        id: 'ev_existing',
        title: '海边散步',
        min_level: 2,
        max_level: 4,
        keywords: ['海边'],
        scene: 'cafe/beach',
        prompt_hint: '描写黄昏海风与轻声交谈',
        once: true,
      },
    ],
    ...overrides,
  };
}

function setup(t, { characterId = 7, characterName = '澄川 栞', requestImpl } = {}) {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const doc = fakeDocument();
  const prevDoc = globalThis.document;
  globalThis.document = doc;

  const detailsEl = doc.createElement('details');
  detailsEl.id = 'gBehaviorDetails';
  detailsEl.open = false;
  const bodyEl = doc.createElement('div');
  bodyEl.id = 'gBehaviorBody';
  detailsEl.appendChild(bodyEl);
  doc.body.appendChild(detailsEl);

  let currentId = characterId;
  let currentName = characterName;
  const requests = [];
  const toasts = [];

  const ctl = createBehaviorSettings({
    detailsEl,
    bodyEl,
    getCharacterId: () => currentId,
    getCharacterName: () => currentName,
    requestJson: async (url, options = {}) => {
      requests.push({ url, options });
      if (requestImpl) return requestImpl(url, options);
      return {
        character_id: currentId,
        character_name: currentName,
        source: 'default',
        has_pack_folder: true,
        writable: true,
        validation_warning: null,
        config: sampleConfig(),
      };
    },
    showToast: (msg, kind) => toasts.push({ msg, kind }),
  });

  t.after(() => {
    ctl.dispose();
    globalThis.document = prevDoc;
  });

  const openDetails = async () => {
    detailsEl.open = true;
    detailsEl.dispatchEvent({ type: 'toggle' });
    await settle();
  };
  const closeDetails = async () => {
    detailsEl.open = false;
    detailsEl.dispatchEvent({ type: 'toggle' });
    await settle();
  };

  return {
    doc,
    detailsEl,
    bodyEl,
    ctl,
    requests,
    toasts,
    openDetails,
    closeDetails,
    setCharacter: (id, name = '') => { currentId = id; currentName = name; },
  };
}

test('index.html embeds collapsible #gBehaviorDetails inside #gp-memory before #gOpenSessionSettings', () => {
  const start = html.indexOf('id="gp-memory"');
  const end = html.indexOf('id="gp-update"', start);
  assert.ok(start > 0 && end > start);
  const section = html.slice(start, end);
  const detailsIdx = section.indexOf('id="gBehaviorDetails"');
  const bodyIdx = section.indexOf('id="gBehaviorBody"');
  const openSessionIdx = section.indexOf('id="gOpenSessionSettings"');
  assert.ok(detailsIdx > 0 && bodyIdx > detailsIdx && openSessionIdx > bodyIdx);
  assert.match(section, /<details class="memory-panel" id="gBehaviorDetails">/);
  assert.match(section, /角色行为配置（关键词 · 彩蛋 · 剧情事件）/);
});

test('helpers parse Chinese/ASCII keywords and allocate smallest unique slug IDs', () => {
  assert.deepEqual(parseKeywordList(' 红茶、抹茶, 咖啡，红茶； 甜点 '), ['红茶', '抹茶', '咖啡', '甜点']);
  assert.equal(formatKeywordList(['红茶', '抹茶']), '红茶、抹茶');
  assert.equal(nextUniqueId([], 'rule'), 'rule_1');
  assert.equal(nextUniqueId([{ id: 'rule_1' }, { id: 'rule_3' }], 'rule'), 'rule_2');
  assert.equal(nextUniqueId([{ id: 'egg_1' }, { id: 'egg_2' }], 'egg'), 'egg_3');
  assert.equal(validateBehaviorDraft({ story_events: [{ title: '单选项', prompt_hint: '提示', choices: ['只有一项'] }] }).ok, false);
  assert.equal(validateBehaviorDraft({ story_events: [{ title: '双选项', prompt_hint: '提示', choices: ['A', 'B'] }] }).ok, true);
  assert.equal(validateBehaviorDraft({ story_events: [{ title: '无选项', prompt_hint: '提示', choices: [] }] }).ok, true);
});

test('lazy loads only when expanded, and handles unbound character and 404 gracefully', async (t) => {
  let mode = 'pack';
  const h = setup(t, {
    characterId: 5,
    characterName: '四季夏目',
    requestImpl: async () => {
      if (mode === '404') {
        const err = new Error('Not Found');
        err.status = 404;
        throw err;
      }
      return {
        character_id: 5,
        character_name: '四季夏目',
        source: mode,
        has_pack_folder: true,
        writable: true,
        validation_warning: mode === 'default' ? 'behavior.json 第 3 行解析失败' : null,
        config: sampleConfig(),
      };
    },
  });

  // Closed on init & onTabChange('memory') -> ZERO network calls
  h.ctl.onTabChange('memory');
  await settle();
  assert.equal(h.requests.length, 0);

  // Opening <details> triggers GET for source=pack
  await h.openDetails();
  assert.equal(h.requests.length, 1);
  assert.equal(h.requests[0].url, '/api/characters/5/behavior');
  assert.equal(h.bodyEl.querySelector('[data-behavior-source="pack"]').textContent, BEHAVIOR_SOURCE_META.pack.label);
  assert.equal(h.bodyEl.querySelector('[data-behavior-warning]'), null);

  // Switch to builtin_natsume
  mode = 'builtin_natsume';
  h.ctl.onTabChange('memory');
  await settle();
  assert.equal(h.bodyEl.querySelector('[data-behavior-source="builtin_natsume"]').textContent, '内置预设');

  // Switch to default with validation_warning
  mode = 'default';
  h.ctl.onTabChange('memory');
  await settle();
  assert.equal(h.bodyEl.querySelector('[data-behavior-source="default"]').textContent, '默认行为');
  assert.match(h.bodyEl.querySelector('[data-behavior-warning]').children[1].textContent, /第 3 行解析失败/);

  // 404 degrades cleanly without throwing or breaking panel
  mode = '404';
  h.ctl.onTabChange('memory');
  await settle();
  assert.equal(h.bodyEl.querySelector('.memory-empty').textContent, UNSUPPORTED_BEHAVIOR_API_HINT);

  // Unbound character renders hint and makes ZERO requests
  const beforeUnbound = h.requests.length;
  h.setCharacter(null, '');
  h.ctl.refreshIfOpen();
  await settle();
  assert.equal(h.requests.length, beforeUnbound);
  assert.equal(h.bodyEl.querySelector('.memory-empty').textContent, UNBOUND_CHARACTER_HINT);
});

test('guided form add/edit/delete saves via PUT while preserving untouched negative_keywords, relationship_stages, custom_stages, and milestones', async (t) => {
  const puts = [];
  const h = setup(t, {
    characterId: 12,
    characterName: '澄川 栞',
    requestImpl: async (url, options = {}) => {
      if (options.method === 'PUT') {
        const body = JSON.parse(options.body);
        puts.push({ url, body });
        return {
          character_id: 12,
          character_name: '澄川 栞',
          source: 'pack',
          has_pack_folder: true,
          writable: true,
          validation_warning: null,
          path: 'behavior.json',
          config: body,
        };
      }
      return {
        character_id: 12,
        character_name: '澄川 栞',
        source: 'default',
        has_pack_folder: true,
        writable: true,
        validation_warning: null,
        config: sampleConfig(),
      };
    },
  });

  await h.openDetails();

  // Edit basic affection settings
  const inheritCb = h.bodyEl.querySelector('[data-behavior-field="inherit_default_compliments"]');
  inheritCb.checked = false;
  inheritCb.dispatchEvent({ type: 'change' });
  const basePoints = h.bodyEl.querySelector('[data-behavior-field="base_turn_points"]');
  basePoints.value = '2';
  basePoints.dispatchEvent({ type: 'input' });

  // Add a positive keyword rule -> gets slug rule_1, fill keywords/delta/reason
  h.bodyEl.querySelector('[data-behavior-action="add-positive"]').click();
  const posCards = h.bodyEl.querySelectorAll('[data-behavior-rule="positive"]');
  assert.equal(posCards.length, 2);
  assert.equal(posCards[1].querySelector('.rel-lv').textContent, 'rule_1');
  const kwInput = posCards[1].querySelector('[data-rule-field="keywords"]');
  kwInput.value = '可丽饼、冰淇淋, 可丽饼';
  kwInput.dispatchEvent({ type: 'input' });
  const deltaInput = posCards[1].querySelector('[data-rule-field="delta"]');
  deltaInput.value = '5';
  deltaInput.dispatchEvent({ type: 'input' });

  // Add an easter egg -> gets slug egg_1
  h.bodyEl.querySelector('[data-behavior-action="add-egg"]').click();
  const eggCards = h.bodyEl.querySelectorAll('[data-behavior-rule="egg"]');
  assert.equal(eggCards.length, 2);
  assert.equal(eggCards[1].querySelector('.rel-lv').textContent, 'egg_1');
  const eggTitle = eggCards[1].querySelector('[data-rule-field="title"]');
  eggTitle.value = '海风秘密';
  eggTitle.dispatchEvent({ type: 'input' });
  const eggTriggers = eggCards[1].querySelector('[data-rule-field="triggers"]');
  eggTriggers.value = '灯塔、海风';
  eggTriggers.dispatchEvent({ type: 'input' });
  const eggZh = eggCards[1].querySelector('[data-rule-field="chinese"]');
  eggZh.value = '那座灯塔我一直记得。';
  eggZh.dispatchEvent({ type: 'input' });
  const eggJa = eggCards[1].querySelector('[data-rule-field="japanese"]');
  eggJa.value = 'あの灯台は今でも覚えているの。';
  eggJa.dispatchEvent({ type: 'input' });
  const eggEmo = eggCards[1].querySelector('[data-rule-field="emotion"]');
  eggEmo.value = 'shy';
  eggEmo.dispatchEvent({ type: 'change' });

  // Delete existing story event and add a fresh one -> gets slug event_1
  h.bodyEl.querySelector('[data-behavior-action="remove-event"]').click();
  assert.equal(h.bodyEl.querySelectorAll('[data-behavior-rule="event"]').length, 0);
  h.bodyEl.querySelector('[data-behavior-action="add-event"]').click();
  const evCards = h.bodyEl.querySelectorAll('[data-behavior-rule="event"]');
  assert.equal(evCards.length, 1);
  assert.equal(evCards[0].querySelector('.rel-lv').textContent, 'event_1');
  const evTitle = evCards[0].querySelector('[data-rule-field="title"]');
  evTitle.value = '雨夜谈心';
  evTitle.dispatchEvent({ type: 'input' });
  const evKw = evCards[0].querySelector('[data-rule-field="keywords"]');
  evKw.value = '下雨、雨伞';
  evKw.dispatchEvent({ type: 'input' });
  const evScene = evCards[0].querySelector('[data-rule-field="scene"]');
  evScene.value = 'cafe/rain';
  evScene.dispatchEvent({ type: 'input' });
  const evHint = evCards[0].querySelector('[data-rule-field="prompt_hint"]');
  evHint.value = '语气放柔，回忆第一次共同躲雨';
  evHint.dispatchEvent({ type: 'input' });

  // Save -> PUT sends clean payload preserving untouched sections & item extra fields
  h.bodyEl.querySelector('[data-behavior-action="save"]').click();
  await settle();

  assert.equal(puts.length, 1);
  assert.equal(puts[0].url, '/api/characters/12/behavior');
  const saved = puts[0].body;
  assert.equal(saved.version, '1.0');
  assert.equal(saved.inherit_default_compliments, false);
  assert.equal(saved.base_turn_points, 2);
  assert.deepEqual(saved.negative_keywords, sampleConfig().negative_keywords);
  assert.deepEqual(saved.relationship_stages, sampleConfig().relationship_stages);
  assert.deepEqual(saved.custom_stages, sampleConfig().custom_stages);
  assert.deepEqual(saved.milestones, sampleConfig().milestones);
  assert.equal(saved.positive_keywords[0].check_teasing, true, 'untouched item field preserved');
  assert.deepEqual(saved.positive_keywords[1], {
    id: 'rule_1',
    keywords: ['可丽饼', '冰淇淋'],
    delta: 5,
    reason: 'character_preference',
  });
  assert.equal(saved.easter_eggs[0].reaction_hint, '轻笑一下', 'untouched egg field preserved');
  assert.equal(saved.easter_eggs[1].id, 'egg_1');
  assert.equal(saved.easter_eggs[1].emotion, 'shy');
  assert.deepEqual(saved.story_events, [{
    id: 'event_1',
    title: '雨夜谈心',
    min_level: 1,
    keywords: ['下雨', '雨伞'],
    scene: 'cafe/rain',
    prompt_hint: '语气放柔，回忆第一次共同躲雨',
    once: true,
  }]);
  assert.equal(h.bodyEl.querySelector('[data-behavior-source="pack"]').textContent, '角色包自定义');
  assert.equal(h.toasts.at(-1).msg, '已保存角色行为配置到角色包');
});

test('JSON mode validates syntax before switching/saving and displays 422 backend validation errors', async (t) => {
  let putCalls = 0;
  let put422Mode = 'string';
  const h = setup(t, {
    characterId: 8,
    requestImpl: async (_url, options = {}) => {
      if (options.method === 'PUT') {
        putCalls += 1;
        if (put422Mode === 'string') {
          const err = new Error('配置校验失败');
          err.status = 422;
          err.data = { detail: 'positive_keywords.0.delta: 不能超过 20' };
          throw err;
        }
        if (put422Mode === 'array') {
          const err = new Error('配置不完整或数值超出范围');
          err.status = 422;
          err.data = {
            detail: [{ loc: ['body', 'positive_keywords', 0, 'delta'], msg: 'Input should be less than or equal to 20' }],
          };
          throw err;
        }
        return {
          character_id: 8,
          character_name: '澄川 栞',
          source: 'pack',
          has_pack_folder: true,
          writable: true,
          validation_warning: null,
          config: JSON.parse(options.body),
        };
      }
      return {
        character_id: 8,
        character_name: '澄川 栞',
        source: 'default',
        has_pack_folder: true,
        writable: true,
        validation_warning: null,
        config: sampleConfig(),
      };
    },
  });

  await h.openDetails();

  // Switch to JSON mode
  h.bodyEl.querySelector('[data-behavior-action="toggle-mode"]').click();
  const ta = h.bodyEl.querySelector('[data-behavior-field="raw_json"]');
  assert.ok(ta, 'raw JSON textarea rendered');

  // Invalid JSON blocks switching back and blocks PUT
  ta.value = '{broken json';
  ta.dispatchEvent({ type: 'input' });
  h.bodyEl.querySelector('[data-behavior-action="toggle-mode"]').click();
  assert.ok(h.bodyEl.querySelector('[data-behavior-field="raw_json"]'), 'stays in JSON mode on syntax error');
  assert.match(h.bodyEl.querySelector('[data-behavior-error]').textContent, /JSON 格式错误/);

  h.bodyEl.querySelector('[data-behavior-action="save"]').click();
  await settle();
  assert.equal(putCalls, 0, 'invalid JSON must never issue PUT');

  // Non-object root rejected cleanly
  ta.value = '[]';
  ta.dispatchEvent({ type: 'input' });
  h.bodyEl.querySelector('[data-behavior-action="save"]').click();
  await settle();
  assert.equal(putCalls, 0);
  assert.match(h.bodyEl.querySelector('[data-behavior-error]').textContent, /根节点必须是对象/);

  // Valid JSON triggers PUT and surfaces string 422 detail
  const edited = sampleConfig({ base_turn_points: 4 });
  ta.value = JSON.stringify(edited, null, 2);
  ta.dispatchEvent({ type: 'input' });
  h.bodyEl.querySelector('[data-behavior-action="save"]').click();
  await settle();
  assert.equal(putCalls, 1);
  assert.equal(h.bodyEl.querySelector('[data-behavior-error]').textContent, 'positive_keywords.0.delta: 不能超过 20');

  // Array-shaped FastAPI Pydantic 422 detail is also formatted cleanly
  put422Mode = 'array';
  h.bodyEl.querySelector('[data-behavior-action="save"]').click();
  await settle();
  assert.equal(putCalls, 2);
  assert.match(
    h.bodyEl.querySelector('[data-behavior-error]').textContent,
    /positive_keywords\.0\.delta: Input should be less than or equal to 20/,
  );

  // Switching back to guided mode preserves JSON edits
  h.bodyEl.querySelector('[data-behavior-action="toggle-mode"]').click();
  assert.equal(h.bodyEl.querySelector('[data-behavior-field="base_turn_points"]').value, '4');
});

test('DELETE reset uses inline two-step confirm (no window.confirm) and updates UI to fallback source', async (t) => {
  let confirmCalled = false;
  const prevConfirm = globalThis.confirm;
  globalThis.confirm = () => { confirmCalled = true; return true; };
  t.after(() => { globalThis.confirm = prevConfirm; });

  const deletes = [];
  const h = setup(t, {
    characterId: 3,
    characterName: '四季夏目',
    requestImpl: async (url, options = {}) => {
      if (options.method === 'DELETE') {
        deletes.push(url);
        return {
          character_id: 3,
          character_name: '四季夏目',
          removed: true,
          source: 'builtin_natsume',
          has_pack_folder: true,
          writable: true,
          validation_warning: null,
          config: sampleConfig({ base_turn_points: 1 }),
        };
      }
      return {
        character_id: 3,
        character_name: '四季夏目',
        source: 'pack',
        has_pack_folder: true,
        writable: true,
        validation_warning: null,
        config: sampleConfig({ base_turn_points: 5 }),
      };
    },
  });

  await h.openDetails();
  assert.equal(h.bodyEl.querySelector('[data-behavior-source="pack"]').textContent, '角色包自定义');

  // First click arms confirm, times out after 5 s without calling DELETE
  h.bodyEl.querySelector('[data-behavior-action="reset"]').click();
  assert.equal(confirmCalled, false);
  assert.equal(deletes.length, 0);
  assert.equal(h.bodyEl.querySelector('[data-behavior-action="reset"]').textContent, '确认恢复默认');
  t.mock.timers.tick(5000);
  assert.equal(h.bodyEl.querySelector('[data-behavior-action="reset"]').textContent, '恢复默认');

  // Two clicks within 5 s sends DELETE and updates source badge + config
  h.bodyEl.querySelector('[data-behavior-action="reset"]').click();
  h.bodyEl.querySelector('[data-behavior-action="reset"]').click();
  await settle();
  assert.equal(confirmCalled, false);
  assert.deepEqual(deletes, ['/api/characters/3/behavior']);
  assert.equal(h.bodyEl.querySelector('[data-behavior-source="builtin_natsume"]').textContent, '内置预设');
  assert.equal(h.bodyEl.querySelector('[data-behavior-field="base_turn_points"]').value, '1');
  assert.equal(h.toasts.at(-1).msg, '已恢复默认行为配置');
});

test('read-only custom voice shows read-only notice and disables save/reset/add controls', async (t) => {
  let mutations = 0;
  const h = setup(t, {
    characterId: 9,
    characterName: '自定义音色A',
    requestImpl: async (_url, options = {}) => {
      if (options.method === 'PUT' || options.method === 'DELETE') {
        mutations += 1;
      }
      return {
        character_id: 9,
        character_name: '自定义音色A',
        source: 'default',
        has_pack_folder: false,
        writable: false,
        validation_warning: null,
        config: sampleConfig(),
      };
    },
  });

  await h.openDetails();
  assert.ok(h.bodyEl.querySelector('[data-behavior-readonly]'), 'read-only notice rendered');
  const saveBtn = h.bodyEl.querySelector('[data-behavior-action="save"]');
  const resetBtn = h.bodyEl.querySelector('[data-behavior-action="reset"]');
  const addPosBtn = h.bodyEl.querySelector('[data-behavior-action="add-positive"]');
  assert.equal(saveBtn.disabled, true);
  assert.equal(resetBtn.disabled, true);
  assert.equal(addPosBtn.disabled, true);
  assert.equal(h.bodyEl.querySelector('[data-behavior-field="base_turn_points"]').disabled, true);

  saveBtn.click();
  resetBtn.click();
  addPosBtn.click();
  await settle();
  assert.equal(mutations, 0);
});

test('aborts stale requests when switching characters or closing, and dispose cleans up listeners', async (t) => {
  const resolvers = [];
  const abortedUrls = [];
  const h = setup(t, {
    characterId: 1,
    characterName: '角色一',
    requestImpl: (url, options = {}) => new Promise((resolve) => {
      options.signal?.addEventListener('abort', () => abortedUrls.push(url));
      resolvers.push({ url, resolve });
    }),
  });

  // Start slow load for character 1, then immediately switch to character 2
  h.detailsEl.open = true;
  h.detailsEl.dispatchEvent({ type: 'toggle' });
  await settle();
  assert.equal(resolvers.length, 1);

  h.setCharacter(2, '角色二');
  h.ctl.refreshIfOpen();
  await settle();
  assert.deepEqual(abortedUrls, ['/api/characters/1/behavior']);
  assert.equal(resolvers.length, 2);

  // Resolve char 2 first, then stale char 1 later -> char 1 must be discarded
  resolvers[1].resolve({
    character_id: 2,
    character_name: '角色二',
    source: 'pack',
    has_pack_folder: true,
    writable: true,
    validation_warning: null,
    config: sampleConfig({ base_turn_points: 7 }),
  });
  await settle();
  resolvers[0].resolve({
    character_id: 1,
    character_name: '角色一',
    source: 'default',
    has_pack_folder: true,
    writable: true,
    validation_warning: null,
    config: sampleConfig({ base_turn_points: 1 }),
  });
  await settle();
  assert.equal(h.bodyEl.querySelector('[data-behavior-field="base_turn_points"]').value, '7');
  assert.equal(h.bodyEl.querySelector('[data-behavior-source="pack"]').textContent, '角色包自定义');

  // Dispose removes toggle listener and aborts any subsequent pending request
  const callsBeforeDispose = h.requests.length;
  h.ctl.dispose();
  h.detailsEl.open = false;
  h.detailsEl.dispatchEvent({ type: 'toggle' });
  h.detailsEl.open = true;
  h.detailsEl.dispatchEvent({ type: 'toggle' });
  await settle();
  assert.equal(h.requests.length, callsBeforeDispose, 'disposed controller must not listen to toggle');
});

test('id-less positive rule plus newly added rule saves with zero duplicate IDs, and unsaved edits survive same-character tab revisit', async (t) => {
  const puts = [];
  const h = setup(t, {
    characterId: 15,
    characterName: '澄川 栞',
    requestImpl: async (_url, options = {}) => {
      if (options.method === 'PUT') {
        const body = JSON.parse(options.body);
        puts.push(body);
        return {
          character_id: 15,
          character_name: '澄川 栞',
          source: 'pack',
          has_pack_folder: true,
          writable: true,
          validation_warning: null,
          config: body,
        };
      }
      return {
        character_id: 15,
        character_name: '澄川 栞',
        source: 'pack',
        has_pack_folder: true,
        writable: true,
        validation_warning: null,
        config: sampleConfig({
          positive_keywords: [
            { keywords: ['抹茶'], delta: 3, reason: 'character_preference', cooldown_turns: 2 },
          ],
          easter_eggs: [
            { id: '', title: '无编号彩蛋', triggers: ['旧词'], chinese: '旧', japanese: '古', emotion: 'gentle', min_level: 1, bonus_delta: 0 },
            { id: 'egg_1', title: '已有编号', triggers: ['新词'], chinese: '新', japanese: '新', emotion: 'happy', min_level: 1, bonus_delta: 0 },
          ],
          story_events: [
            { id: '', title: '无编号事件', min_level: 1, keywords: ['星'], scene: null, prompt_hint: '看星星', once: true },
            { id: 'event_1', title: '已有编号事件', min_level: 2, keywords: ['月'], scene: null, prompt_hint: '看月亮', once: true },
          ],
        }),
      };
    },
  });

  await h.openDetails();
  assert.equal(h.requests.length, 1);

  // Add a new positive rule alongside the id-less rule
  h.bodyEl.querySelector('[data-behavior-action="add-positive"]').click();
  const posCards = h.bodyEl.querySelectorAll('[data-behavior-rule="positive"]');
  assert.equal(posCards.length, 2);
  const newKw = posCards[1].querySelector('[data-rule-field="keywords"]');
  newKw.value = '布丁';
  newKw.dispatchEvent({ type: 'input' });

  // Returning to memory tab for the same character must NOT discard unsaved dirty edits
  h.ctl.onTabChange('dashboard');
  h.ctl.onTabChange('memory');
  await settle();
  assert.equal(h.requests.length, 1, 'dirty draft for same character skips reload on tab revisit');
  assert.equal(h.bodyEl.querySelectorAll('[data-behavior-rule="positive"]').length, 2);

  // Save and verify NO duplicate IDs across positive_keywords, easter_eggs, and story_events
  h.bodyEl.querySelector('[data-behavior-action="save"]').click();
  await settle();
  assert.equal(puts.length, 1);
  const saved = puts[0];
  assert.equal(saved.positive_keywords[0].id, null, 'id-less positive rule preserves null id');
  assert.equal(saved.positive_keywords[0].cooldown_turns, 2);
  assert.equal(saved.positive_keywords[1].id, 'rule_1');
  const posExplicitIds = saved.positive_keywords.map((r) => r.id).filter(Boolean);
  assert.equal(new Set(posExplicitIds).size, posExplicitIds.length);

  assert.deepEqual(saved.easter_eggs.map((e) => e.id), ['egg_2', 'egg_1']);
  assert.deepEqual(saved.story_events.map((e) => e.id), ['event_2', 'event_1']);
});

test('mid-PUT cancelLoad resets busy cleanly so tab switches never strand buttons on 处理中…', async (t) => {
  let resolvePut = null;
  let getCalls = 0;
  const h = setup(t, {
    characterId: 21,
    characterName: '澄川 栞',
    requestImpl: (url, options = {}) => {
      if (options.method === 'PUT') {
        return new Promise((resolve) => { resolvePut = resolve; });
      }
      getCalls += 1;
      return Promise.resolve({
        character_id: 21,
        character_name: '澄川 栞',
        source: 'pack',
        has_pack_folder: true,
        writable: true,
        validation_warning: null,
        config: sampleConfig({ base_turn_points: 2 }),
      });
    },
  });

  await h.openDetails();
  assert.equal(getCalls, 1);

  // Make draft dirty, start PUT save -> busy = true, button shows 处理中…
  const baseInput = h.bodyEl.querySelector('[data-behavior-field="base_turn_points"]');
  baseInput.value = '6';
  baseInput.dispatchEvent({ type: 'input' });
  h.bodyEl.querySelector('[data-behavior-action="save"]').click();
  assert.equal(h.bodyEl.querySelector('[data-behavior-action="save"]').disabled, true);
  assert.equal(h.bodyEl.querySelector('[data-behavior-action="save"]').textContent, '处理中…');

  // Switch away mid-PUT -> cancelLoad resets busy and unlocks UI immediately
  h.ctl.onTabChange('models');
  assert.equal(h.bodyEl.querySelector('[data-behavior-action="save"]').disabled, false);
  assert.equal(h.bodyEl.querySelector('[data-behavior-action="save"]').textContent, '保存至角色包');

  // Returning to memory preserves dirty draft with unlocked controls; late PUT result is ignored
  h.ctl.onTabChange('memory');
  await settle();
  assert.equal(getCalls, 1);
  assert.equal(h.bodyEl.querySelector('[data-behavior-field="base_turn_points"]').value, '6');
  resolvePut({
    character_id: 21,
    character_name: '澄川 栞',
    source: 'pack',
    has_pack_folder: true,
    writable: true,
    validation_warning: null,
    config: sampleConfig({ base_turn_points: 9 }),
  });
  await settle();
  assert.equal(h.bodyEl.querySelector('[data-behavior-field="base_turn_points"]').value, '6');

  // Calling refresh() while PUT is actively in flight (busy === true) reloads instead of skipping
  h.bodyEl.querySelector('[data-behavior-action="save"]').click();
  assert.equal(h.bodyEl.querySelector('[data-behavior-action="save"]').disabled, true);
  await h.ctl.refresh();
  assert.equal(getCalls, 2);
  assert.equal(h.bodyEl.querySelector('[data-behavior-action="save"]').disabled, false);
  assert.equal(h.bodyEl.querySelector('[data-behavior-action="save"]').textContent, '保存至角色包');
});

test('导出 JSON downloads sanitized pretty UTF-8 draft without backend calls, and 导入 JSON validates & marks draft dirty', async (t) => {
  assert.equal(safeBehaviorFilename('澄川 栞'), '澄川_栞-behavior.json');
  assert.equal(safeBehaviorFilename('A/B:C*?"<>|'), 'A_B_C-behavior.json');
  assert.equal(safeBehaviorFilename('   '), 'character-behavior.json');

  const downloads = [];
  const blobs = [];
  const revoked = [];
  const prevCreateUrl = URL.createObjectURL;
  const prevRevokeUrl = URL.revokeObjectURL;
  URL.createObjectURL = (blob) => {
    blobs.push(blob);
    return `blob:mock-${blobs.length}`;
  };
  URL.revokeObjectURL = (url) => { revoked.push(url); };
  t.after(() => {
    URL.createObjectURL = prevCreateUrl;
    URL.revokeObjectURL = prevRevokeUrl;
  });

  const h = setup(t, { characterId: 30, characterName: '澄川 栞' });
  const origCreate = h.doc.createElement.bind(h.doc);
  h.doc.createElement = (tag) => {
    const el = origCreate(tag);
    if (tag === 'a') {
      el.click = () => downloads.push({ href: el.href, download: el.download });
    }
    return el;
  };

  await h.openDetails();
  const requestsAfterOpen = h.requests.length;

  // Edit base_turn_points and export without saving -> zero new backend calls
  const baseInput = h.bodyEl.querySelector('[data-behavior-field="base_turn_points"]');
  baseInput.value = '8';
  baseInput.dispatchEvent({ type: 'input' });
  h.bodyEl.querySelector('[data-behavior-action="export"]').click();

  assert.equal(h.requests.length, requestsAfterOpen, 'export must not call backend');
  assert.equal(downloads.length, 1);
  assert.equal(downloads[0].download, '澄川_栞-behavior.json');
  assert.equal(blobs.length, 1);
  const exportedText = await blobs[0].text();
  assert.equal(JSON.parse(exportedText).base_turn_points, 8);
  assert.equal(h.toasts.at(-1).kind, 'success');
  t.mock.timers.tick(1000);
  assert.deepEqual(revoked, ['blob:mock-1']);

  const triggerImport = async (file) => {
    const input = h.bodyEl.querySelector('[data-behavior-field="import_file"]');
    input.files = [file];
    input.dispatchEvent({ type: 'change' });
    await settle();
  };

  // Invalid JSON shows error toast and keeps current draft
  await triggerImport({ size: 12, text: async () => '{bad json' });
  assert.equal(h.toasts.at(-1).kind, 'error');
  assert.match(h.toasts.at(-1).msg, /JSON/);
  assert.equal(h.bodyEl.querySelector('[data-behavior-field="base_turn_points"]').value, '8');

  // Non-object JSON root is rejected
  await triggerImport({ size: 10, text: async () => '[1, 2, 3]' });
  assert.equal(h.toasts.at(-1).kind, 'error');
  assert.match(h.toasts.at(-1).msg, /对象/);

  // Oversize file (> 512 KiB) is rejected before applying
  await triggerImport({ size: MAX_BEHAVIOR_JSON_BYTES + 1, text: async () => '{}' });
  assert.equal(h.toasts.at(-1).kind, 'error');
  assert.match(h.toasts.at(-1).msg, /512 KiB/);

  // Valid JSON object loads into editor draft and marks dirty (no PUT yet; survives tab revisit)
  const importedConfig = sampleConfig({ base_turn_points: 5, max_turn_points: 15 });
  await triggerImport({ size: 1024, text: async () => JSON.stringify(importedConfig) });
  assert.equal(h.requests.length, requestsAfterOpen, 'import must load draft without immediate PUT');
  assert.equal(h.bodyEl.querySelector('[data-behavior-field="base_turn_points"]').value, '5');
  assert.equal(h.bodyEl.querySelector('[data-behavior-field="max_turn_points"]').value, '15');
  assert.equal(h.toasts.at(-1).kind, 'info');
  assert.match(h.toasts.at(-1).msg, /保存至角色包/);

  // Tab switch preserves imported dirty draft without reloading from backend
  h.ctl.onTabChange('dashboard');
  h.ctl.onTabChange('memory');
  await settle();
  assert.equal(h.requests.length, requestsAfterOpen);
  assert.equal(h.bodyEl.querySelector('[data-behavior-field="base_turn_points"]').value, '5');
});

test('story_events[].choices guided form round-trips choices, caps at 4x80, and omits empty choices on save', async (t) => {
  const longChoice = '选'.repeat(95);
  assert.deepEqual(
    parseStoryEventChoices(` 留在海边、 去咖啡馆 , 留在海边；${longChoice}，回家，第五项 `),
    ['留在海边', '去咖啡馆', '选'.repeat(80), '回家'],
  );
  assert.equal(formatStoryEventChoices(['留在海边', '去咖啡馆']), '留在海边、去咖啡馆');

  const puts = [];
  const h = setup(t, {
    characterId: 35,
    characterName: '澄川 栞',
    requestImpl: async (_url, options = {}) => {
      if (options.method === 'PUT') {
        const body = JSON.parse(options.body);
        puts.push(body);
        return {
          character_id: 35,
          character_name: '澄川 栞',
          source: 'pack',
          has_pack_folder: true,
          writable: true,
          validation_warning: null,
          config: body,
        };
      }
      return {
        character_id: 35,
        character_name: '澄川 栞',
        source: 'pack',
        has_pack_folder: true,
        writable: true,
        validation_warning: null,
        config: sampleConfig({
          story_events: [
            {
              id: 'ev_beach',
              title: '海边黄昏',
              min_level: 2,
              keywords: ['海边'],
              scene: 'beach',
              prompt_hint: '询问玩家接下来的安排',
              choices: ['留在海边看夕阳', '去附近喝杯热茶'],
              once: true,
            },
          ],
        }),
      };
    },
  });

  await h.openDetails();
  const eventCard = () => h.bodyEl.querySelector('[data-behavior-rule="event"]');
  const choicesInput = eventCard()?.querySelector('[data-rule-field="choices"]');
  assert.ok(choicesInput, 'story event card must render choices input');
  assert.equal(choicesInput.value, '留在海边看夕阳、去附近喝杯热茶');

  // Edit choices and save via PUT
  choicesInput.value = '牵起她的手, 笑着转移话题、静静看海';
  choicesInput.dispatchEvent({ type: 'input' });
  h.bodyEl.querySelector('[data-behavior-action="save"]').click();
  await settle();
  assert.equal(puts.length, 1);
  assert.deepEqual(puts[0].story_events[0].choices, ['牵起她的手', '笑着转移话题', '静静看海']);

  // Round-trip through JSON mode and back preserves choices
  h.bodyEl.querySelector('[data-behavior-action="toggle-mode"]').click();
  const rawJson = JSON.parse(h.bodyEl.querySelector('[data-behavior-field="raw_json"]').value);
  assert.deepEqual(rawJson.story_events[0].choices, ['牵起她的手', '笑着转移话题', '静静看海']);
  h.bodyEl.querySelector('[data-behavior-action="toggle-mode"]').click();
  assert.equal(
    eventCard()?.querySelector('[data-rule-field="choices"]')?.value,
    '牵起她的手、笑着转移话题、静静看海',
  );

  // Clearing choices omits the optional key on save
  const refreshedChoices = eventCard()?.querySelector('[data-rule-field="choices"]');
  refreshedChoices.value = '   ';
  refreshedChoices.dispatchEvent({ type: 'input' });
  h.bodyEl.querySelector('[data-behavior-action="save"]').click();
  await settle();
  assert.equal(puts.length, 2);
  assert.equal('choices' in puts[1].story_events[0], false);
});

test('behavior_settings.js is modularized cleanly below 750 LOC with behavior_schema.js and behavior_sections.js', () => {
  const settingsSrc = fs.readFileSync(new URL('../frontend/src/controllers/behavior_settings.js', import.meta.url), 'utf8');
  const loc = settingsSrc.replace(/\r?\n$/, '').split(/\r?\n/).length;
  assert.ok(loc < 750, `expected behavior_settings.js < 750 LOC, got ${loc}`);
  assert.equal(fs.existsSync(new URL('../frontend/src/controllers/behavior_schema.js', import.meta.url)), true);
  assert.equal(fs.existsSync(new URL('../frontend/src/controllers/behavior_sections.js', import.meta.url)), true);
});
