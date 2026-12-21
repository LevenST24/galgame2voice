import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import { createBehaviorSettings } from '../frontend/src/controllers/behavior_settings.js';
import { fakeDocument } from './helpers/adv_dom.mjs';

const settle = () => new Promise((resolve) => setImmediate(resolve));
const textOf = (el) => (!el ? '' : [el.textContent || '', ...(el.children || []).map(textOf)].filter(Boolean).join('\n'));

function sampleBehavior(events) {
  return {
    version: '1.0',
    inherit_default_compliments: true,
    base_turn_points: 1,
    max_turn_points: 10,
    min_turn_points: -10,
    positive_keywords: [],
    negative_keywords: [],
    easter_eggs: [],
    relationship_stages: [],
    milestones: [],
    story_events: events,
  };
}

function twoEvents() {
  return [
    {
      id: 'ev_scene',
      title: '雨夜咖啡馆',
      min_level: 1,
      max_level: 3,
      keywords: [],
      scene: 'cafe/rain',
      prompt_hint: '在雨声里轻声交谈',
      choices: ['点热红茶', '看窗外雨景'],
      once: true,
    },
    {
      id: 'ev_stars',
      title: '夜空观星',
      min_level: 2,
      keywords: ['星星'],
      scene: null,
      prompt_hint: '一起寻找星座',
      once: false,
    },
  ];
}

function setup(t, {
  characterId = 10,
  characterName = '爱丽丝',
  isBuiltin = false,
  writable = true,
  events = twoEvents(),
  requestImpl,
} = {}) {
  const doc = fakeDocument();
  const prevDoc = globalThis.document;
  globalThis.document = doc;

  const detailsEl = doc.createElement('details');
  detailsEl.open = true;
  const bodyEl = doc.createElement('div');
  detailsEl.appendChild(bodyEl);
  doc.body.appendChild(detailsEl);

  const calls = [];
  const toasts = [];
  const ctl = createBehaviorSettings({
    detailsEl,
    bodyEl,
    getCharacterId: () => characterId,
    getCharacterName: () => characterName,
    requestJson: async (url, options = {}) => {
      calls.push({ url: String(url), method: options.method || 'GET', body: options.body ? JSON.parse(options.body) : null });
      if (requestImpl) return requestImpl(String(url), options, calls);
      if (options.method === 'PUT') {
        return {
          character_id: characterId,
          character_name: characterName,
          is_builtin: isBuiltin,
          source: 'pack',
          has_pack_folder: true,
          writable: true,
          validation_warning: null,
          config: JSON.parse(options.body),
        };
      }
      return {
        character_id: characterId,
        character_name: characterName,
        is_builtin: isBuiltin,
        source: 'pack',
        has_pack_folder: !isBuiltin,
        writable: !isBuiltin && writable,
        validation_warning: null,
        config: sampleBehavior(structuredClone(events)),
      };
    },
    showToast: (msg, kind) => toasts.push({ msg, kind }),
  });

  t.after(() => {
    ctl.dispose();
    globalThis.document = prevDoc;
  });

  return { doc, bodyEl, calls, toasts, ctl };
}

test('max_level can be edited, cleared (omitted from saved payload), and round-trips with JSON mode', async (t) => {
  const h = setup(t);
  await h.ctl.load();
  await settle();

  const evCards = () => h.bodyEl.querySelectorAll('[data-behavior-rule="event"]');
  const firstMax = evCards()[0].querySelector('[data-rule-field="max_level"]');
  const secondMax = evCards()[1].querySelector('[data-rule-field="max_level"]');
  assert.ok(firstMax && secondMax, 'max_level inputs must be rendered');
  assert.equal(firstMax.value, '3');
  assert.equal(secondMax.value, '');

  // Change second event max_level to 5 and clear first event max_level
  firstMax.value = '';
  firstMax.dispatchEvent({ type: 'input' });
  secondMax.value = '5';
  secondMax.dispatchEvent({ type: 'input' });

  // Switch to JSON mode and back to confirm preservation
  h.bodyEl.querySelector('[data-behavior-action="toggle-mode"]').click();
  const raw = JSON.parse(h.bodyEl.querySelector('[data-behavior-field="raw_json"]').value);
  assert.equal('max_level' in raw.story_events[0], false);
  assert.equal(raw.story_events[1].max_level, 5);
  h.bodyEl.querySelector('[data-behavior-action="toggle-mode"]').click();
  assert.equal(evCards()[0].querySelector('[data-rule-field="max_level"]').value, '');
  assert.equal(evCards()[1].querySelector('[data-rule-field="max_level"]').value, '5');

  // Save via PUT
  h.bodyEl.querySelector('[data-behavior-action="save"]').click();
  await settle();
  const putCall = h.calls.find((c) => c.method === 'PUT');
  assert.ok(putCall);
  assert.equal('max_level' in putCall.body.story_events[0], false);
  assert.equal(putCall.body.story_events[1].max_level, 5);
});

