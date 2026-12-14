// @ts-check
// Visual Character Behavior Pack Editor controller (lazy-loaded inside #gp-memory).
// Edits basic affection bounds, positive_keywords, easter_eggs, story_events, and raw JSON
// while preserving untouched config fields (negative_keywords, relationship_stages, custom_stages, milestones).
import { requestJson as defaultRequestJson } from '../request.js';

const RESET_CONFIRM_MS = 5000;
export const MAX_BEHAVIOR_JSON_BYTES = 512 * 1024;

/**
 * Builds a filesystem-safe `<name>-behavior.json` download filename.
 * @param {unknown} rawName
 * @returns {string}
 */
export function safeBehaviorFilename(rawName) {
  const cleaned = String(rawName ?? '')
    .trim()
    .replace(/[\\/:*?"<>|\u0000-\u001f\s]+/g, '_')
    .replace(/^[_.-]+|[_.-]+$/g, '');
  return `${cleaned || 'character'}-behavior.json`;
}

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

export const UNBOUND_CHARACTER_HINT = '当前会话未绑定角色，请先在「角色与会话」中选择角色。';
export const UNSUPPORTED_BEHAVIOR_API_HINT = '当前服务暂不支持角色行为配置接口，或未找到该角色。';

/**
 * Splits a Chinese/ASCII comma- or enumeration-separated keyword string into unique non-empty keywords.
 * @param {unknown} raw
 * @returns {string[]}
 */
export function parseKeywordList(raw) {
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

/**
 * @param {unknown} list
 * @returns {string}
 */
export function formatKeywordList(list) {
  if (!Array.isArray(list)) return '';
  return list
    .map((item) => (typeof item === 'string' ? item.trim() : ''))
    .filter(Boolean)
    .join('、');
}

/**
 * Allocates the smallest unused `<prefix>_N` ID not present in `used`, adding it to `used`.
 * @param {Set<string>} used
 * @param {string} prefix
 * @returns {string}
 */
function allocateUniqueId(used, prefix) {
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
function isPlainObject(value) {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

/**
 * @param {unknown} value
 * @param {number} fallback
 * @returns {number}
 */
function toInt(value, fallback) {
  const text = String(value ?? '').trim();
  if (!text) return fallback;
  const num = Number(text);
  return Number.isInteger(num) ? num : fallback;
}

/**
 * Clones a behavior config while preserving all untouched top-level and item-level fields.
 * @param {Record<string, any> | null | undefined} raw
 * @returns {Record<string, any>}
 */
function normalizeDraftConfig(raw) {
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
  base.story_events = Array.isArray(base.story_events)
    ? base.story_events.filter(isPlainObject).map((ev) => ({
      ...ev,
      id: typeof ev.id === 'string' ? ev.id : '',
      title: typeof ev.title === 'string' ? ev.title : '',
      min_level: toInt(ev.min_level, 1),
      keywords: Array.isArray(ev.keywords) ? ev.keywords.filter((k) => typeof k === 'string') : [],
      scene: typeof ev.scene === 'string' && ev.scene.trim() ? ev.scene.trim() : null,
      prompt_hint: typeof ev.prompt_hint === 'string' ? ev.prompt_hint : '',
      once: ev.once !== false,
    }))
    : [];
  return base;
}

/**
 * Formats an error thrown by requestJson, preserving backend 422 detail strings or Pydantic arrays.
 * @param {any} err
 * @returns {string}
 */
function formatBehaviorError(err) {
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

/**
 * Normalizes a character ID into a positive integer or null.
 * @param {unknown} value
 * @returns {number | null}
 */
function normalizeCharacterId(value) {
  if (value === null || value === undefined || value === '' || typeof value === 'boolean') return null;
  const num = Number(value);
  return Number.isInteger(num) && num > 0 ? num : null;
}

/**
 * @param {{
 *   detailsEl: HTMLDetailsElement | any,
 *   bodyEl: HTMLElement | any,
 *   getCharacterId: () => number | string | null | undefined,
 *   getCharacterName?: () => string | null | undefined,
 *   requestJson?: typeof defaultRequestJson,
 *   showToast?: (message: string, kind?: string) => void,
 * }} options
 */
export function createBehaviorSettings({
  detailsEl,
  bodyEl,
  getCharacterId,
  getCharacterName = () => '',
  requestJson = defaultRequestJson,
  showToast = () => {},
}) {
  const doc = bodyEl?.ownerDocument || detailsEl?.ownerDocument || globalThis.document;
  let disposed = false;
  let loadGeneration = 0;
  /** @type {AbortController | null} */
  let loadController = null;
  /** @type {number | null} */
  let loadedCharacterId = null;
  let characterName = '';
  let source = 'default';
  let writable = false;
  /** @type {string | null} */
  let validationWarning = null;
  /** @type {Record<string, any> | null} */
  let draftConfig = null;
  let jsonMode = false;
  let jsonDraftText = '';
  let dirty = false;
  let busy = false;
  let errorText = '';
  let resetConfirmArmed = false;
  /** @type {ReturnType<typeof setTimeout> | null} */
  let resetConfirmTimer = null;
  /** @type {HTMLElement | null} */
  let errorEl = null;

  const isOpen = () => Boolean(detailsEl && detailsEl.open);

  function disarmResetConfirm() {
    if (resetConfirmTimer !== null) {
      clearTimeout(resetConfirmTimer);
      resetConfirmTimer = null;
    }
    resetConfirmArmed = false;
  }

  function resetInFlight({ rerender = true } = {}) {
    const wasBusy = busy;
    busy = false;
    disarmResetConfirm();
    loadGeneration += 1;
    loadController?.abort();
    loadController = null;
    if (rerender && wasBusy && !disposed && draftConfig && isOpen()) {
      render();
    }
  }

  function cancelLoad() {
    resetInFlight({ rerender: true });
  }

  function setError(message) {
    errorText = message || '';
    if (errorEl) {
      errorEl.textContent = errorText;
      errorEl.classList.toggle('hidden', !errorText);
    }
  }

  function renderNotice(text, { isError = false, allowRetry = false } = {}) {
    if (!bodyEl || !doc) return;
    disarmResetConfirm();
    errorEl = null;
    bodyEl.innerHTML = '';
    const box = doc.createElement('p');
    box.className = isError ? 'settings-error' : 'memory-empty';
    box.textContent = text;
    bodyEl.appendChild(box);
    if (allowRetry) {
      const bar = doc.createElement('div');
      bar.className = 'status-card-act';
      const retryBtn = doc.createElement('button');
      retryBtn.type = 'button';
      retryBtn.className = 'btn ghost';
      retryBtn.setAttribute('data-behavior-action', 'retry');
      retryBtn.textContent = '重试';
      retryBtn.addEventListener('click', () => { void load(); });
      bar.appendChild(retryBtn);
      bodyEl.appendChild(bar);
    }
  }

  /**
   * @param {string} labelText
   * @param {HTMLElement} control
   */
  function makeField(labelText, control) {
    const wrap = doc.createElement('div');
    wrap.className = 'field';
    const label = doc.createElement('label');
    label.textContent = labelText;
    wrap.append(label, control);
    return wrap;
  }

  /**
   * @param {string} value
   * @param {Record<string, any>} attrs
   * @param {(next: string) => void} onChange
   */
  function makeTextInput(value, attrs, onChange) {
    const input = doc.createElement('input');
    input.type = 'text';
    input.value = value;
    input.disabled = !writable || busy;
    for (const [k, v] of Object.entries(attrs)) {
      if (v !== undefined && v !== null) input.setAttribute(k, String(v));
    }
    const sync = () => { dirty = true; setError(''); onChange(input.value); };
    input.addEventListener('input', sync);
    input.addEventListener('change', sync);
    return input;
  }

  /**
   * @param {number} value
   * @param {{ min?: number, max?: number, [key: string]: any }} attrs
   * @param {(raw: string) => void} onChange
   */
  function makeNumberInput(value, attrs, onChange) {
    const input = doc.createElement('input');
    input.type = 'number';
    input.step = '1';
    input.value = String(value);
    input.disabled = !writable || busy;
    for (const [k, v] of Object.entries(attrs)) {
      if (v !== undefined && v !== null) input.setAttribute(k, String(v));
    }
    const sync = () => { dirty = true; setError(''); onChange(input.value); };
    input.addEventListener('input', sync);
    input.addEventListener('change', sync);
    return input;
  }

  /**
   * @param {string} value
   * @param {Record<string, any>} attrs
   * @param {(next: string) => void} onChange
   */
  function makeTextarea(value, attrs, onChange) {
    const ta = doc.createElement('textarea');
    ta.value = value;
    ta.disabled = !writable || busy;
    for (const [k, v] of Object.entries(attrs)) {
      if (v !== undefined && v !== null) ta.setAttribute(k, String(v));
    }
    const sync = () => { dirty = true; setError(''); onChange(ta.value); };
    ta.addEventListener('input', sync);
    ta.addEventListener('change', sync);
    return ta;
  }

  /**
   * @param {boolean} checked
   * @param {string} text
   * @param {string} attrName
   * @param {string} attrValue
   * @param {(next: boolean) => void} onChange
   */
  function makeCheckbox(checked, text, attrName, attrValue, onChange) {
    const label = doc.createElement('label');
    label.className = 'check-line';
    const input = doc.createElement('input');
    input.type = 'checkbox';
    input.checked = Boolean(checked);
    input.disabled = !writable || busy;
    input.setAttribute(attrName, attrValue);
    input.addEventListener('change', () => {
      dirty = true;
      setError('');
      onChange(Boolean(input.checked));
    });
    const span = doc.createElement('span');
    span.textContent = text;
    label.append(input, span);
    return label;
  }

  /**
   * Builds a clean BehaviorConfig object from guided mode state, preserving untouched fields.
   * Leaves optional `positive_keywords[].id` as `null` when omitted so id-less rules keep
   * distinct runtime `pos_{idx}` identities and never collide with newly added `rule_N` IDs;
   * allocates unique fallback IDs for required `easter_eggs[].id` and `story_events[].id`.
   * @returns {Record<string, any>}
   */
  function buildGuidedPayload() {
    const base = normalizeDraftConfig(draftConfig);
    base.positive_keywords = base.positive_keywords.map((rule) => {
      const next = { ...rule };
      const trimmedId = typeof next.id === 'string' ? next.id.trim() : '';
      next.id = trimmedId || null;
      next.keywords = Array.isArray(next.keywords)
        ? next.keywords.map((k) => String(k).trim()).filter(Boolean)
        : parseKeywordList(next.keywords);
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
        : parseKeywordList(next.triggers);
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
      next.keywords = Array.isArray(next.keywords)
        ? next.keywords.map((k) => String(k).trim()).filter(Boolean)
        : parseKeywordList(next.keywords);
      next.scene = typeof next.scene === 'string' && next.scene.trim() ? next.scene.trim() : null;
      next.prompt_hint = typeof next.prompt_hint === 'string' ? next.prompt_hint.trim() : '';
      next.once = next.once !== false;
      return next;
    });
    return base;
  }

  /**
   * Parses raw JSON editor text strictly as a JSON object.
   * @returns {{ ok: true, config: Record<string, any> } | { ok: false, error: string }}
   */
  function parseJsonDraft() {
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

  function toggleMode() {
    if (busy || !draftConfig) return;
    if (!jsonMode) {
      draftConfig = buildGuidedPayload();
      jsonDraftText = JSON.stringify(draftConfig, null, 2);
      jsonMode = true;
      errorText = '';
      render();
      return;
    }
    const parsed = parseJsonDraft();
    if (!parsed.ok) {
      setError(parsed.error);
      return;
    }
    draftConfig = normalizeDraftConfig(parsed.config);
    jsonMode = false;
    errorText = '';
    render();
  }

  /**
   * Builds the current draft BehaviorConfig from either JSON mode or guided mode.
   * @returns {{ ok: true, config: Record<string, any> } | { ok: false, error: string }}
   */
  function buildDraftConfig() {
    if (!draftConfig) return { ok: false, error: '当前没有可导出的行为配置。' };
    if (jsonMode) return parseJsonDraft();
    return { ok: true, config: buildGuidedPayload() };
  }

  function handleExport() {
    if (busy || !draftConfig) return;
    const built = buildDraftConfig();
    if (!built.ok) {
      setError(built.error);
      showToast(built.error, 'error');
      return;
    }
    const content = `${JSON.stringify(built.config, null, 2)}\n`;
    const filename = safeBehaviorFilename(characterName || getCharacterName?.());
    try {
      const url = URL.createObjectURL(new Blob([content], { type: 'application/json;charset=utf-8' }));
      const link = doc.createElement('a');
      link.href = url;
      link.download = filename;
      doc.body?.appendChild?.(link);
      link.click();
      link.remove?.();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      showToast('已导出角色行为配置 JSON', 'success');
    } catch (err) {
      const msg = `导出失败：${err?.message || '请稍后重试'}`;
      setError(msg);
      showToast(msg, 'error');
    }
  }

  /** @param {File | { size?: number, text?: () => Promise<string> } | null | undefined} file */
  async function handleImportFile(file) {
    if (!file || !writable || busy || disposed) return;
    const sizeErr = '导入失败：行为配置文件不能超过 512 KiB。';
    if (typeof file.size === 'number' && file.size > MAX_BEHAVIOR_JSON_BYTES) {
      setError(sizeErr);
      showToast(sizeErr, 'error');
      return;
    }
    const gen = loadGeneration;
    let raw = '';
    try {
      raw = typeof file.text === 'function' ? await file.text() : String(file);
    } catch (err) {
      if (disposed || gen !== loadGeneration) return;
      const msg = `导入失败：无法读取文件（${err?.message || '未知错误'}）。`;
      setError(msg);
      showToast(msg, 'error');
      return;
    }
    if (disposed || gen !== loadGeneration) return;
    if (new TextEncoder().encode(raw).byteLength > MAX_BEHAVIOR_JSON_BYTES) {
      setError(sizeErr);
      showToast(sizeErr, 'error');
      return;
    }
    let parsed;
    try {
      parsed = JSON.parse(raw);
    } catch (err) {
      const msg = `导入失败：JSON 格式无效（${err?.message || '请检查文件内容'}）。`;
      setError(msg);
      showToast(msg, 'error');
      return;
    }
    if (!isPlainObject(parsed)) {
      const msg = '导入失败：JSON 根节点必须是对象（{ ... }）。';
      setError(msg);
      showToast(msg, 'error');
      return;
    }
    disarmResetConfirm();
    draftConfig = normalizeDraftConfig(parsed);
    jsonDraftText = JSON.stringify(draftConfig, null, 2);
    dirty = true;
    errorText = '';
    render();
    showToast('已导入行为配置草稿，请核对后点击「保存至角色包」', 'info');
  }

  async function handleSave() {
    if (busy || !writable || !loadedCharacterId || !draftConfig) return;
    const built = buildDraftConfig();
    if (!built.ok) {
      setError(built.error);
      return;
    }
    const payload = built.config;

    disarmResetConfirm();
    const gen = loadGeneration;
    const targetId = loadedCharacterId;
    busy = true;
    errorText = '';
    render();

    try {
      const res = await requestJson(`/api/characters/${encodeURIComponent(String(targetId))}/behavior`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (disposed || gen !== loadGeneration) return;
      characterName = res?.character_name || characterName;
      source = res?.source || 'pack';
      writable = res?.writable !== false;
      validationWarning = res?.validation_warning || null;
      draftConfig = normalizeDraftConfig(res?.config || payload);
      if (jsonMode) jsonDraftText = JSON.stringify(draftConfig, null, 2);
      dirty = false;
      busy = false;
      errorText = '';
      render();
      showToast('已保存角色行为配置到角色包', 'success');
    } catch (err) {
      if (disposed || gen !== loadGeneration || err?.name === 'AbortError') return;
      busy = false;
      errorText = formatBehaviorError(err);
      render();
    }
  }

  async function handleReset() {
    if (busy || !writable || !loadedCharacterId) return;
    if (!resetConfirmArmed) {
      resetConfirmArmed = true;
      resetConfirmTimer = setTimeout(() => {
        resetConfirmTimer = null;
        if (!resetConfirmArmed || disposed) return;
        resetConfirmArmed = false;
        render();
      }, RESET_CONFIRM_MS);
      render();
      return;
    }

    disarmResetConfirm();
    const gen = loadGeneration;
    const targetId = loadedCharacterId;
    busy = true;
    errorText = '';
    render();

    try {
      const res = await requestJson(`/api/characters/${encodeURIComponent(String(targetId))}/behavior`, {
        method: 'DELETE',
      });
      if (disposed || gen !== loadGeneration) return;
      characterName = res?.character_name || characterName;
      source = res?.source || 'default';
      writable = res?.writable !== false;
      validationWarning = res?.validation_warning || null;
      draftConfig = normalizeDraftConfig(res?.config);
      if (jsonMode) jsonDraftText = JSON.stringify(draftConfig, null, 2);
      dirty = false;
      busy = false;
      errorText = '';
      render();
      showToast(res?.removed === false ? '当前已是默认行为配置' : '已恢复默认行为配置', 'success');
    } catch (err) {
      if (disposed || gen !== loadGeneration || err?.name === 'AbortError') return;
      busy = false;
      errorText = formatBehaviorError(err);
      render();
    }
  }

  function renderBasicSection(config) {
    const card = doc.createElement('section');
    card.className = 'rel-card';
    const heading = doc.createElement('div');
    heading.className = 'memory-layer-heading';
    const title = doc.createElement('h5');
    title.className = 'memory-layer-title';
    title.textContent = '基础好感设置';
    heading.appendChild(title);
    card.appendChild(heading);

    card.appendChild(makeCheckbox(
      config.inherit_default_compliments !== false,
      '继承默认夸奖关键词（可爱、谢谢你、喜欢你等）',
      'data-behavior-field',
      'inherit_default_compliments',
      (checked) => { config.inherit_default_compliments = checked; },
    ));

    const row = doc.createElement('div');
    row.className = 'field-row-2';
    row.appendChild(makeField(
      '每轮基础好感 (0~10)',
      makeNumberInput(config.base_turn_points, {
        min: 0, max: 10, 'data-behavior-field': 'base_turn_points',
      }, (raw) => { config.base_turn_points = toInt(raw, config.base_turn_points); }),
    ));
    row.appendChild(makeField(
      '单轮好感上限 (1~30)',
      makeNumberInput(config.max_turn_points, {
        min: 1, max: 30, 'data-behavior-field': 'max_turn_points',
      }, (raw) => { config.max_turn_points = toInt(raw, config.max_turn_points); }),
    ));
    card.appendChild(row);
    card.appendChild(makeField(
      '单轮好感下限 (-30~0)',
      makeNumberInput(config.min_turn_points, {
        min: -30, max: 0, 'data-behavior-field': 'min_turn_points',
      }, (raw) => { config.min_turn_points = toInt(raw, config.min_turn_points); }),
    ));
    return card;
  }

  function renderSectionHeader(titleText, count, addAction, addLabel, onAdd) {
    const heading = doc.createElement('div');
    heading.className = 'memory-layer-heading';
    const left = doc.createElement('div');
    left.className = 'rel-stage';
    const title = doc.createElement('h5');
    title.className = 'memory-layer-title';
    title.textContent = titleText;
    const countEl = doc.createElement('span');
    countEl.className = 'memory-layer-count';
    countEl.textContent = `${count} 条`;
    left.append(title, countEl);

    const addBtn = doc.createElement('button');
    addBtn.type = 'button';
    addBtn.className = 'memory-act';
    addBtn.textContent = addLabel;
    addBtn.disabled = !writable || busy;
    addBtn.setAttribute('data-behavior-action', addAction);
    addBtn.addEventListener('click', () => {
      if (!writable || busy) return;
      dirty = true;
      setError('');
      onAdd();
      render();
    });
    heading.append(left, addBtn);
    return heading;
  }

  function renderPositiveSection(config) {
    const section = doc.createElement('section');
    section.className = 'memory-layer-group';
    section.appendChild(renderSectionHeader(
      '喜好关键词',
      config.positive_keywords.length,
      'add-positive',
      '+ 添加规则',
      () => {
        config.positive_keywords.push({
          id: nextUniqueId(config.positive_keywords, 'rule'),
          keywords: [],
          delta: 3,
          reason: 'character_preference',
        });
      },
    ));

    if (!config.positive_keywords.length) {
      const empty = doc.createElement('p');
      empty.className = 'memory-panel-note';
      empty.textContent = '暂无自定义喜好关键词规则。';
      section.appendChild(empty);
      return section;
    }

    const list = doc.createElement('div');
    list.className = 'memory-list';
    config.positive_keywords.forEach((rule, idx) => {
      const card = doc.createElement('div');
      card.className = 'rel-card';
      card.setAttribute('data-behavior-rule', 'positive');
      card.setAttribute('data-index', String(idx));

      const head = doc.createElement('div');
      head.className = 'rel-head';
      const badge = doc.createElement('span');
      badge.className = 'rel-lv';
      badge.textContent = (typeof rule.id === 'string' && rule.id.trim()) ? rule.id.trim() : `规则 #${idx + 1}`;
      const delBtn = doc.createElement('button');
      delBtn.type = 'button';
      delBtn.className = 'memory-del';
      delBtn.textContent = '删除';
      delBtn.disabled = !writable || busy;
      delBtn.setAttribute('data-behavior-action', 'remove-positive');
      delBtn.setAttribute('data-index', String(idx));
      delBtn.addEventListener('click', () => {
        if (!writable || busy) return;
        dirty = true;
        config.positive_keywords.splice(idx, 1);
        render();
      });
      head.append(badge, delBtn);
      card.appendChild(head);

      card.appendChild(makeField(
        '关键词（用 、 或 , 分隔）',
        makeTextInput(formatKeywordList(rule.keywords), {
          placeholder: '如：星光咖啡馆、女仆装、红茶',
          'data-rule-field': 'keywords',
        }, (val) => { rule.keywords = parseKeywordList(val); }),
      ));

      const row = doc.createElement('div');
      row.className = 'field-row-2';
      row.appendChild(makeField(
        '好感加成 (+1~+20)',
        makeNumberInput(rule.delta, {
          min: 1, max: 20, 'data-rule-field': 'delta',
        }, (raw) => { rule.delta = toInt(raw, rule.delta); }),
      ));
      row.appendChild(makeField(
        '触发原因（可选）',
        makeTextInput(rule.reason || '', {
          placeholder: 'character_preference',
          'data-rule-field': 'reason',
        }, (val) => { rule.reason = val.trim(); }),
      ));
      card.appendChild(row);
      list.appendChild(card);
    });
    section.appendChild(list);
    return section;
  }

  function renderEasterEggsSection(config) {
    const section = doc.createElement('section');
    section.className = 'memory-layer-group';
    section.appendChild(renderSectionHeader(
      '彩蛋回复',
      config.easter_eggs.length,
      'add-egg',
      '+ 添加彩蛋',
      () => {
        config.easter_eggs.push({
          id: nextUniqueId(config.easter_eggs, 'egg'),
          title: '',
          triggers: [],
          chinese: '',
          japanese: '',
          emotion: null,
          min_level: 1,
          bonus_delta: 0,
        });
      },
    ));

    if (!config.easter_eggs.length) {
      const empty = doc.createElement('p');
      empty.className = 'memory-panel-note';
      empty.textContent = '暂无彩蛋回复配置。';
      section.appendChild(empty);
      return section;
    }

    const list = doc.createElement('div');
    list.className = 'memory-list';
    config.easter_eggs.forEach((egg, idx) => {
      const card = doc.createElement('div');
      card.className = 'rel-card';
      card.setAttribute('data-behavior-rule', 'egg');
      card.setAttribute('data-index', String(idx));

      const head = doc.createElement('div');
      head.className = 'rel-head';
      const badge = doc.createElement('span');
      badge.className = 'rel-lv';
      badge.textContent = egg.id || `egg_${idx + 1}`;
      const delBtn = doc.createElement('button');
      delBtn.type = 'button';
      delBtn.className = 'memory-del';
      delBtn.textContent = '删除';
      delBtn.disabled = !writable || busy;
      delBtn.setAttribute('data-behavior-action', 'remove-egg');
      delBtn.setAttribute('data-index', String(idx));
      delBtn.addEventListener('click', () => {
        if (!writable || busy) return;
        dirty = true;
        config.easter_eggs.splice(idx, 1);
        render();
      });
      head.append(badge, delBtn);
      card.appendChild(head);

      const topRow = doc.createElement('div');
      topRow.className = 'field-row-2';
      topRow.appendChild(makeField(
        '彩蛋标题',
        makeTextInput(egg.title || '', {
          placeholder: '例如：秘密爱好',
          'data-rule-field': 'title',
        }, (val) => { egg.title = val; }),
      ));
      topRow.appendChild(makeField(
        '触发词（用 、 或 , 分隔）',
        makeTextInput(formatKeywordList(egg.triggers), {
          placeholder: '如：女仆装、穿女仆装',
          'data-rule-field': 'triggers',
        }, (val) => { egg.triggers = parseKeywordList(val); }),
      ));
      card.appendChild(topRow);

      card.appendChild(makeField(
        '中文台词',
        makeTextarea(egg.chinese || '', {
          rows: 2,
          placeholder: '触发彩蛋时的中文回复内容…',
          'data-rule-field': 'chinese',
        }, (val) => { egg.chinese = val; }),
      ));
      card.appendChild(makeField(
        '日语台词',
        makeTextarea(egg.japanese || '', {
          rows: 2,
          placeholder: '触发彩蛋时的日语配音文本…',
          'data-rule-field': 'japanese',
        }, (val) => { egg.japanese = val; }),
      ));

      const emotionSelect = doc.createElement('select');
      emotionSelect.disabled = !writable || busy;
      emotionSelect.setAttribute('data-rule-field', 'emotion');
      const currentEmotion = typeof egg.emotion === 'string' ? egg.emotion : '';
      const options = [...BEHAVIOR_EMOTION_OPTIONS];
      if (currentEmotion && !options.some(([v]) => v === currentEmotion)) {
        options.push([currentEmotion, currentEmotion]);
      }
      for (const [val, label] of options) {
        const opt = doc.createElement('option');
        opt.value = val;
        opt.textContent = label;
        opt.selected = val === currentEmotion;
        emotionSelect.appendChild(opt);
      }
      emotionSelect.value = currentEmotion;
      emotionSelect.addEventListener('change', () => {
        dirty = true;
        setError('');
        egg.emotion = emotionSelect.value ? emotionSelect.value : null;
      });

      const metaRow = doc.createElement('div');
      metaRow.className = 'field-row-2';
      metaRow.appendChild(makeField('情绪', emotionSelect));
      metaRow.appendChild(makeField(
        '最低好感等级 (1~5)',
        makeNumberInput(egg.min_level ?? 1, {
          min: 1, max: 5, 'data-rule-field': 'min_level',
        }, (raw) => { egg.min_level = toInt(raw, egg.min_level ?? 1); }),
      ));
      card.appendChild(metaRow);

      card.appendChild(makeField(
        '额外好感加成 (0~20)',
        makeNumberInput(egg.bonus_delta ?? 0, {
          min: 0, max: 20, 'data-rule-field': 'bonus_delta',
        }, (raw) => { egg.bonus_delta = toInt(raw, egg.bonus_delta ?? 0); }),
      ));
      list.appendChild(card);
    });
    section.appendChild(list);
    return section;
  }

  function renderStoryEventsSection(config) {
    const section = doc.createElement('section');
    section.className = 'memory-layer-group';
    section.appendChild(renderSectionHeader(
      '剧情事件',
      config.story_events.length,
      'add-event',
      '+ 添加事件',
      () => {
        config.story_events.push({
          id: nextUniqueId(config.story_events, 'event'),
          title: '',
          min_level: 1,
          keywords: [],
          scene: null,
          prompt_hint: '',
          once: true,
        });
      },
    ));

    if (!config.story_events.length) {
      const empty = doc.createElement('p');
      empty.className = 'memory-panel-note';
      empty.textContent = '暂无剧情事件配置。';
      section.appendChild(empty);
      return section;
    }

    const list = doc.createElement('div');
    list.className = 'memory-list';
    config.story_events.forEach((ev, idx) => {
      const card = doc.createElement('div');
      card.className = 'rel-card';
      card.setAttribute('data-behavior-rule', 'event');
      card.setAttribute('data-index', String(idx));

      const head = doc.createElement('div');
      head.className = 'rel-head';
      const badge = doc.createElement('span');
      badge.className = 'rel-lv';
      badge.textContent = ev.id || `event_${idx + 1}`;
      const delBtn = doc.createElement('button');
      delBtn.type = 'button';
      delBtn.className = 'memory-del';
      delBtn.textContent = '删除';
      delBtn.disabled = !writable || busy;
      delBtn.setAttribute('data-behavior-action', 'remove-event');
      delBtn.setAttribute('data-index', String(idx));
      delBtn.addEventListener('click', () => {
        if (!writable || busy) return;
        dirty = true;
        config.story_events.splice(idx, 1);
        render();
      });
      head.append(badge, delBtn);
      card.appendChild(head);

      const topRow = doc.createElement('div');
      topRow.className = 'field-row-2';
      topRow.appendChild(makeField(
        '事件标题',
        makeTextInput(ev.title || '', {
          placeholder: '例如：雨夜谈心',
          'data-rule-field': 'title',
        }, (val) => { ev.title = val; }),
      ));
      topRow.appendChild(makeField(
        '最低好感等级 (1~5)',
        makeNumberInput(ev.min_level ?? 1, {
          min: 1, max: 5, 'data-rule-field': 'min_level',
        }, (raw) => { ev.min_level = toInt(raw, ev.min_level ?? 1); }),
      ));
      card.appendChild(topRow);

      const condRow = doc.createElement('div');
      condRow.className = 'field-row-2';
      condRow.appendChild(makeField(
        '触发关键词（可选，用 、 或 , 分隔）',
        makeTextInput(formatKeywordList(ev.keywords), {
          placeholder: '如：下雨、雨伞',
          'data-rule-field': 'keywords',
        }, (val) => { ev.keywords = parseKeywordList(val); }),
      ));
      condRow.appendChild(makeField(
        '限定场景（可选）',
        makeTextInput(ev.scene || '', {
          placeholder: '如：cafe/park',
          'data-rule-field': 'scene',
        }, (val) => { ev.scene = val.trim() || null; }),
      ));
      card.appendChild(condRow);

      card.appendChild(makeField(
        '剧情导演提示 (prompt_hint)',
        makeTextarea(ev.prompt_hint || '', {
          rows: 2,
          placeholder: '触发时注入给大模型的剧情引导说明…',
          'data-rule-field': 'prompt_hint',
        }, (val) => { ev.prompt_hint = val; }),
      ));

      card.appendChild(makeCheckbox(
        ev.once !== false,
        '仅触发一次（once）',
        'data-rule-field',
        'once',
        (checked) => { ev.once = checked; },
      ));
      list.appendChild(card);
    });
    section.appendChild(list);
    return section;
  }

  function render() {
    if (!bodyEl || !doc || !draftConfig) return;
    bodyEl.innerHTML = '';

    const container = doc.createElement('div');
    container.className = 'memory-list';

    // Header: character name + source badge + JSON mode toggle
    const head = doc.createElement('div');
    head.className = 'rel-head';
    const titleWrap = doc.createElement('div');
    titleWrap.className = 'rel-stage';
    const nameEl = doc.createElement('strong');
    nameEl.textContent = characterName || getCharacterName?.() || '当前角色';
    const meta = BEHAVIOR_SOURCE_META[source] || BEHAVIOR_SOURCE_META.default;
    const badge = doc.createElement('span');
    badge.className = `badge-status-pill ${meta.pillClass}`;
    badge.setAttribute('data-behavior-source', source);
    badge.textContent = meta.label;
    titleWrap.append(nameEl, badge);

    const modeBtn = doc.createElement('button');
    modeBtn.type = 'button';
    modeBtn.className = `memory-layer-pill${jsonMode ? ' is-active' : ''}`;
    modeBtn.setAttribute('data-behavior-action', 'toggle-mode');
    modeBtn.setAttribute('aria-pressed', String(jsonMode));
    modeBtn.textContent = jsonMode ? '返回引导编辑' : '高级 JSON 模式';
    modeBtn.disabled = busy;
    modeBtn.addEventListener('click', toggleMode);
    head.append(titleWrap, modeBtn);
    container.appendChild(head);

    if (validationWarning) {
      const warn = doc.createElement('div');
      warn.className = 'settings-note';
      warn.setAttribute('data-behavior-warning', 'true');
      const strong = doc.createElement('strong');
      strong.textContent = '现有 behavior.json 校验异常，已回退默认行为';
      const p = doc.createElement('p');
      p.textContent = validationWarning;
      warn.append(strong, p);
      container.appendChild(warn);
    }

    if (!writable) {
      const note = doc.createElement('div');
      note.className = 'settings-note';
      note.setAttribute('data-behavior-readonly', 'true');
      const strong = doc.createElement('strong');
      strong.textContent = '只读模式（自定义音色）';
      const p = doc.createElement('p');
      p.textContent = '该音色未关联本地角色包目录，仅可查看默认行为，无法保存或重置。';
      note.append(strong, p);
      container.appendChild(note);
    }

    const errNode = doc.createElement('p');
    errNode.className = `settings-error${errorText ? '' : ' hidden'}`;
    errNode.setAttribute('role', 'status');
    errNode.setAttribute('data-behavior-error', 'true');
    errNode.textContent = errorText;
    errorEl = errNode;
    container.appendChild(errNode);

    if (jsonMode) {
      const jsonCard = doc.createElement('div');
      jsonCard.className = 'rel-card';
      const ta = makeTextarea(jsonDraftText, {
        rows: 14,
        class: 'font-mono',
        spellcheck: 'false',
        'data-behavior-field': 'raw_json',
      }, (val) => { jsonDraftText = val; });
      ta.className = 'font-mono';
      jsonCard.appendChild(makeField(
        '完整 behavior.json（支持编辑 negative_keywords、relationship_stages、milestones 等全部字段）',
        ta,
      ));
      container.appendChild(jsonCard);
    } else {
      container.appendChild(renderBasicSection(draftConfig));
      container.appendChild(renderPositiveSection(draftConfig));
      container.appendChild(renderEasterEggsSection(draftConfig));
      container.appendChild(renderStoryEventsSection(draftConfig));
    }

    const actions = doc.createElement('div');
    actions.className = 'status-card-act';
    const saveBtn = doc.createElement('button');
    saveBtn.type = 'button';
    saveBtn.className = 'btn primary';
    saveBtn.setAttribute('data-behavior-action', 'save');
    saveBtn.textContent = busy ? '处理中…' : '保存至角色包';
    saveBtn.disabled = !writable || busy;
    saveBtn.addEventListener('click', () => { void handleSave(); });

    const resetBtn = doc.createElement('button');
    resetBtn.type = 'button';
    resetBtn.className = `btn ghost danger${resetConfirmArmed ? ' si-del-confirm' : ''}`;
    resetBtn.setAttribute('data-behavior-action', 'reset');
    resetBtn.textContent = resetConfirmArmed ? '确认恢复默认' : '恢复默认';
    resetBtn.disabled = !writable || busy;
    resetBtn.addEventListener('click', () => { void handleReset(); });

    const exportBtn = doc.createElement('button');
    exportBtn.type = 'button';
    exportBtn.className = 'btn ghost';
    exportBtn.setAttribute('data-behavior-action', 'export');
    exportBtn.textContent = '导出 JSON';
    exportBtn.disabled = busy;
    exportBtn.addEventListener('click', handleExport);

    const importInput = doc.createElement('input');
    importInput.type = 'file';
    importInput.accept = '.json,application/json';
    importInput.hidden = true;
    importInput.setAttribute('data-behavior-field', 'import_file');
    importInput.addEventListener('change', () => {
      const file = importInput.files?.[0];
      importInput.value = '';
      if (file) void handleImportFile(file);
    });

    const importBtn = doc.createElement('button');
    importBtn.type = 'button';
    importBtn.className = 'btn ghost';
    importBtn.setAttribute('data-behavior-action', 'import');
    importBtn.textContent = '导入 JSON';
    importBtn.disabled = !writable || busy;
    importBtn.addEventListener('click', () => {
      if (!writable || busy) return;
      importInput.value = '';
      importInput.click();
    });

    actions.append(saveBtn, resetBtn, exportBtn, importBtn, importInput);
    container.appendChild(actions);
    bodyEl.appendChild(container);
  }

  async function load() {
    if (disposed || !detailsEl || !bodyEl || !isOpen()) return;
    resetInFlight({ rerender: false });
    const gen = loadGeneration;
    const charId = normalizeCharacterId(getCharacterId?.());
    loadedCharacterId = charId;
    draftConfig = null;
    jsonMode = false;
    jsonDraftText = '';
    dirty = false;
    busy = false;
    errorText = '';
    validationWarning = null;

    if (charId === null) {
      renderNotice(UNBOUND_CHARACTER_HINT);
      return;
    }

    renderNotice('正在读取角色行为配置…');
    const controller = new AbortController();
    loadController = controller;

    try {
      const data = await requestJson(
        `/api/characters/${encodeURIComponent(String(charId))}/behavior`,
        { signal: controller.signal },
      );
      if (disposed || gen !== loadGeneration || !isOpen()) return;
      characterName = data?.character_name || getCharacterName?.() || '当前角色';
      source = typeof data?.source === 'string' ? data.source : 'default';
      writable = Boolean(data?.writable);
      validationWarning = typeof data?.validation_warning === 'string' && data.validation_warning.trim()
        ? data.validation_warning.trim()
        : null;
      draftConfig = normalizeDraftConfig(data?.config);
      jsonDraftText = JSON.stringify(draftConfig, null, 2);
      render();
    } catch (err) {
      if (disposed || gen !== loadGeneration || err?.name === 'AbortError' || !isOpen()) return;
      if (err?.status === 404) {
        renderNotice(UNSUPPORTED_BEHAVIOR_API_HINT);
        return;
      }
      renderNotice(formatBehaviorError(err), { isError: true, allowRetry: true });
    } finally {
      if (loadController === controller) loadController = null;
    }
  }

  function onToggle() {
    if (disposed) return;
    if (isOpen()) {
      void load();
    } else {
      cancelLoad();
    }
  }

  /**
   * Called when switching settings tabs. Never fetches when <details> is closed,
   * and preserves unsaved edits when returning to the same character.
   * @param {string} tabName
   */
  function onTabChange(tabName) {
    if (disposed) return;
    if (tabName === 'memory') {
      if (!isOpen()) return;
      const currentId = normalizeCharacterId(getCharacterId?.());
      if (dirty && !busy && draftConfig && currentId === loadedCharacterId) return;
      void load();
    } else {
      cancelLoad();
    }
  }

  /**
   * Called when the active character or session changes; only reloads when <details> is open.
   */
  function refreshIfOpen() {
    if (disposed || !isOpen()) return;
    const currentId = normalizeCharacterId(getCharacterId?.());
    if (currentId !== loadedCharacterId || (!draftConfig && !dirty)) {
      void load();
    }
  }

  function refresh() {
    if (disposed || !isOpen()) return Promise.resolve();
    const currentId = normalizeCharacterId(getCharacterId?.());
    if (dirty && !busy && draftConfig && currentId === loadedCharacterId) return Promise.resolve();
    return load();
  }

  function dispose() {
    if (disposed) return;
    disposed = true;
    resetInFlight({ rerender: false });
    detailsEl?.removeEventListener?.('toggle', onToggle);
  }

  detailsEl?.addEventListener?.('toggle', onToggle);

  return {
    load,
    refresh,
    refreshIfOpen,
    onTabChange,
    cancelLoad,
    dispose,
  };
}
