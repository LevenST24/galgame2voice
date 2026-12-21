import test from 'node:test';
import assert from 'node:assert/strict';

import {
  RESET_CONFIRM_MS,
  MAX_BEHAVIOR_JSON_BYTES,
  MAX_STORY_EVENT_CHOICES,
  MAX_STORY_EVENT_CHOICE_LEN,
  MAX_STORY_EVENTS,
  MAX_STORY_EVENT_SCENE_LEN,
  BEHAVIOR_SOURCE_META,
  BEHAVIOR_EMOTION_OPTIONS,
  UNBOUND_CHARACTER_HINT,
  UNSUPPORTED_BEHAVIOR_API_HINT,
  sanitizeFilename,
  safeBehaviorFilename,
  parseTagList,
  parseKeywordList,
  formatTagList,
  formatKeywordList,
  parseStoryEventChoices,
  formatStoryEventChoices,
  allocateUniqueId,
  nextUniqueId,
  isPlainObject,
  toInt,
  normalizeCharacterId,
  normalizeDraftConfig,
  buildGuidedPayload,
  validateStoryEvents,
  validateBehaviorDraft,
  parseBehaviorJsonDraft,
  extractErrorDetail,
} from '../frontend/src/controllers/behavior_schema.js';

test('constants and aliases are exported with expected values', () => {
  assert.equal(RESET_CONFIRM_MS, 5000);
  assert.equal(MAX_BEHAVIOR_JSON_BYTES, 512 * 1024);
  assert.equal(MAX_STORY_EVENT_CHOICES, 4);
  assert.equal(MAX_STORY_EVENT_CHOICE_LEN, 80);
  assert.equal(safeBehaviorFilename, sanitizeFilename);
  assert.equal(parseKeywordList, parseTagList);
  assert.equal(formatKeywordList, formatTagList);
  assert.ok(BEHAVIOR_SOURCE_META.pack);
  assert.ok(BEHAVIOR_EMOTION_OPTIONS.length > 0);
  assert.ok(UNBOUND_CHARACTER_HINT.length > 0);
  assert.ok(UNSUPPORTED_BEHAVIOR_API_HINT.length > 0);
});

test('sanitizeFilename handles unsafe chars, leading/trailing punctuation, and empty inputs', () => {
  assert.equal(sanitizeFilename('Natsume'), 'Natsume-behavior.json');
  assert.equal(sanitizeFilename('  a/b\\c:d*e?f"g<h>i|j  '), 'a_b_c_d_e_f_g_h_i_j-behavior.json');
  assert.equal(sanitizeFilename('...---___'), 'character-behavior.json');
  assert.equal(sanitizeFilename(''), 'character-behavior.json');
  assert.equal(sanitizeFilename(null), 'character-behavior.json');
  assert.equal(sanitizeFilename(undefined), 'character-behavior.json');
  assert.equal(sanitizeFilename('..foo\u0001bar..'), 'foo_bar-behavior.json');
});

test('parseTagList and formatTagList handle delimiters, case-insensitive dedup, and non-strings', () => {
  assert.deepEqual(parseTagList(null), []);
  assert.deepEqual(parseTagList(123), []);
  assert.deepEqual(parseTagList(''), []);
  assert.deepEqual(parseTagList('  、,，;；\r\n '), []);
  assert.deepEqual(
    parseTagList(' 温柔、Gentle，gentle; 开心\n温柔 ；  '),
    ['温柔', 'Gentle', '开心'],
  );

  assert.equal(formatTagList(null), '');
  assert.equal(formatTagList('not-array'), '');
  assert.equal(formatTagList([' a ', '', null, 42, ' b ']), 'a、b');
});

test('parseStoryEventChoices and formatStoryEventChoices enforce max count, max length, and dedup', () => {
  assert.deepEqual(parseStoryEventChoices(null), []);
  assert.deepEqual(parseStoryEventChoices([123, '  ', 'A', 'a', 'B', 'C', 'D', 'E']), ['A', 'B', 'C', 'D']);

  const longChoice = 'x'.repeat(MAX_STORY_EVENT_CHOICE_LEN + 15);
  const parsed = parseStoryEventChoices(`${longChoice}、${'y'.repeat(10)}`);
  assert.equal(parsed.length, 2);
  assert.equal(parsed[0].length, MAX_STORY_EVENT_CHOICE_LEN);
  assert.equal(parsed[1], 'y'.repeat(10));

  assert.equal(formatStoryEventChoices([' 选项一 ', '选项一', ' 选项二 ']), '选项一、选项二');
});

test('allocateUniqueId and nextUniqueId find smallest unused suffix and mutate used set', () => {
  const used = new Set(['rule_1', 'rule_3']);
  assert.equal(allocateUniqueId(used, 'rule'), 'rule_2');
  assert.ok(used.has('rule_2'));
  assert.equal(allocateUniqueId(used, 'rule'), 'rule_4');

  assert.equal(nextUniqueId(null, 'egg'), 'egg_1');
  assert.equal(
    nextUniqueId([{ id: 'egg_1' }, { id: ' egg_2 ' }, { id: null }], 'egg'),
    'egg_3',
  );
});