test('move up / move down buttons reorder cards, respect boundaries, explain priority, and round-trip JSON mode', async (t) => {
  const h = setup(t);
  await h.ctl.load();
  await settle();

  assert.match(
    h.bodyEl.querySelector('[data-story-order-hint]')?.textContent || '',
    /按从上到下的顺序检查，第一个满足条件的事件触发/,
  );

  const cards = () => h.bodyEl.querySelectorAll('[data-behavior-rule="event"]');
  assert.equal(cards()[0].querySelector('[data-behavior-action="move-event-up"]').disabled, true);
  assert.equal(cards()[0].querySelector('[data-behavior-action="move-event-down"]').disabled, false);
  assert.equal(cards()[1].querySelector('[data-behavior-action="move-event-up"]').disabled, false);
  assert.equal(cards()[1].querySelector('[data-behavior-action="move-event-down"]').disabled, true);

  // Move second event up to first
  cards()[1].querySelector('[data-behavior-action="move-event-up"]').click();
  assert.equal(cards()[0].querySelector('[data-rule-field="title"]').value, '夜空观星');
  assert.equal(cards()[1].querySelector('[data-rule-field="title"]').value, '雨夜咖啡馆');

  // Round-trip through JSON mode preserves order
  h.bodyEl.querySelector('[data-behavior-action="toggle-mode"]').click();
  const raw = JSON.parse(h.bodyEl.querySelector('[data-behavior-field="raw_json"]').value);
  assert.deepEqual(raw.story_events.map((e) => e.id), ['ev_stars', 'ev_scene']);
  h.bodyEl.querySelector('[data-behavior-action="toggle-mode"]').click();
  assert.equal(cards()[0].querySelector('[data-rule-field="title"]').value, '夜空观星');

  // Move first event down restores original order
  cards()[0].querySelector('[data-behavior-action="move-event-down"]').click();
  h.bodyEl.querySelector('[data-behavior-action="save"]').click();
  await settle();
  const putCall = h.calls.find((c) => c.method === 'PUT');
  assert.deepEqual(putCall.body.story_events.map((e) => e.id), ['ev_scene', 'ev_stars']);
});

test('inline validation flags every invalid rule, shows remaining count beside save, blocks PUT, and focuses first invalid card', async (t) => {
  const h = setup(t);
  await h.ctl.load();
  await settle();

  const cards = () => h.bodyEl.querySelectorAll('[data-behavior-rule="event"]');
  const saveBtn = () => h.bodyEl.querySelector('[data-behavior-action="save"]');
  const badge = () => h.bodyEl.querySelector('[data-story-validation-summary]');

  // Blank title on card 0
  const title0 = cards()[0].querySelector('[data-rule-field="title"]');
  title0.value = '   ';
  title0.dispatchEvent({ type: 'input' });
  assert.match(cards()[0].querySelector('[data-story-card-errors]').textContent, /标题/);
  assert.match(textOf(badge()), /还剩 1 处要改/);

  // Blank prompt_hint + min_level > max_level + single choice on card 0
  const hint0 = cards()[0].querySelector('[data-rule-field="prompt_hint"]');
  hint0.value = '';
  hint0.dispatchEvent({ type: 'input' });
  const min0 = cards()[0].querySelector('[data-rule-field="min_level"]');
  min0.value = '4';
  min0.dispatchEvent({ type: 'input' });
  const max0 = cards()[0].querySelector('[data-rule-field="max_level"]');
  max0.value = '2';
  max0.dispatchEvent({ type: 'input' });
  const choices0 = cards()[0].querySelector('[data-rule-field="choices"]');
  choices0.value = '只有一个选项';
  choices0.dispatchEvent({ type: 'input' });

  // Card 1: duplicate id, > 32 keywords, > 4 choices, choice > 80 chars
  const id1 = cards()[1].querySelector('[data-rule-field="id"]');
  id1.value = 'ev_scene';
  id1.dispatchEvent({ type: 'input' });
  const kw1 = cards()[1].querySelector('[data-rule-field="keywords"]');
  kw1.value = Array.from({ length: 33 }, (_, i) => `词${i}`).join('、');
  kw1.dispatchEvent({ type: 'input' });
  const choices1 = cards()[1].querySelector('[data-rule-field="choices"]');
  choices1.value = ['一', '二', '三', '四', '五'].join('、');
  choices1.dispatchEvent({ type: 'input' });

  assert.match(cards()[0].querySelector('[data-story-card-errors]').textContent, /导演提示/);
  assert.match(cards()[0].querySelector('[data-story-card-errors]').textContent, /不能高于/);
  assert.match(cards()[0].querySelector('[data-story-card-errors]').textContent, /选项/);
  assert.match(cards()[1].querySelector('[data-story-card-errors]').textContent, /重复/);
  assert.match(cards()[1].querySelector('[data-story-card-errors]').textContent, /32/);
  assert.match(cards()[1].querySelector('[data-story-card-errors]').textContent, /4 项/);
  assert.match(textOf(badge()), /还剩 \d+ 处要改/);

  // Long choice > 80 chars is flagged without silent truncation
  choices1.value = `${'长'.repeat(81)}、短`;
  choices1.dispatchEvent({ type: 'input' });
  assert.match(cards()[1].querySelector('[data-story-card-errors]').textContent, /80/);

  // Save is blocked (no PUT) and focuses first invalid card
  let focusedCard = null;
  cards()[0].focus = () => { focusedCard = cards()[0]; };
  saveBtn().click();
  await settle();
  assert.equal(h.calls.some((c) => c.method === 'PUT'), false);
  assert.equal(focusedCard, cards()[0]);
});

