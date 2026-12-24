// @ts-check
/**
 * behavior_schema.js - Pure schema constants, tag/choice parsing, ID allocation,
 * guided-payload normalization, JSON draft parsing, and error formatting for
 * the Character Behavior Pack Editor.
 */

export const RESET_CONFIRM_MS = 5000;
export const MAX_BEHAVIOR_JSON_BYTES = 512 * 1024;
export const MAX_STORY_EVENT_CHOICES = 4;
export const MAX_STORY_EVENT_CHOICE_LEN = 80;
export const MAX_STORY_EVENT_KEYWORDS = 32;
export const MAX_STORY_EVENT_KEYWORD_LEN = 64;
export const MAX_STORY_EVENT_SCENE_LEN = 128;
export const MAX_STORY_EVENTS = 32;
export const MAX_LORE_ENTRIES = 200;
export const MAX_LORE_KEYWORDS = 32;
export const MAX_LORE_KEYWORD_CHARS = 64;
export const MAX_LORE_CONTENT_CHARS = 4000;
export const MAX_OPENINGS = 20;
export const MAX_OPENING_TITLE_CHARS = 40;
export const MAX_OPENING_TEXT_CHARS = 1500;

/** @type {Record<string, { label: string, pillClass: string }>} */
export const BEHAVIOR_SOURCE_META = {
  pack: { label: '角色包自定义', pillClass: 'badge-pill-green' },
  builtin_natsume: { label: '内置预设', pillClass: 'badge-pill-indigo' },
  default: { label: '默认行为', pillClass: 'badge-pill-gray' },
};

/** @type {Array<[string, string]>} */
export const BEHAVIOR_EMOTION_OPTIONS = [
  ['', '默认（不指定）'],
  ['gentle', '温柔 (gentle)'],
  ['happy', '开心 (happy)'],
  ['shy', '害羞 (shy)'],
  ['tsundere', '傲娇 (tsundere)'],
  ['cool', '高冷 (cool)'],
  ['sad', '难过 (sad)'],
  ['angry', '生气 (angry)'],
];

const BEHAVIOR_EMOTION_LABEL_MAP = new Map(
  BEHAVIOR_EMOTION_OPTIONS.filter(([code]) => Boolean(code)),
);

/**
 * Formats a canonical emotion code as its Chinese + code label (e.g. "温柔 (gentle)").
 * Unknown / custom emotion names are returned unchanged.
 * @param {unknown} code
 * @returns {string}
 */
export function formatEmotionLabel(code) {
  const raw = String(code ?? '').trim();
  if (!raw) return '';
  return BEHAVIOR_EMOTION_LABEL_MAP.get(raw.toLowerCase()) || raw;
}

export const UNBOUND_CHARACTER_HINT = '当前会话未绑定角色，请先在「角色与会话」中选择角色。';
export const UNSUPPORTED_BEHAVIOR_API_HINT = '当前服务暂不支持角色行为配置接口，或未找到该角色。';

/**
 * Builds a filesystem-safe `<name>-behavior.json` download filename.
 * @param {unknown} rawName
 * @returns {string}
 */
