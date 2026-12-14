// @ts-check
/**
 * behavior_sections.js - DOM section renderers for the Character Behavior Pack Editor:
 * basic affection settings, positive_keywords, easter_eggs, and story_events (with choices).
 */
import {
  BEHAVIOR_EMOTION_OPTIONS,
  formatStoryEventChoices,
  formatTagList,
  nextUniqueId,
  parseStoryEventChoices,
  parseTagList,
  toInt,
} from './behavior_schema.js';

/**
 * @typedef {{
 *   doc: Document | any,
 *   isDisabled: () => boolean,
 *   onDirty: () => void,
 *   onRerender: () => void,
 * }} BehaviorSectionContext
 */

/**
 * Builds form-control factory helpers bound to the current editor document & editability state.
 * @param {BehaviorSectionContext} ctx
 */
export function createBehaviorFormHelpers(ctx) {
  const { doc, isDisabled, onDirty, onRerender } = ctx;

  /**
   * @param {string} labelText
   * @param {HTMLElement | any} control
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
    input.disabled = isDisabled();
    for (const [k, v] of Object.entries(attrs)) {
      if (v !== undefined && v !== null) input.setAttribute(k, String(v));
    }
    const sync = () => { onDirty(); onChange(input.value); };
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
    input.disabled = isDisabled();
    for (const [k, v] of Object.entries(attrs)) {
      if (v !== undefined && v !== null) input.setAttribute(k, String(v));
    }
    const sync = () => { onDirty(); onChange(input.value); };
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
    ta.disabled = isDisabled();
    for (const [k, v] of Object.entries(attrs)) {
      if (v !== undefined && v !== null) ta.setAttribute(k, String(v));
    }
    const sync = () => { onDirty(); onChange(ta.value); };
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
    input.disabled = isDisabled();
    input.setAttribute(attrName, attrValue);
    input.addEventListener('change', () => {
      onDirty();
      onChange(Boolean(input.checked));
    });
    const span = doc.createElement('span');
    span.textContent = text;
    label.append(input, span);
    return label;
  }

  /**
   * @param {string} titleText
   * @param {number} count
   * @param {string} addAction
   * @param {string} addLabel
   * @param {() => void} onAdd
   */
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
    addBtn.disabled = isDisabled();
    addBtn.setAttribute('data-behavior-action', addAction);
    addBtn.addEventListener('click', () => {
      if (isDisabled()) return;
      onDirty();
      onAdd();
      onRerender();
    });
    heading.append(left, addBtn);
    return heading;
  }

  return {
    doc,
    isDisabled,
    onDirty,
    onRerender,
    makeField,
    makeTextInput,
    makeNumberInput,
    makeTextarea,
    makeCheckbox,
    renderSectionHeader,
  };
}

/**
 * @param {Record<string, any>} config
 * @param {ReturnType<typeof createBehaviorFormHelpers>} h
 */
export function renderBasicSection(config, h) {
  const { doc, makeCheckbox, makeField, makeNumberInput } = h;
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

/**
 * @param {Record<string, any>} config
 * @param {ReturnType<typeof createBehaviorFormHelpers>} h
 */
export function renderPositiveSection(config, h) {
  const { doc, isDisabled, onDirty, onRerender, makeField, makeTextInput, makeNumberInput, renderSectionHeader } = h;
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
    delBtn.disabled = isDisabled();
    delBtn.setAttribute('data-behavior-action', 'remove-positive');
    delBtn.setAttribute('data-index', String(idx));
    delBtn.addEventListener('click', () => {
      if (isDisabled()) return;
      onDirty();
      config.positive_keywords.splice(idx, 1);
      onRerender();
    });
    head.append(badge, delBtn);
    card.appendChild(head);

    card.appendChild(makeField(
      '关键词（用 、 或 , 分隔）',
      makeTextInput(formatTagList(rule.keywords), {
        placeholder: '如：星光咖啡馆、女仆装、红茶',
        'data-rule-field': 'keywords',
      }, (val) => { rule.keywords = parseTagList(val); }),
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

/**
 * @param {Record<string, any>} config
 * @param {ReturnType<typeof createBehaviorFormHelpers>} h
 */
export function renderEasterEggsSection(config, h) {
  const { doc, isDisabled, onDirty, onRerender, makeField, makeTextInput, makeNumberInput, makeTextarea, renderSectionHeader } = h;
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
    delBtn.disabled = isDisabled();
    delBtn.setAttribute('data-behavior-action', 'remove-egg');
    delBtn.setAttribute('data-index', String(idx));
    delBtn.addEventListener('click', () => {
      if (isDisabled()) return;
      onDirty();
      config.easter_eggs.splice(idx, 1);
      onRerender();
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
      makeTextInput(formatTagList(egg.triggers), {
        placeholder: '如：女仆装、穿女仆装',
        'data-rule-field': 'triggers',
      }, (val) => { egg.triggers = parseTagList(val); }),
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
    emotionSelect.disabled = isDisabled();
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
      onDirty();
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

/**
 * @param {Record<string, any>} config
 * @param {ReturnType<typeof createBehaviorFormHelpers>} h
 */
export function renderStoryEventsSection(config, h) {
  const { doc, isDisabled, onDirty, onRerender, makeField, makeTextInput, makeNumberInput, makeTextarea, makeCheckbox, renderSectionHeader } = h;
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
        choices: [],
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
    delBtn.disabled = isDisabled();
    delBtn.setAttribute('data-behavior-action', 'remove-event');
    delBtn.setAttribute('data-index', String(idx));
    delBtn.addEventListener('click', () => {
      if (isDisabled()) return;
      onDirty();
      config.story_events.splice(idx, 1);
      onRerender();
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
      makeTextInput(formatTagList(ev.keywords), {
        placeholder: '如：下雨、雨伞',
        'data-rule-field': 'keywords',
      }, (val) => { ev.keywords = parseTagList(val); }),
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

    card.appendChild(makeField(
      '触发后玩家选项（逗号或顿号分隔，2~4 项）',
      makeTextInput(formatStoryEventChoices(ev.choices), {
        placeholder: '如：留在海边吹风、去咖啡馆躲雨',
        'data-rule-field': 'choices',
      }, (val) => { ev.choices = parseStoryEventChoices(val); }),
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