test('story preview sends unsaved draft, shows triggered choices and reasons, surfaces 422, and works on read-only builtin character', async (t) => {
  let mode = 'ok';
  const h = setup(t, {
    characterId: 7,
    characterName: '澄川 栞',
    isBuiltin: true,
    writable: false,
    requestImpl: async (url, options = {}) => {
      if (url.endsWith('/behavior/story-preview')) {
        if (mode === '422') {
          const err = new Error('校验失败');
          err.status = 422;
          err.data = { detail: '行为配置校验失败：story_events.0.title: must not be blank' };
          throw err;
        }
        return {
          triggered: {
            id: 'ev_stars',
            title: '夜空观星',
            prompt_hint: '一起寻找星座',
            choices: ['指认北极星', '许愿'],
          },
          checks: [
            { id: 'ev_scene', title: '雨夜咖啡馆', triggered: false, reason: 'once_seen', message: '该一次性事件已在已触发列表中' },
            { id: 'ev_stars', title: '夜空观星', triggered: true, reason: 'triggered', message: '满足全部条件，已触发' },
          ],
        };
      }
      return {
        character_id: 7,
        character_name: '澄川 栞',
        is_builtin: true,
        source: 'default',
        has_pack_folder: false,
        writable: false,
        validation_warning: null,
        config: sampleBehavior(twoEvents()),
      };
    },
  });

  await h.ctl.load();
  await settle();

  // Read-only builtin character: editing disabled, preview enabled
  assert.equal(h.bodyEl.querySelector('[data-behavior-action="save"]').disabled, true);
  assert.equal(h.bodyEl.querySelector('[data-behavior-rule="event"]').querySelector('[data-rule-field="title"]').disabled, true);
  const previewBtn = h.bodyEl.querySelector('[data-story-preview-action="run"]');
  assert.ok(previewBtn, 'preview button must render');
  assert.equal(previewBtn.disabled, false);

  const lvl = h.bodyEl.querySelector('[data-story-preview-field="level"]');
  lvl.value = '3';
  lvl.dispatchEvent({ type: 'input' });
  const msg = h.bodyEl.querySelector('[data-story-preview-field="message"]');
  msg.value = '今晚星星好多';
  msg.dispatchEvent({ type: 'input' });
  const scene = h.bodyEl.querySelector('[data-story-preview-field="scene"]');
  scene.value = 'cafe/rain';
  scene.dispatchEvent({ type: 'input' });
  const seenCb = h.bodyEl.querySelector('[data-story-preview-seen="ev_scene"]');
  assert.ok(seenCb, 'once=true event must appear in seen checklist');
  seenCb.checked = true;
  seenCb.dispatchEvent({ type: 'change' });

  previewBtn.click();
  await settle();

  const previewCall = h.calls.find((c) => c.url === '/api/characters/7/behavior/story-preview');
  assert.ok(previewCall);
  assert.equal(previewCall.method, 'POST');
  assert.equal(previewCall.body.level, 3);
  assert.equal(previewCall.body.message, '今晚星星好多');
  assert.equal(previewCall.body.scene, 'cafe/rain');
  assert.deepEqual(previewCall.body.seen_event_ids, ['ev_scene']);
  assert.equal(previewCall.body.config.story_events[0].id, 'ev_scene');

  const resultBox = h.bodyEl.querySelector('[data-story-preview-result]');
  assert.ok(resultBox);
  assert.match(textOf(resultBox), /夜空观星/);
  assert.match(textOf(resultBox), /指认北极星/);
  const checksLi = h.bodyEl.querySelector('[data-story-preview-checks]').querySelectorAll('li');
  assert.equal(checksLi[0].getAttribute('data-story-preview-reason'), 'once_seen');
  assert.equal(checksLi[1].getAttribute('data-story-preview-reason'), 'triggered');
  const checksText = checksLi.map(textOf).join('\n');
  assert.match(checksText, /已触发过/);
  assert.match(checksText, /已触发/);
  assert.match(checksText, /已触发列表中/);
  assert.doesNotMatch(checksText, /once_seen/);
  assert.doesNotMatch(checksText, /triggered/);

  // 422 Chinese detail is rendered inside the preview panel
  mode = '422';
  previewBtn.click();
  await settle();
  assert.match(
    h.bodyEl.querySelector('[data-story-preview-error]').textContent,
    /story_events\.0\.title/,
  );
});