export function sanitizeFilename(rawName) {
  const cleaned = String(rawName ?? '')
    .trim()
    .replace(/[\\/:*?"<>|\u0000-\u001f\s]+/g, '_')
    .replace(/^[_.-]+|[_.-]+$/g, '');
  return `${cleaned || 'character'}-behavior.json`;
}

export const safeBehaviorFilename = sanitizeFilename;

/**
 * Splits a Chinese/ASCII comma- or enumeration-separated tag string into unique non-empty items.
 * @param {unknown} raw
 * @returns {string[]}
 */
export function parseTagList(raw) {
  if (typeof raw !== 'string') return [];
  /** @type {string[]} */
  const out = [];
  /** @type {Set<string>} */
  const seen = new Set();
  for (const part of raw.split(/[、,，;；\r\n]+/)) {
    const trimmed = part.trim();
    if (!trimmed) continue;
    const key = trimmed.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(trimmed);
  }
  return out;
}

export const parseKeywordList = parseTagList;

/**
 * Formats an array of tag strings using Chinese enumeration commas.
 * @param {unknown} list
 * @returns {string}
 */
export function formatTagList(list) {
  if (!Array.isArray(list)) return '';
  return list
    .map((item) => (typeof item === 'string' ? item.trim() : ''))
    .filter(Boolean)
    .join('、');
}

export const formatKeywordList = formatTagList;

/**
 * Splits StoryEventRule.choices from a string or array without truncating items or count,
 * so live validation and save-time checks can flag > 4 items or > 80-char choices.
 * @param {unknown} raw
 * @returns {string[]}
 */
export function parseRawStoryEventChoices(raw) {
  const parts = Array.isArray(raw)
    ? raw.filter((item) => typeof item === 'string')
    : (typeof raw === 'string' ? raw.split(/[、,，;；\r\n]+/) : []);
  /** @type {string[]} */
  const out = [];
  /** @type {Set<string>} */
  const seen = new Set();
  for (const part of parts) {
    const trimmed = part.trim();
    if (!trimmed) continue;
    const key = trimmed.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(trimmed);
  }
  return out;
}

/**
 * Parses StoryEventRule.choices from either a separated string or an array into
 * 0..4 unique non-empty strings capped at 80 chars each.
 * @param {unknown} raw
 * @returns {string[]}
 */
export function parseStoryEventChoices(raw) {
  const out = [];
  for (const part of parseRawStoryEventChoices(raw)) {
    const trimmed = part.slice(0, MAX_STORY_EVENT_CHOICE_LEN).trim();
    if (!trimmed) continue;
    out.push(trimmed);
    if (out.length >= MAX_STORY_EVENT_CHOICES) break;
  }
  return out;
}

/**
 * Formats StoryEventRule.choices for the guided editor input.
 * @param {unknown} list
 * @returns {string}
 */
export function formatStoryEventChoices(list) {
  return formatTagList(parseStoryEventChoices(list));
}

/**
 * Allocates the smallest unused `<prefix>_N` ID not present in `used`, adding it to `used`.
 * @param {Set<string>} used
 * @param {string} prefix
 * @returns {string}
 */
export function allocateUniqueId(used, prefix) {
  let seq = 1;
  while (used.has(`${prefix}_${seq}`)) seq += 1;
  const next = `${prefix}_${seq}`;
  used.add(next);
  return next;
}

/**
 * Generates the smallest unused slug ID `<prefix>_1`, `<prefix>_2`, ... for a rule list.
 * @param {Array<Record<string, any>>} items
 * @param {string} prefix
 * @returns {string}
 */
export function nextUniqueId(items, prefix) {
  const used = new Set(
    (Array.isArray(items) ? items : [])
      .map((item) => (typeof item?.id === 'string' ? item.id.trim() : ''))
      .filter(Boolean),
  );
  return allocateUniqueId(used, prefix);
}

/**
 * @param {any} value
 * @returns {value is Record<string, any>}
 */
export function isPlainObject(value) {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

/**
 * @param {unknown} value
 * @param {number} fallback
 * @returns {number}
 */
export function toInt(value, fallback) {
  const text = String(value ?? '').trim();
  if (!text) return fallback;
  const num = Number(text);
  return Number.isInteger(num) ? num : fallback;
}

/**
 * Parses an optional integer field: returns `null` when blank/null/undefined,
 * an integer when valid, or the trimmed string otherwise so validation can report it.
 * @param {unknown} value
 * @returns {number | string | null}
 */
export function parseOptionalInt(value) {
  if (value === null || value === undefined || typeof value === 'boolean') {
    return value === true || value === false ? String(value) : null;
  }
  const text = String(value).trim();
  if (!text) return null;
  const num = Number(text);
  return Number.isInteger(num) ? num : text;
}

/**
 * Normalizes a character ID into a positive integer or null.
 * @param {unknown} value
 * @returns {number | null}
 */
export function normalizeCharacterId(value) {
  if (value === null || value === undefined || value === '' || typeof value === 'boolean') return null;
  const num = Number(value);
  return Number.isInteger(num) && num > 0 ? num : null;
}

/**
 * Clones a behavior config while preserving all untouched top-level and item-level fields.
 * @param {Record<string, any> | null | undefined} raw
 * @returns {Record<string, any>}
 */
export function normalizeDraftConfig(raw) {
  const base = isPlainObject(raw) ? JSON.parse(JSON.stringify(raw)) : {};
  if (base.version === undefined || base.version === null || base.version === '') {
    base.version = '1.0';
  }
  base.inherit_default_compliments = base.inherit_default_compliments !== false;
  base.base_turn_points = toInt(base.base_turn_points, 1);
  base.max_turn_points = toInt(base.max_turn_points, 10);
  base.min_turn_points = toInt(base.min_turn_points, -10);
  base.positive_keywords = Array.isArray(base.positive_keywords)
    ? base.positive_keywords.filter(isPlainObject).map((rule) => ({
      ...rule,
      keywords: Array.isArray(rule.keywords) ? rule.keywords.filter((k) => typeof k === 'string') : [],
      delta: toInt(rule.delta, 3),
      reason: typeof rule.reason === 'string' && rule.reason.trim() ? rule.reason.trim() : 'character_preference',
    }))
    : [];
  base.easter_eggs = Array.isArray(base.easter_eggs)
    ? base.easter_eggs.filter(isPlainObject).map((egg) => ({
      ...egg,
      id: typeof egg.id === 'string' ? egg.id : '',
      title: typeof egg.title === 'string' ? egg.title : '',
      triggers: Array.isArray(egg.triggers) ? egg.triggers.filter((k) => typeof k === 'string') : [],
      chinese: typeof egg.chinese === 'string' ? egg.chinese : '',
      japanese: typeof egg.japanese === 'string' ? egg.japanese : '',
      emotion: typeof egg.emotion === 'string' && egg.emotion.trim() ? egg.emotion.trim() : null,
      min_level: toInt(egg.min_level, 1),
      bonus_delta: toInt(egg.bonus_delta, 0),
    }))
    : [];
  base.lore = Array.isArray(base.lore)
    ? base.lore.filter(isPlainObject).map((entry) => ({
      ...entry,
      keywords: Array.isArray(entry.keywords) ? entry.keywords.filter((k) => typeof k === 'string') : [],
      content: typeof entry.content === 'string' ? entry.content : '',
    }))
    : [];
  base.openings = Array.isArray(base.openings)
    ? base.openings.filter(isPlainObject).map((entry) => ({
      ...entry,
      title: typeof entry.title === 'string' ? entry.title : '',
      text: typeof entry.text === 'string' ? entry.text : '',
    }))
    : [];
  base.story_events = Array.isArray(base.story_events)
    ? base.story_events.filter(isPlainObject).map((ev) => {
      const next = {
        ...ev,
        id: typeof ev.id === 'string' ? ev.id : '',
        title: typeof ev.title === 'string' ? ev.title : '',
        min_level: toInt(ev.min_level, 1),
        keywords: Array.isArray(ev.keywords) ? ev.keywords.filter((k) => typeof k === 'string') : [],
        scene: typeof ev.scene === 'string' && ev.scene.trim() ? ev.scene.trim() : null,
        prompt_hint: typeof ev.prompt_hint === 'string' ? ev.prompt_hint : '',
        choices: parseRawStoryEventChoices(ev.choices),
        once: ev.once !== false,
      };
      const maxLv = parseOptionalInt(ev.max_level);
      if (maxLv === null) {
        delete next.max_level;
      } else {
        next.max_level = maxLv;
      }
      return next;
    })
    : [];
  return base;
}

/**
 * Builds a clean BehaviorConfig object from guided mode state, preserving untouched fields.
 * Leaves optional `positive_keywords[].id` as `null` when omitted so id-less rules keep
 * distinct runtime `pos_{idx}` identities and never collide with newly added `rule_N` IDs;
 * allocates unique fallback IDs for required `easter_eggs[].id` and `story_events[].id`.
 * @param {Record<string, any> | null | undefined} draftConfig
 * @returns {Record<string, any>}
 */
export function buildGuidedPayload(draftConfig) {
  const base = normalizeDraftConfig(draftConfig);
  base.positive_keywords = base.positive_keywords.map((rule) => {
    const next = { ...rule };
    const trimmedId = typeof next.id === 'string' ? next.id.trim() : '';
    next.id = trimmedId || null;
    next.keywords = Array.isArray(next.keywords)
      ? next.keywords.map((k) => String(k).trim()).filter(Boolean)
      : parseTagList(next.keywords);
    next.delta = toInt(next.delta, 3);
    next.reason = typeof next.reason === 'string' && next.reason.trim() ? next.reason.trim() : 'character_preference';
    return next;
  });
  const usedEggIds = new Set(
    base.easter_eggs
      .map((egg) => (typeof egg.id === 'string' ? egg.id.trim() : ''))
      .filter(Boolean),
  );
  base.easter_eggs = base.easter_eggs.map((egg) => {
    const next = { ...egg };
    const trimmedId = typeof next.id === 'string' ? next.id.trim() : '';
    next.id = trimmedId || allocateUniqueId(usedEggIds, 'egg');
    next.title = typeof next.title === 'string' ? next.title.trim() : '';
    next.triggers = Array.isArray(next.triggers)
      ? next.triggers.map((k) => String(k).trim()).filter(Boolean)
      : parseTagList(next.triggers);
    next.chinese = typeof next.chinese === 'string' ? next.chinese : '';
    next.japanese = typeof next.japanese === 'string' ? next.japanese : '';
    next.emotion = typeof next.emotion === 'string' && next.emotion.trim() ? next.emotion.trim() : null;
    next.min_level = toInt(next.min_level, 1);
    next.bonus_delta = toInt(next.bonus_delta, 0);
    return next;
  });
  const usedEventIds = new Set(
    base.story_events
      .map((ev) => (typeof ev.id === 'string' ? ev.id.trim() : ''))
      .filter(Boolean),
  );
  base.story_events = base.story_events.map((ev) => {
    const next = { ...ev };
    const trimmedId = typeof next.id === 'string' ? next.id.trim() : '';
    next.id = trimmedId || allocateUniqueId(usedEventIds, 'event');
    next.title = typeof next.title === 'string' ? next.title.trim() : '';
    next.min_level = toInt(next.min_level, 1);
    const maxLv = parseOptionalInt(next.max_level);
    if (maxLv === null) {
      delete next.max_level;
    } else {
      next.max_level = maxLv;
    }
    next.keywords = Array.isArray(next.keywords)
      ? next.keywords.map((k) => String(k).trim()).filter(Boolean)
      : parseTagList(next.keywords);
    next.scene = typeof next.scene === 'string' && next.scene.trim() ? next.scene.trim() : null;
    next.prompt_hint = typeof next.prompt_hint === 'string' ? next.prompt_hint.trim() : '';
    const choices = parseRawStoryEventChoices(next.choices);
    if (choices.length > 0) {
      next.choices = choices;
    } else {
      delete next.choices;
    }
    next.once = next.once !== false;
    return next;
  });
  base.lore = base.lore
    .map((entry) => ({ ...entry, keywords: entry.keywords.map((k) => k.trim()).filter(Boolean), content: entry.content.trim() }))
    .filter((entry) => entry.keywords.length || entry.content);
  base.openings = base.openings
    .map((entry) => ({ ...entry, title: entry.title.trim(), text: entry.text.trim() }))
    .filter((entry) => entry.title || entry.text);
  return base;
}

/**
 * @typedef {{ index: number, field: string, message: string }} StoryEventIssue
 */

/**
 * Single source of truth for StoryEventRule validation matching backend StoryEventRule rules.
 * Empty `id` is allowed here because `buildGuidedPayload` allocates unique fallback IDs on save.
 * @param {unknown} storyEvents
 * @returns {StoryEventIssue[]}
 */
export function validateStoryEvents(storyEvents) {
  /** @type {StoryEventIssue[]} */
  const issues = [];
  if (!Array.isArray(storyEvents)) return issues;
  if (storyEvents.length > MAX_STORY_EVENTS) {
    issues.push({
      index: -1,
      field: 'story_events',
      message: `剧情事件最多 ${MAX_STORY_EVENTS} 条（当前 ${storyEvents.length} 条）`,
    });
  }
  /** @type {Map<string, number>} */
  const seenIds = new Map();

  for (let i = 0; i < storyEvents.length; i += 1) {
    const ev = storyEvents[i];
    if (!isPlainObject(ev)) continue;

    const rawId = typeof ev.id === 'string' ? ev.id.trim() : '';
    if (rawId) {
      if (rawId.length > 64) {
        issues.push({ index: i, field: 'id', message: '事件 ID 不能超过 64 个字符' });
      }
      const prevIdx = seenIds.get(rawId);
      if (prevIdx !== undefined) {
        issues.push({ index: i, field: 'id', message: `事件 ID「${rawId}」与第 ${prevIdx + 1} 张卡片重复` });
      } else {
        seenIds.set(rawId, i);
      }
    }

    const title = typeof ev.title === 'string' ? ev.title.trim() : '';
    if (!title) {
      issues.push({ index: i, field: 'title', message: '事件标题不能为空' });
    } else if (title.length > 100) {
      issues.push({ index: i, field: 'title', message: '事件标题不能超过 100 个字符' });
    }

    const promptHint = typeof ev.prompt_hint === 'string' ? ev.prompt_hint.trim() : '';
    if (!promptHint) {
      issues.push({ index: i, field: 'prompt_hint', message: '剧情导演提示不能为空' });
    } else if (promptHint.length > 300) {
      issues.push({ index: i, field: 'prompt_hint', message: '剧情导演提示不能超过 300 个字符' });
    }

    const minRaw = ev.min_level === undefined || ev.min_level === null ? 1 : parseOptionalInt(ev.min_level);
    const minValid = typeof minRaw === 'number' && minRaw >= 1 && minRaw <= 5;
    if (!minValid) {
      issues.push({ index: i, field: 'min_level', message: '最低好感等级须为 1～5 的整数' });
    }

    const maxRaw = parseOptionalInt(ev.max_level);
    const maxProvided = maxRaw !== null;
    const maxValid = !maxProvided || (typeof maxRaw === 'number' && maxRaw >= 1 && maxRaw <= 5);
    if (!maxValid) {
      issues.push({ index: i, field: 'max_level', message: '最高好感等级须留空或填写 1～5 的整数' });
    }
    if (minValid && maxProvided && maxValid && minRaw > /** @type {number} */ (maxRaw)) {
      issues.push({ index: i, field: 'max_level', message: '最低好感等级不能高于最高好感等级' });
    }

    const keywords = Array.isArray(ev.keywords)
      ? ev.keywords.map((k) => (typeof k === 'string' ? k.trim() : '')).filter(Boolean)
      : parseTagList(ev.keywords);
    if (keywords.length > MAX_STORY_EVENT_KEYWORDS) {
      issues.push({ index: i, field: 'keywords', message: `触发关键词最多 ${MAX_STORY_EVENT_KEYWORDS} 个（当前 ${keywords.length} 个）` });
    }
    const longKw = keywords.find((k) => k.length > MAX_STORY_EVENT_KEYWORD_LEN);
    if (longKw) {
      issues.push({ index: i, field: 'keywords', message: `单个关键词不能超过 ${MAX_STORY_EVENT_KEYWORD_LEN} 个字符` });
    }

    const scene = typeof ev.scene === 'string' ? ev.scene : '';
    if (scene.length > MAX_STORY_EVENT_SCENE_LEN) {
      issues.push({
        index: i,
        field: 'scene',
        message: `限定场景不能超过 ${MAX_STORY_EVENT_SCENE_LEN} 个字符`,
      });
    }

    const choices = parseRawStoryEventChoices(ev.choices);
    if (choices.length === 1) {
      issues.push({ index: i, field: 'choices', message: '玩家选项不能只有 1 项，请留空或填写 2～4 项' });
    } else if (choices.length > MAX_STORY_EVENT_CHOICES) {
      issues.push({ index: i, field: 'choices', message: `玩家选项最多 ${MAX_STORY_EVENT_CHOICES} 项（当前 ${choices.length} 项）` });
    }
    const longChoice = choices.find((c) => c.length > MAX_STORY_EVENT_CHOICE_LEN);
    if (longChoice) {
      issues.push({ index: i, field: 'choices', message: `单个选项不能超过 ${MAX_STORY_EVENT_CHOICE_LEN} 个字符` });
    }
  }

  return issues;
}

/**
 * Validates a built BehaviorConfig draft before save or export.
 * @param {Record<string, any> | null | undefined} config
 * @returns {{ ok: true, config: Record<string, any> } | { ok: false, error: string, issues?: StoryEventIssue[] }}
 */
export function validateBehaviorDraft(config) {
  if (!isPlainObject(config)) {
    return { ok: false, error: '行为配置必须是对象。' };
  }
  const issues = validateStoryEvents(config.story_events);
  if (issues.length > 0) {
    const first = issues[0];
    if (first.index < 0) {
      return {
        ok: false,
        error: `${first.message}（共 ${issues.length} 处待修改）。`,
        issues,
      };
    }
    const ev = Array.isArray(config.story_events) ? config.story_events[first.index] : null;
    const label = (isPlainObject(ev) && typeof ev.title === 'string' && ev.title.trim())
      || (isPlainObject(ev) && typeof ev.id === 'string' && ev.id.trim())
      || `第 ${first.index + 1} 项`;
    return {
      ok: false,
      error: `剧情事件「${label}」：${first.message}（共 ${issues.length} 处待修改）。`,
      issues,
    };
  }
  const problem = validateLore(config.lore) || validateOpenings(config.openings);
  return problem ? { ok: false, error: problem } : { ok: true, config };
}

/**
 * What an opening is called where one is picked: its name, or how it begins.
 * @param {{ title?: string, text?: string }} entry
 */
export function openingLabel(entry) {
  const title = (entry.title || '').trim();
  if (title) return title;
  const text = [...(entry.text || '').replace(/[*_~#]+/g, '').replace(/\s+/g, ' ').trim()];
  return text.length > MAX_OPENING_TITLE_CHARS ? `${text.slice(0, MAX_OPENING_TITLE_CHARS).join('')}…` : text.join('');
}

/**
 * @param {unknown} openings
 * @returns {string} what has to be fixed first, or ''
 */
export function validateOpenings(openings) {
  if (!Array.isArray(openings)) return '';
  if (openings.length > MAX_OPENINGS) return `开场最多 ${MAX_OPENINGS} 个（当前 ${openings.length} 个）。`;
  for (let i = 0; i < openings.length; i += 1) {
    const { title = '', text = '' } = openings[i] || {};
    const label = `第 ${i + 1} 个开场`;
    if (!String(text).trim()) return `${label}还没有内容。`;
    if (String(title).length > MAX_OPENING_TITLE_CHARS) return `${label}的名字不能超过 ${MAX_OPENING_TITLE_CHARS} 个字符。`;
    if (String(text).length > MAX_OPENING_TEXT_CHARS) return `${label}的内容不能超过 ${MAX_OPENING_TEXT_CHARS} 个字符。`;
  }
  return '';
}

/**
 * @param {unknown} lore
 * @returns {string} what has to be fixed first, or ''
 */
export function validateLore(lore) {
  if (!Array.isArray(lore)) return '';
  if (lore.length > MAX_LORE_ENTRIES) return `设定资料最多 ${MAX_LORE_ENTRIES} 条（当前 ${lore.length} 条）。`;
  for (let i = 0; i < lore.length; i += 1) {
    const keywords = Array.isArray(lore[i]?.keywords) ? lore[i].keywords : [];
    const content = typeof lore[i]?.content === 'string' ? lore[i].content : '';
    const label = `设定资料第 ${i + 1} 条${keywords[0] ? `「${keywords[0]}」` : ''}`;
    if (!keywords.length) return `${label}还没有关键词，角色不知道什么时候该想起它。`;
    if (!content.trim()) return `${label}还没有内容。`;
    if (keywords.length > MAX_LORE_KEYWORDS) return `${label}的关键词最多 ${MAX_LORE_KEYWORDS} 个。`;
    if (keywords.some((/** @type {any} */ k) => String(k).length > MAX_LORE_KEYWORD_CHARS)) return `${label}的单个关键词不能超过 ${MAX_LORE_KEYWORD_CHARS} 个字符。`;
    if (content.length > MAX_LORE_CONTENT_CHARS) return `${label}的内容不能超过 ${MAX_LORE_CONTENT_CHARS} 个字符。`;
  }
  return '';
}

/**
 * Parses raw JSON editor text strictly as a JSON object.
 * @param {string} jsonDraftText
 * @returns {{ ok: true, config: Record<string, any> } | { ok: false, error: string }}
 */
export function parseBehaviorJsonDraft(jsonDraftText) {
  try {
    const parsed = JSON.parse(jsonDraftText);
    if (!isPlainObject(parsed)) {
      return { ok: false, error: 'JSON 根节点必须是对象（{ ... }）。' };
    }
    return { ok: true, config: parsed };
  } catch (err) {
    return { ok: false, error: `JSON 格式错误：${err?.message || '请检查括号、引号与逗号'}` };
  }
}

/**
 * Formats an error thrown by requestJson, preserving backend 422 detail strings or Pydantic arrays.
 * @param {any} err
 * @returns {string}
 */
export function extractErrorDetail(err) {
  const detail = err?.data?.detail;
  if (typeof detail === 'string' && detail.trim()) {
    return detail.trim();
  }
  if (Array.isArray(detail) && detail.length > 0) {
    const parts = detail
      .slice(0, 5)
      .map((item) => {
        if (typeof item === 'string') return item;
        const loc = Array.isArray(item?.loc) ? item.loc.filter((p) => p !== 'body').join('.') : '';
        const msg = typeof item?.msg === 'string' ? item.msg : '字段无效';
        return loc ? `${loc}: ${msg}` : msg;
      })
      .filter(Boolean);
    if (parts.length > 0) return `配置校验失败：${parts.join('；')}`;
  }
  return err?.message || '操作失败，请稍后重试。';
}
