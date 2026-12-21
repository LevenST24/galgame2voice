// @ts-check
/**
 * story_events_editor.js - Story Events form section, reorder controls, live validation
 * summary badge, and first-invalid-card focus helper for the Behavior Pack Editor.
 * Reuses existing CSS classes only (CSS bundle budget has minimal headroom).
 */
import {
  formatTagList,
  nextUniqueId,
  parseOptionalInt,
  parseRawStoryEventChoices,
  parseTagList,
  toInt,
  validateStoryEvents,
} from './behavior_schema.js';

/** @typedef {import('./behavior_schema.js').StoryEventIssue} StoryEventIssue */

/**
 * Updates the compact validation summary pill beside the Save button.
 * @param {HTMLElement | null | undefined} badgeEl
 * @param {StoryEventIssue[]} issues
 */
export function updateStoryValidationBadge(badgeEl, issues) {
  if (!badgeEl) return;
  const count = Array.isArray(issues) ? issues.length : 0;
  badgeEl.hidden = count === 0;
  if (count === 0) return;
  const label = badgeEl.querySelector?.('[data-story-validation-label]') || badgeEl;
  label.textContent = `还剩 ${count} 处要改`;
}

/**
 * Renders a clickable status pill shown beside Save when story events have validation errors.
 * @param {Document | any} doc
 * @param {StoryEventIssue[]} issues
 * @param {() => void} onClick
 */
export function renderStoryValidationBadge(doc, issues, onClick) {
  const pill = doc.createElement('button');
  pill.type = 'button';
  pill.className = 'provider-status-tag tag-unconfigured';
  pill.setAttribute('data-story-validation-summary', 'true');
  pill.style.cursor = 'pointer';
  pill.style.border = 'none';
  pill.style.background = 'transparent';
  const dot = doc.createElement('span');
  dot.className = 'status-indicator-dot';
  dot.setAttribute('aria-hidden', 'true');
  const label = doc.createElement('span');
  label.setAttribute('data-story-validation-label', 'true');
  pill.append(dot, label);
  pill.addEventListener('click', onClick);
  updateStoryValidationBadge(pill, issues);
  return pill;
}

/**
 * Moves focus to the first invalid story event card (and scrolls it into view when available).
 * @param {HTMLElement | any} rootEl
 * @param {StoryEventIssue[] | undefined} issues
 */
export function focusFirstInvalidStoryCard(rootEl, issues) {
  if (!rootEl || !Array.isArray(issues) || issues.length === 0) return null;
  const firstIdx = issues[0].index;
  const card = firstIdx < 0
    ? (rootEl.querySelector?.('[data-story-events-section]')
      || rootEl.querySelector?.('[data-behavior-rule="event"]'))
    : (rootEl.querySelector?.(`[data-behavior-rule="event"][data-index="${firstIdx}"]`)
      || rootEl.querySelector?.('[data-behavior-rule="event"]'));
  if (!card) return null;
  card.setAttribute?.('tabindex', '-1');
  card.scrollIntoView?.({ block: 'center', behavior: 'smooth' });
  card.focus?.();
  return card;
}

/**
 * Moves an element from `fromIdx` to `toIdx` in place.
 * @param {any[]} list
 * @param {number} fromIdx
 * @param {number} toIdx
 */
function swapItems(list, fromIdx, toIdx) {
  if (fromIdx < 0 || toIdx < 0 || fromIdx >= list.length || toIdx >= list.length) return;
  const tmp = list[fromIdx];
  list[fromIdx] = list[toIdx];
  list[toIdx] = tmp;
}

/**
 * @param {HTMLElement | any} errBox
 * @param {StoryEventIssue[]} cardIssues
 */
function renderCardErrors(errBox, cardIssues) {
  if (!errBox) return;
  errBox.textContent = cardIssues.map((it) => it.message).join('；');
  if (errBox.classList) {
    errBox.classList.toggle('hidden', cardIssues.length === 0);
  } else {
    errBox.className = cardIssues.length === 0 ? 'settings-error hidden' : 'settings-error';
  }
}

/**
 * @param {Record<string, any>} config
 * @param {ReturnType<typeof import('./behavior_sections.js').createBehaviorFormHelpers>} h
 * @param {{
 *   storyPreview?: ReturnType<typeof import('./story_events_preview.js').createStoryPreviewController> | null,
 *   onValidationChange?: (issues: StoryEventIssue[]) => void,
 * }} [options]
 */