test('story preview validates draft locally before posting and clears stale results', async (t) => {
  const h = setup(t, {
    events: twoEvents(),
    requestImpl: async (url) => {
      if (url.endsWith('/behavior/story-preview')) {
        return {
          triggered: { id: 'ev_scene', title: '雨夜咖啡馆', prompt_hint: '递上热饮', choices: [] },
          checks: [{ id: 'ev_scene', title: '雨夜咖啡馆', triggered: true, reason: 'triggered', message: '满足全部条件，已触发' }],
        };
      }
      return {
        character_id: 10,
        character_name: '爱丽丝',
        is_builtin: false,
        source: 'pack',
        has_pack_folder: true,
        writable: true,
        validation_warning: null,
        config: sampleBehavior(twoEvents()),
      };
    },
  });

  await h.ctl.load();
  await settle();

  const previewBtn = h.bodyEl.querySelector('[data-story-preview-action="run"]');
  previewBtn.click();
  await settle();
  assert.equal(h.calls.filter((c) => c.url.endsWith('/behavior/story-preview')).length, 1);
  assert.match(textOf(h.bodyEl.querySelector('[data-story-preview-result]')), /雨夜咖啡馆/);

  // Add an invalid event with blank title and blank prompt_hint
  h.bodyEl.querySelector('[data-behavior-action="add-event"]').click();
  previewBtn.click();
  await settle();

  // Must NOT send another request
  assert.equal(h.calls.filter((c) => c.url.endsWith('/behavior/story-preview')).length, 1);
  const errEl = h.bodyEl.querySelector('[data-story-preview-error]');
  assert.equal(errEl.classList.contains('hidden'), false);
  assert.match(errEl.textContent, /事件标题不能为空/);
  assert.doesNotMatch(errEl.textContent, /story_events\./);
  // Stale preview result must be cleared
  assert.equal(textOf(h.bodyEl.querySelector('[data-story-preview-result]')).trim(), '');
});

test('story preview renders Chinese reason tags, preserves raw data attribute, and omits tag for unknown codes', async (t) => {
  const cases = [
    ['triggered', '已触发'],
    ['not_reached', '未检查'],
    ['once_seen', '已触发过'],
    ['level_low', '好感不足'],
    ['level_high', '好感过高'],
    ['scene_mismatch', '场景不符'],
    ['keyword_missing', '缺少关键词'],
  ];
  const h = setup(t, {
    events: twoEvents(),
    requestImpl: async (url) => {
      if (url.endsWith('/behavior/story-preview')) {
        return {
          triggered: null,
          checks: [
            ...cases.map(([code, label], i) => ({
              id: `e_${i}`,
              title: `事件${i}`,
              triggered: code === 'triggered',
              reason: code,
              message: `说明-${label}`,
            })),
            {
              id: 'e_unknown',
              title: '未知事件',
              triggered: false,
              reason: 'custom_unknown_code',
              message: '后端新原因说明',
            },
          ],
        };
      }
      return {
        character_id: 10,
        character_name: '爱丽丝',
        is_builtin: false,
        source: 'pack',
        has_pack_folder: true,
        writable: true,
        validation_warning: null,
        config: sampleBehavior(twoEvents()),
      };
    },
  });

  await h.ctl.load();
  await settle();
  h.bodyEl.querySelector('[data-story-preview-action="run"]').click();
  await settle();

  const lis = h.bodyEl.querySelector('[data-story-preview-checks]').querySelectorAll('li');
  assert.equal(lis.length, cases.length + 1);
  cases.forEach(([code, label], i) => {
    const li = lis[i];
    assert.equal(li.getAttribute('data-story-preview-reason'), code);
    const tag = li.querySelector('.status-card-meta-tag');
    assert.ok(tag, `expected Chinese tag element for ${code}`);
    assert.equal(tag.textContent, label);
    assert.match(textOf(li), new RegExp(`说明-${label}`));
  });
  const unknownLi = lis[cases.length];
  assert.equal(unknownLi.getAttribute('data-story-preview-reason'), 'custom_unknown_code');
  assert.equal(unknownLi.querySelector('.status-card-meta-tag'), null);
  assert.doesNotMatch(textOf(unknownLi), /custom_unknown_code/);
  assert.match(textOf(unknownLi), /后端新原因说明/);
});