test('isPlainObject, toInt, and normalizeCharacterId handle boundary inputs', () => {
  assert.equal(isPlainObject({}), true);
  assert.equal(isPlainObject({ a: 1 }), true);
  assert.equal(isPlainObject(null), false);
  assert.equal(isPlainObject([]), false);
  assert.equal(isPlainObject('str'), false);

  assert.equal(toInt('42', 0), 42);
  assert.equal(toInt(' -5 ', 0), -5);
  assert.equal(toInt('3.14', 7), 7);
  assert.equal(toInt('', 7), 7);
  assert.equal(toInt(null, 7), 7);
  assert.equal(toInt('abc', 7), 7);

  assert.equal(normalizeCharacterId(5), 5);
  assert.equal(normalizeCharacterId('12'), 12);
  assert.equal(normalizeCharacterId(0), null);
  assert.equal(normalizeCharacterId(-1), null);
  assert.equal(normalizeCharacterId(1.5), null);
  assert.equal(normalizeCharacterId(true), null);
  assert.equal(normalizeCharacterId(''), null);
  assert.equal(normalizeCharacterId(null), null);
});

test('normalizeDraftConfig clones input, sets defaults, and preserves extra fields', () => {
  const raw = {
    custom_top: 'keep-me',
    version: '',
    inherit_default_compliments: false,
    base_turn_points: '2',
    positive_keywords: [
      'invalid-entry',
      { keywords: ['茶', 99], delta: 'bad', reason: '  ', extra: 'ok' },
    ],
    easter_eggs: [
      { id: 'egg_1', triggers: ['hi', null], emotion: '  ', min_level: '3', bonus_delta: '2' },
    ],
    story_events: [
      { id: 'ev_1', choices: ['A', 'B'], once: false, scene: '  park  ' },
    ],
  };

  const normalized = normalizeDraftConfig(raw);
  assert.notEqual(normalized, raw);
  assert.equal(normalized.custom_top, 'keep-me');
  assert.equal(normalized.version, '1.0');
  assert.equal(normalized.inherit_default_compliments, false);
  assert.equal(normalized.base_turn_points, 2);
  assert.equal(normalized.max_turn_points, 10);
  assert.equal(normalized.min_turn_points, -10);

  assert.deepEqual(normalized.positive_keywords, [
    { keywords: ['茶'], delta: 3, reason: 'character_preference', extra: 'ok' },
  ]);
  assert.deepEqual(normalized.easter_eggs, [
    {
      id: 'egg_1',
      title: '',
      triggers: ['hi'],
      chinese: '',
      japanese: '',
      emotion: null,
      min_level: 3,
      bonus_delta: 2,
    },
  ]);
  assert.deepEqual(normalized.story_events, [
    {
      id: 'ev_1',
      title: '',
      min_level: 1,
      keywords: [],
      scene: 'park',
      prompt_hint: '',
      choices: ['A', 'B'],
      once: false,
    },
  ]);

  const empty = normalizeDraftConfig(null);
  assert.equal(empty.version, '1.0');
  assert.equal(empty.inherit_default_compliments, true);
  assert.deepEqual(empty.positive_keywords, []);
});

test('buildGuidedPayload allocates missing egg/event IDs, leaves positive_keywords.id null, and omits empty choices', () => {
  const payload = buildGuidedPayload({
    positive_keywords: [
      { id: '  ', keywords: [' 蛋糕 ', ''], delta: 4 },
      { id: ' rule_1 ', keywords: ['咖啡'], reason: ' likes_coffee ' },
    ],
    easter_eggs: [
      { id: 'egg_1', title: ' 彩蛋1 ', triggers: ['早安'] },
      { id: '', title: '彩蛋2', triggers: ['晚安'] },
    ],
    story_events: [
      { id: '', title: ' 事件1 ', choices: [] },
      { id: 'event_1', title: '事件2', choices: ['选A', '选B'] },
    ],
  });

  assert.equal(payload.positive_keywords[0].id, null);
  assert.deepEqual(payload.positive_keywords[0].keywords, ['蛋糕']);
  assert.equal(payload.positive_keywords[1].id, 'rule_1');
  assert.equal(payload.positive_keywords[1].reason, 'likes_coffee');

  assert.equal(payload.easter_eggs[0].id, 'egg_1');
  assert.equal(payload.easter_eggs[0].title, '彩蛋1');
  assert.equal(payload.easter_eggs[1].id, 'egg_2');

  assert.equal(payload.story_events[0].id, 'event_2');
  assert.equal('choices' in payload.story_events[0], false);
  assert.equal(payload.story_events[1].id, 'event_1');
  assert.deepEqual(payload.story_events[1].choices, ['选A', '选B']);
});