export function renderStoryEventsSection(config, h, options = {}) {
  const {
    doc, isDisabled, onDirty, onRerender,
    makeField, makeTextInput, makeNumberInput, makeTextarea, makeCheckbox, renderSectionHeader,
  } = h;
  const { storyPreview = null, onValidationChange } = options;

  const section = doc.createElement('section');
  section.className = 'memory-layer-group';
  section.setAttribute('data-story-events-section', 'true');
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

  const orderHint = doc.createElement('p');
  orderHint.className = 'hint';
  orderHint.setAttribute('data-story-order-hint', 'true');
  orderHint.textContent = '按从上到下的顺序检查，第一个满足条件的事件触发。';
  section.appendChild(orderHint);

  const sectionErrBox = doc.createElement('p');
  sectionErrBox.className = 'settings-error hidden';
  sectionErrBox.setAttribute('role', 'status');
  sectionErrBox.setAttribute('data-story-section-errors', 'true');
  section.appendChild(sectionErrBox);

  /** @type {Array<{ card: any, errBox: any }>} */
  const cardRefs = [];

  const syncValidation = () => {
    const issues = validateStoryEvents(config.story_events);
    /** @type {Map<number, StoryEventIssue[]>} */
    const byIdx = new Map();
    for (const issue of issues) {
      if (!byIdx.has(issue.index)) byIdx.set(issue.index, []);
      byIdx.get(issue.index)?.push(issue);
    }
    const sectionIssues = byIdx.get(-1) || [];
    renderCardErrors(sectionErrBox, sectionIssues);
    if (sectionIssues.length > 0) {
      section.setAttribute('data-story-invalid', 'true');
    } else {
      section.removeAttribute?.('data-story-invalid');
    }
    cardRefs.forEach(({ card, errBox }, idx) => {
      const cardIssues = byIdx.get(idx) || [];
      renderCardErrors(errBox, cardIssues);
      if (cardIssues.length > 0) {
        card.setAttribute('data-story-invalid', 'true');
        if (card.style) card.style.borderColor = '#d9534f';
      } else {
        card.removeAttribute?.('data-story-invalid');
        if (card.style) card.style.borderColor = '';
      }
    });
    onValidationChange?.(issues);
    return issues;
  };

  if (!config.story_events.length) {
    const empty = doc.createElement('p');
    empty.className = 'memory-panel-note';
    empty.textContent = '暂无剧情事件配置。';
    section.appendChild(empty);
  } else {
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

      const btnGroup = doc.createElement('div');
      if (btnGroup.style) {
        btnGroup.style.display = 'flex';
        btnGroup.style.gap = '4px';
        btnGroup.style.alignItems = 'center';
      }

      const upBtn = doc.createElement('button');
      upBtn.type = 'button';
      upBtn.className = 'btn ghost';
      upBtn.textContent = '上移';
      upBtn.disabled = isDisabled() || idx === 0;
      upBtn.setAttribute('data-behavior-action', 'move-event-up');
      upBtn.setAttribute('data-index', String(idx));
      if (upBtn.style) {
        upBtn.style.padding = '2px 8px';
        upBtn.style.fontSize = '12px';
      }
      upBtn.addEventListener('click', () => {
        if (isDisabled() || idx === 0) return;
        onDirty();
        swapItems(config.story_events, idx, idx - 1);
        onRerender();
      });

      const downBtn = doc.createElement('button');
      downBtn.type = 'button';
      downBtn.className = 'btn ghost';
      downBtn.textContent = '下移';
      downBtn.disabled = isDisabled() || idx === config.story_events.length - 1;
      downBtn.setAttribute('data-behavior-action', 'move-event-down');
      downBtn.setAttribute('data-index', String(idx));
      if (downBtn.style) {
        downBtn.style.padding = '2px 8px';
        downBtn.style.fontSize = '12px';
      }
      downBtn.addEventListener('click', () => {
        if (isDisabled() || idx === config.story_events.length - 1) return;
        onDirty();
        swapItems(config.story_events, idx, idx + 1);
        onRerender();
      });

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

      btnGroup.append(upBtn, downBtn, delBtn);
      head.append(badge, btnGroup);
      card.appendChild(head);

      const errBox = doc.createElement('p');
      errBox.className = 'settings-error hidden';
      errBox.setAttribute('role', 'status');
      errBox.setAttribute('data-story-card-errors', 'true');
      card.appendChild(errBox);
      cardRefs.push({ card, errBox });

      const topRow = doc.createElement('div');
      topRow.className = 'field-row-2';
      topRow.appendChild(makeField(
        '事件标题（必填）',
        makeTextInput(ev.title || '', {
          placeholder: '例如：雨夜谈心',
          'data-rule-field': 'title',
        }, (val) => {
          ev.title = val;
          syncValidation();
          storyPreview?.syncOnceOptions(config);
        }),
      ));
      topRow.appendChild(makeField(
        '事件 ID（不可重复，留空保存时自动生成）',
        makeTextInput(ev.id || '', {
          placeholder: `event_${idx + 1}`,
          'data-rule-field': 'id',
        }, (val) => {
          ev.id = val;
          badge.textContent = val.trim() || `event_${idx + 1}`;
          syncValidation();
          storyPreview?.syncOnceOptions(config);
        }),
      ));
      card.appendChild(topRow);

      const levelRow = doc.createElement('div');
      levelRow.className = 'field-row-2';
      levelRow.appendChild(makeField(
        '最低好感等级 (1~5)',
        makeNumberInput(ev.min_level ?? 1, {
          min: 1, max: 5, 'data-rule-field': 'min_level',
        }, (raw) => {
          ev.min_level = toInt(raw, ev.min_level ?? 1);
          syncValidation();
        }),
      ));
      const maxInput = makeTextInput(
        ev.max_level === null || ev.max_level === undefined ? '' : String(ev.max_level),
        {
          type: 'number',
          min: 1,
          max: 5,
          step: 1,
          placeholder: '空 = 不设上限',
          'data-rule-field': 'max_level',
        },
        (raw) => {
          const parsed = parseOptionalInt(raw);
          if (parsed === null) {
            delete ev.max_level;
          } else {
            ev.max_level = parsed;
          }
          syncValidation();
        },
      );
      maxInput.type = 'number';
      levelRow.appendChild(makeField('最高好感等级（可空，空 = 不设上限）', maxInput));
      card.appendChild(levelRow);

      const condRow = doc.createElement('div');
      condRow.className = 'field-row-2';
      condRow.appendChild(makeField(
        '触发关键词（可选，最多 32 个，用 、 或 , 分隔）',
        makeTextInput(formatTagList(ev.keywords), {
          placeholder: '如：下雨、雨伞',
          'data-rule-field': 'keywords',
        }, (val) => {
          ev.keywords = parseTagList(val);
          syncValidation();
        }),
      ));
      condRow.appendChild(makeField(
        '限定场景（可选，最多 128 字）',
        makeTextInput(ev.scene || '', {
          placeholder: '如：cafe/park',
          'data-rule-field': 'scene',
        }, (val) => {
          ev.scene = val.trim() || null;
          syncValidation();
        }),
      ));
      card.appendChild(condRow);

      card.appendChild(makeField(
        '剧情导演提示 (prompt_hint，必填)',
        makeTextarea(ev.prompt_hint || '', {
          rows: 2,
          placeholder: '触发时注入给大模型的剧情引导说明…',
          'data-rule-field': 'prompt_hint',
        }, (val) => {
          ev.prompt_hint = val;
          syncValidation();
        }),
      ));

      card.appendChild(makeField(
        '触发后玩家选项（逗号或顿号分隔，留空或 2~4 项，每项不超过 80 字）',
        makeTextInput(formatTagList(ev.choices), {
          placeholder: '如：留在海边吹风、去咖啡馆躲雨',
          'data-rule-field': 'choices',
        }, (val) => {
          ev.choices = parseRawStoryEventChoices(val);
          syncValidation();
        }),
      ));

      card.appendChild(makeCheckbox(
        ev.once !== false,
        '仅触发一次（once）',
        'data-rule-field',
        'once',
        (checked) => {
          ev.once = checked;
          storyPreview?.syncOnceOptions(config);
        },
      ));
      list.appendChild(card);
    });
    section.appendChild(list);
  }

  syncValidation();

  if (storyPreview) {
    section.appendChild(storyPreview.render(config));
  }

  return section;
}