test('unnamed once event preview checkbox uses buildGuidedPayload id allocation, stays aligned on reorder, and avoids colliding with event_1', async (t) => {
  const events = [
    {
      id: 'intro',
      title: '开场',
      min_level: 5,
      keywords: [],
      scene: null,
      prompt_hint: '高好感开场',
      once: true,
    },
    {
      id: '',
      title: '无名一次性事件',
      min_level: 1,
      keywords: [],
      scene: null,
      prompt_hint: '第一次触发',
      once: true,
    },
  ];

  const simulateBackendPreview = (body) => {
    const seen = new Set(body.seen_event_ids || []);
    let triggered = null;
    const checks = [];
    for (const ev of body.config.story_events) {
      if (triggered) {
        checks.push({ id: ev.id, title: ev.title, triggered: false, reason: 'not_reached', message: '前面已命中' });
        continue;
      }
      if (ev.once !== false && seen.has(ev.id)) {
        checks.push({ id: ev.id, title: ev.title, triggered: false, reason: 'once_seen', message: '该一次性事件已在已触发列表中' });
        continue;
      }
      if (body.level < ev.min_level) {
        checks.push({ id: ev.id, title: ev.title, triggered: false, reason: 'level_low', message: '好感等级不足' });
        continue;
      }
      triggered = { id: ev.id, title: ev.title, prompt_hint: ev.prompt_hint, choices: ev.choices || [] };
      checks.push({ id: ev.id, title: ev.title, triggered: true, reason: 'triggered', message: '满足全部条件，已触发' });
    }
    return { triggered, checks };
  };

  const h = setup(t, {
    events,
    requestImpl: async (url, options = {}) => {
      if (url.endsWith('/behavior/story-preview')) {
        return simulateBackendPreview(JSON.parse(options.body));
      }
      return {
        character_id: 10,
        character_name: '爱丽丝',
        is_builtin: false,
        source: 'pack',
        has_pack_folder: true,
        writable: true,
        validation_warning: null,
        config: sampleBehavior(structuredClone(events)),
      };
    },
  });

  await h.ctl.load();
  await settle();

  const findCheckboxByLabel = (needle) => {
    const labels = h.bodyEl.querySelector('[data-story-preview-seen-wrap]').querySelectorAll('label');
    const matched = labels.find((lb) => textOf(lb).includes(needle));
    return matched?.querySelector('input') || null;
  };

  const unnamedCb = findCheckboxByLabel('无名一次性事件');
  assert.ok(unnamedCb, 'unnamed once event must appear in preview checklist');
  assert.equal(unnamedCb.getAttribute('data-story-preview-seen'), 'event_1');

  unnamedCb.checked = true;
  unnamedCb.dispatchEvent({ type: 'change' });
  h.bodyEl.querySelector('[data-story-preview-action="run"]').click();
  await settle();

  let previewCalls = h.calls.filter((c) => c.url.endsWith('/behavior/story-preview'));
  assert.equal(previewCalls.length, 1);
  assert.equal(previewCalls[0].body.config.story_events[1].id, 'event_1');
  assert.deepEqual(previewCalls[0].body.seen_event_ids, [previewCalls[0].body.config.story_events[1].id]);
  let checksLi = h.bodyEl.querySelector('[data-story-preview-checks]').querySelectorAll('li');
  assert.equal(checksLi[1].getAttribute('data-story-preview-reason'), 'once_seen');

  // Reorder: move unnamed event (card 1) up to index 0
  const cards = h.bodyEl.querySelectorAll('[data-behavior-rule="event"]');
  cards[1].querySelector('[data-behavior-action="move-event-up"]').click();

  const unnamedCbAfterMove = findCheckboxByLabel('无名一次性事件');
  assert.ok(unnamedCbAfterMove, 'unnamed once event must remain in preview checklist after move');
  assert.equal(unnamedCbAfterMove.getAttribute('data-story-preview-seen'), 'event_1');
  assert.equal(unnamedCbAfterMove.checked, true);

  h.bodyEl.querySelector('[data-story-preview-action="run"]').click();
  await settle();

  previewCalls = h.calls.filter((c) => c.url.endsWith('/behavior/story-preview'));
  assert.equal(previewCalls.length, 2);
  assert.equal(previewCalls[1].body.config.story_events[0].id, 'event_1');
  assert.deepEqual(previewCalls[1].body.seen_event_ids, [previewCalls[1].body.config.story_events[0].id]);
  checksLi = h.bodyEl.querySelector('[data-story-preview-checks]').querySelectorAll('li');
  assert.equal(checksLi[0].getAttribute('data-story-preview-reason'), 'once_seen');

  // Collision check: index 0 unnamed, index 1 explicitly 'event_1' -> index 0 gets 'event_2'
  const h2 = setup(t, {
    events: [
      { id: '', title: '无名在前', min_level: 1, keywords: [], scene: null, prompt_hint: '前', once: true },
      { id: 'event_1', title: '已有编号', min_level: 2, keywords: [], scene: null, prompt_hint: '后', once: true },
    ],
  });
  await h2.ctl.load();
  await settle();
  const labels2 = h2.bodyEl.querySelector('[data-story-preview-seen-wrap]').querySelectorAll('label');
  const firstCb2 = labels2.find((lb) => textOf(lb).includes('无名在前'))?.querySelector('input');
  assert.ok(firstCb2);
  assert.equal(firstCb2.getAttribute('data-story-preview-seen'), 'event_2');
});