test('validateBehaviorDraft rejects non-objects and single-choice story events', () => {
  assert.deepEqual(validateBehaviorDraft(null), {
    ok: false,
    error: '行为配置必须是对象。',
  });
  assert.deepEqual(validateBehaviorDraft([]), {
    ok: false,
    error: '行为配置必须是对象。',
  });

  const singleChoice = validateBehaviorDraft({
    story_events: [{ id: 'ev_1', title: '告白', prompt_hint: '轻声回应', choices: ['答应'] }],
  });
  assert.equal(singleChoice.ok, false);
  assert.match(singleChoice.error, /告白/);

  const valid = validateBehaviorDraft({
    story_events: [
      { id: 'ev_1', title: '无选项事件', prompt_hint: '自由发挥', choices: [] },
      { id: 'ev_2', title: '双选项事件', prompt_hint: '给出分支', choices: ['A', 'B'] },
    ],
  });
  assert.equal(valid.ok, true);
});

test('validateStoryEvents and validateBehaviorDraft enforce max 32 events and max 128-char scene', () => {
  assert.equal(MAX_STORY_EVENTS, 32);
  assert.equal(MAX_STORY_EVENT_SCENE_LEN, 128);

  const makeValid = (i, overrides = {}) => ({
    id: `ev_${i}`,
    title: `事件${i}`,
    min_level: 1,
    prompt_hint: '提示',
    ...overrides,
  });

  const thirtyTwo = Array.from({ length: 32 }, (_, i) => makeValid(i));
  assert.deepEqual(validateStoryEvents(thirtyTwo), []);
  assert.equal(validateBehaviorDraft({ story_events: thirtyTwo }).ok, true);

  const thirtyThree = Array.from({ length: 33 }, (_, i) => makeValid(i));
  const countIssues = validateStoryEvents(thirtyThree);
  assert.equal(countIssues.length, 1);
  assert.equal(countIssues[0].index, -1);
  assert.equal(countIssues[0].field, 'story_events');
  assert.match(countIssues[0].message, /32/);
  assert.match(countIssues[0].message, /33/);
  const countDraft = validateBehaviorDraft({ story_events: thirtyThree });
  assert.equal(countDraft.ok, false);
  assert.match(countDraft.error, /32/);
  assert.match(countDraft.error, /33/);

  const okScene = [makeValid(0, { scene: 'x'.repeat(128) })];
  assert.deepEqual(validateStoryEvents(okScene), []);
  assert.equal(validateBehaviorDraft({ story_events: okScene }).ok, true);

  const paddedScene = [makeValid(0, { scene: ` ${'x'.repeat(128)} ` })];
  const paddedIssues = validateStoryEvents(paddedScene);
  assert.equal(paddedIssues.length, 1);
  assert.equal(paddedIssues[0].index, 0);
  assert.equal(paddedIssues[0].field, 'scene');
  assert.match(paddedIssues[0].message, /128/);
  const paddedDraft = validateBehaviorDraft({ story_events: paddedScene });
  assert.equal(paddedDraft.ok, false);
  assert.match(paddedDraft.error, /128/);

  const longScene = [makeValid(0, { scene: 'a'.repeat(129) })];
  const sceneIssues = validateStoryEvents(longScene);
  assert.equal(sceneIssues.length, 1);
  assert.equal(sceneIssues[0].index, 0);
  assert.equal(sceneIssues[0].field, 'scene');
  assert.match(sceneIssues[0].message, /128/);
  const sceneDraft = validateBehaviorDraft({ story_events: longScene });
  assert.equal(sceneDraft.ok, false);
  assert.match(sceneDraft.error, /128/);
});

test('parseBehaviorJsonDraft validates JSON syntax and plain object root', () => {
  assert.deepEqual(parseBehaviorJsonDraft('{"version":"1.0"}'), {
    ok: true,
    config: { version: '1.0' },
  });

  const arrayRoot = parseBehaviorJsonDraft('[1, 2]');
  assert.equal(arrayRoot.ok, false);
  assert.match(arrayRoot.error, /对象/);

  const invalidJson = parseBehaviorJsonDraft('{bad');
  assert.equal(invalidJson.ok, false);
  assert.match(invalidJson.error, /JSON 格式错误/);
});

test('extractErrorDetail handles string detail, Pydantic array detail, and fallback message', () => {
  assert.equal(extractErrorDetail({ data: { detail: '  自定义错误  ' } }), '自定义错误');
  assert.equal(
    extractErrorDetail({
      data: {
        detail: [
          { loc: ['body', 'story_events', 0, 'choices'], msg: 'invalid choices' },
          'plain error',
          { msg: 'missing loc' },
        ],
      },
    }),
    '配置校验失败：story_events.0.choices: invalid choices；plain error；missing loc',
  );
  assert.equal(extractErrorDetail({ message: 'Network Error' }), 'Network Error');
  assert.equal(extractErrorDetail(null), '操作失败，请稍后重试。');
});
