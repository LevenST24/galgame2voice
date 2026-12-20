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
  const checksText = h.bodyEl.querySelector('[data-story-preview-checks]').querySelectorAll('li').map(textOf).join('\n');
  assert.match(checksText, /once_seen/);
  assert.match(checksText, /已触发列表中/);
  assert.match(checksText, /triggered/);

  // 422 Chinese detail is rendered inside the preview panel
  mode = '422';
  previewBtn.click();
  await settle();
  assert.match(
    h.bodyEl.querySelector('[data-story-preview-error]').textContent,
    /story_events\.0\.title/,
  );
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