test('validation rejects 33 story events at section level and 129-char scene on card', async (t) => {
  // Sub-case 1: 33 events
  const thirtyThree = Array.from({ length: 33 }, (_, i) => ({
    id: `ev_${i}`,
    title: `事件${i}`,
    min_level: 1,
    keywords: [],
    scene: null,
    prompt_hint: `提示${i}`,
    once: true,
  }));
  const h1 = setup(t, { events: thirtyThree });
  await h1.ctl.load();
  await settle();

  const section = h1.bodyEl.querySelector('[data-story-events-section]');
  const sectionErr = h1.bodyEl.querySelector('[data-story-section-errors]');
  const badge1 = h1.bodyEl.querySelector('[data-story-validation-summary]');
  assert.ok(section, 'story events section must expose data-story-events-section');
  assert.ok(sectionErr, 'story events section must expose data-story-section-errors');
  assert.equal(sectionErr.classList.contains('hidden'), false);
  assert.match(sectionErr.textContent, /32/);
  assert.match(sectionErr.textContent, /33/);
  assert.equal(section.getAttribute('data-story-invalid'), 'true');
  assert.match(textOf(badge1), /还剩 1 处要改/);

  let focusedSection = null;
  section.focus = () => { focusedSection = section; };
  h1.bodyEl.querySelector('[data-behavior-action="save"]').click();
  await settle();
  assert.equal(h1.calls.some((c) => c.method === 'PUT'), false);
  assert.match(h1.bodyEl.querySelector('[data-behavior-error]').textContent, /32/);
  assert.equal(focusedSection, section);

  // Removing one card drops count to 32 and clears section error
  h1.bodyEl.querySelector('[data-behavior-action="remove-event"]').click();
  const sectionAfter = h1.bodyEl.querySelector('[data-story-events-section]');
  const sectionErrAfter = h1.bodyEl.querySelector('[data-story-section-errors]');
  assert.equal(sectionErrAfter.classList.contains('hidden'), true);
  assert.equal(sectionAfter.getAttribute('data-story-invalid'), null);
  assert.equal(h1.bodyEl.querySelector('[data-story-validation-summary]').hidden, true);

  // Sub-case 2: 129-char scene on card 0
  const h2 = setup(t);
  await h2.ctl.load();
  await settle();
  const cards = () => h2.bodyEl.querySelectorAll('[data-behavior-rule="event"]');
  const scene0 = cards()[0].querySelector('[data-rule-field="scene"]');
  scene0.value = 'a'.repeat(129);
  scene0.dispatchEvent({ type: 'input' });

  assert.match(cards()[0].querySelector('[data-story-card-errors]').textContent, /128/);
  assert.match(cards()[0].querySelector('[data-story-card-errors]').textContent, /场景/);
  assert.equal(cards()[0].getAttribute('data-story-invalid'), 'true');
  assert.match(textOf(h2.bodyEl.querySelector('[data-story-validation-summary]')), /还剩 1 处要改/);

  let focusedCard = null;
  cards()[0].focus = () => { focusedCard = cards()[0]; };
  h2.bodyEl.querySelector('[data-behavior-action="save"]').click();
  await settle();
  assert.equal(h2.calls.some((c) => c.method === 'PUT'), false);
  assert.equal(focusedCard, cards()[0]);

  scene0.value = 'a'.repeat(128);
  scene0.dispatchEvent({ type: 'input' });
  assert.equal(cards()[0].querySelector('[data-story-card-errors]').classList.contains('hidden'), true);
  assert.equal(cards()[0].getAttribute('data-story-invalid'), null);
  assert.equal(h2.bodyEl.querySelector('[data-story-validation-summary]').hidden, true);
});

test('unnamed once event preview check stays attached to the same card on move down and clears on delete', async (t) => {
  const simulateBackendPreview = (body) => {
    const seen = new Set(body.seen_event_ids || []);
    let triggered = null;
    const checks = [];
    for (const ev of body.config.story_events) {
      if (triggered) {
        checks.push({ id: ev.id, title: ev.title, triggered: false, reason: 'not_reached', message: '前面已命中' });
        continue;
      }
      if (ev.once !== false && seen.has(ev.id)) {
        checks.push({ id: ev.id, title: ev.title, triggered: false, reason: 'once_seen', message: '该一次性事件已在已触发列表中' });
        continue;
      }
      if (body.level < ev.min_level) {
        checks.push({ id: ev.id, title: ev.title, triggered: false, reason: 'level_low', message: '好感等级不足' });
        continue;
      }
      triggered = { id: ev.id, title: ev.title, prompt_hint: ev.prompt_hint, choices: ev.choices || [] };
      checks.push({ id: ev.id, title: ev.title, triggered: true, reason: 'triggered', message: '满足全部条件，已触发' });
    }
    return { triggered, checks };
  };

  const makeMockRequest = (events) => async (url, options = {}) => {
    if (url.endsWith('/behavior/story-preview')) {
      return simulateBackendPreview(JSON.parse(options.body));
    }
    return {
      character_id: 10,
      character_name: '爱丽丝',
      is_builtin: false,
      source: 'pack',
      has_pack_folder: true,
      writable: true,
      validation_warning: null,
      config: sampleBehavior(structuredClone(events)),
    };
  };

  const findCb = (bodyEl, needle) => {
    const labels = bodyEl.querySelector('[data-story-preview-seen-wrap]').querySelectorAll('label');
    return labels.find((lb) => textOf(lb).includes(needle))?.querySelector('input') || null;
  };

  // Sub-case 1: check A, move A down -> check follows A (now event_3), B (now event_2) stays unchecked
  const moveEvents = [
    { id: '', title: '事件A', min_level: 1, keywords: [], scene: null, prompt_hint: '提示A', once: true },
    { id: '', title: '事件B', min_level: 5, keywords: [], scene: null, prompt_hint: '提示B', once: true },
    { id: 'event_1', title: '事件C', min_level: 5, keywords: [], scene: null, prompt_hint: '提示C', once: true },
  ];
  const h1 = setup(t, { events: moveEvents, requestImpl: makeMockRequest(moveEvents) });
  await h1.ctl.load();
  await settle();

  const cbA1 = findCb(h1.bodyEl, '事件A');
  assert.ok(cbA1);
  assert.equal(cbA1.getAttribute('data-story-preview-seen'), 'event_2');
  cbA1.checked = true;
  cbA1.dispatchEvent({ type: 'change' });

  const cards1 = h1.bodyEl.querySelectorAll('[data-behavior-rule="event"]');
  cards1[0].querySelector('[data-behavior-action="move-event-down"]').click();

  const cbBAfterMove = findCb(h1.bodyEl, '事件B');
  const cbAAfterMove = findCb(h1.bodyEl, '事件A');
  const cbCAfterMove = findCb(h1.bodyEl, '事件C');
  assert.equal(cbBAfterMove.getAttribute('data-story-preview-seen'), 'event_2');
  assert.equal(cbBAfterMove.checked, false);
  assert.equal(cbAAfterMove.getAttribute('data-story-preview-seen'), 'event_3');
  assert.equal(cbAAfterMove.checked, true);
  assert.equal(cbCAfterMove.getAttribute('data-story-preview-seen'), 'event_1');
  assert.equal(cbCAfterMove.checked, false);

  h1.bodyEl.querySelector('[data-story-preview-action="run"]').click();
  await settle();

  const call1 = h1.calls.find((c) => c.url.endsWith('/behavior/story-preview'));
  assert.ok(call1);
  assert.deepEqual(call1.body.config.story_events.map((e) => e.id), ['event_2', 'event_3', 'event_1']);
  assert.deepEqual(call1.body.seen_event_ids, ['event_3']);
  const checks1 = h1.bodyEl.querySelector('[data-story-preview-checks]').querySelectorAll('li');
  assert.equal(checks1[0].getAttribute('data-story-preview-reason'), 'level_low');
  assert.equal(checks1[1].getAttribute('data-story-preview-reason'), 'once_seen');

  // Sub-case 2: check A, delete A -> no checkbox remains checked and seen_event_ids is empty
  const delEvents = [
    { id: '', title: '事件A', min_level: 1, keywords: [], scene: null, prompt_hint: '提示A', once: true },
    { id: '', title: '事件B', min_level: 1, keywords: [], scene: null, prompt_hint: '提示B', once: true },
    { id: 'event_1', title: '事件C', min_level: 5, keywords: [], scene: null, prompt_hint: '提示C', once: true },
  ];
  const h2 = setup(t, { events: delEvents, requestImpl: makeMockRequest(delEvents) });
  await h2.ctl.load();
  await settle();

  const cbA2 = findCb(h2.bodyEl, '事件A');
  assert.ok(cbA2);
  assert.equal(cbA2.getAttribute('data-story-preview-seen'), 'event_2');
  cbA2.checked = true;
  cbA2.dispatchEvent({ type: 'change' });

  const cards2 = h2.bodyEl.querySelectorAll('[data-behavior-rule="event"]');
  cards2[0].querySelector('[data-behavior-action="remove-event"]').click();

  const cbBAfterDel = findCb(h2.bodyEl, '事件B');
  const cbCAfterDel = findCb(h2.bodyEl, '事件C');
  assert.equal(cbBAfterDel.getAttribute('data-story-preview-seen'), 'event_2');
  assert.equal(cbBAfterDel.checked, false);
  assert.equal(cbCAfterDel.getAttribute('data-story-preview-seen'), 'event_1');
  assert.equal(cbCAfterDel.checked, false);

  h2.bodyEl.querySelector('[data-story-preview-action="run"]').click();
  await settle();

  const call2 = h2.calls.find((c) => c.url.endsWith('/behavior/story-preview'));
  assert.ok(call2);
  assert.deepEqual(call2.body.seen_event_ids, []);
  const checks2 = h2.bodyEl.querySelector('[data-story-preview-checks]').querySelectorAll('li');
  assert.equal(checks2[0].getAttribute('data-story-preview-reason'), 'triggered');
});

test('JSON mode rejects padded 130-char scene and accepts exact 128-char scene', async (t) => {
  const h = setup(t);
  await h.ctl.load();
  await settle();

  h.bodyEl.querySelector('[data-behavior-action="toggle-mode"]').click();
  const rawTa = h.bodyEl.querySelector('[data-behavior-field="raw_json"]');
  const parsed = JSON.parse(rawTa.value);

  parsed.story_events[0].scene = ` ${'x'.repeat(128)} `;
  rawTa.value = JSON.stringify(parsed, null, 2);
  rawTa.dispatchEvent({ type: 'input' });

  h.bodyEl.querySelector('[data-behavior-action="save"]').click();
  await settle();
  assert.equal(h.calls.some((c) => c.method === 'PUT'), false);
  assert.match(h.bodyEl.querySelector('[data-behavior-error]').textContent, /128/);

  parsed.story_events[0].scene = 'x'.repeat(128);
  rawTa.value = JSON.stringify(parsed, null, 2);
  rawTa.dispatchEvent({ type: 'input' });

  h.bodyEl.querySelector('[data-behavior-action="save"]').click();
  await settle();
  const putCall = h.calls.find((c) => c.method === 'PUT');
  assert.ok(putCall);
  assert.equal(putCall.body.story_events[0].scene, 'x'.repeat(128));
});

test('story_events_editor.js and story_events_preview.js exist and stay under 600 LOC, behavior_sections.js shrinks', () => {
  const editorPath = new URL('../frontend/src/controllers/story_events_editor.js', import.meta.url);
  const previewPath = new URL('../frontend/src/controllers/story_events_preview.js', import.meta.url);
  const sectionsPath = new URL('../frontend/src/controllers/behavior_sections.js', import.meta.url);
  const settingsPath = new URL('../frontend/src/controllers/behavior_settings.js', import.meta.url);

  assert.equal(fs.existsSync(editorPath), true);
  assert.equal(fs.existsSync(previewPath), true);
  const countLines = (p) => fs.readFileSync(p, 'utf8').replace(/\r?\n$/, '').split(/\r?\n/).length;
  assert.ok(countLines(editorPath) <= 600);
  assert.ok(countLines(previewPath) <= 600);
  assert.ok(countLines(sectionsPath) < 585, 'behavior_sections.js must not grow longer');
  assert.ok(countLines(settingsPath) <= 700, 'behavior_settings.js must not grow longer');
});
