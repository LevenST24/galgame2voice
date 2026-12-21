// @ts-check
/**
 * story_events_preview.js - Read-only 「试一试」 trigger preview panel and controller
 * for the Story Events section of the Character Behavior Pack Editor.
 * Reuses existing CSS classes only (CSS bundle budget has minimal headroom).
 */
import { buildGuidedPayload, extractErrorDetail, isPlainObject, toInt, validateBehaviorDraft } from './behavior_schema.js';

/** @type {Readonly<Record<string, string>>} */
const STORY_PREVIEW_REASON_LABELS = Object.freeze({
  triggered: '已触发',
  not_reached: '未检查',
  once_seen: '已触发过',
  level_low: '好感不足',
  level_high: '好感过高',
  scene_mismatch: '场景不符',
  keyword_missing: '缺少关键词',
});

/**
 * @typedef {{ id: string, title: string, triggered: boolean, reason: string, message: string }} StoryPreviewCheck
 * @typedef {{
 *   triggered: { id: string, title: string, prompt_hint: string, choices: string[] } | null,
 *   checks: StoryPreviewCheck[],
 * }} StoryPreviewResult
 */

/**
 * @param {any} doc
 * @param {string} tag
 * @param {string} text
 * @param {string} [variant]
 */
function makeStatusPill(doc, tag, text, variant = '') {
  const pill = doc.createElement(tag);
  pill.className = `provider-status-tag${variant ? ` ${variant}` : ''}`;
  const dot = doc.createElement('span');
  dot.className = 'status-indicator-dot';
  dot.setAttribute('aria-hidden', 'true');
  const label = doc.createElement('span');
  label.textContent = text;
  pill.append(dot, label);
  return pill;
}

/**
 * @typedef {{ id: string, rawId: string, ref: Record<string, any>, label: string }} OnceEventItem
 */

/**
 * @param {Record<string, any> | null | undefined} config
 * @param {Record<string, any> | null} [builtConfig]
 * @returns {OnceEventItem[]}
 */
function listOnceEvents(config, builtConfig = null) {
  if (!config || !Array.isArray(config.story_events)) return [];
  const rawEvents = config.story_events.filter(isPlainObject);
  const built = builtConfig || buildGuidedPayload(config);
  /** @type {OnceEventItem[]} */
  const out = [];
  for (let i = 0; i < built.story_events.length; i += 1) {
    const ev = built.story_events[i];
    const rawEv = rawEvents[i];
    if (!ev || !rawEv || ev.once === false) continue;
    const id = ev.id;
    const rawId = typeof rawEv.id === 'string' ? rawEv.id.trim() : '';
    const title = ev.title || id;
    out.push({ id, rawId, ref: rawEv, label: title === id ? id : `${title} (${id})` });
  }
  return out;
}

/**
 * @param {{
 *   doc: Document | any,
 *   requestJson: (url: string, init?: RequestInit) => Promise<any>,
 *   getContext: () => {
 *     characterId: number | null,
 *     draftConfig: Record<string, any> | null,
 *     busy: boolean,
 *     disposed: boolean,
 *     generation: number,
 *   },
 * }} deps
 */
export function createStoryPreviewController(deps) {
  let level = 1;
  let message = '';
  let scene = '';
  /** @type {Set<string>} */
  const seenEventIds = new Set();
  /** @type {Set<Record<string, any>>} */
  const seenUnnamedEvents = new Set();
  let running = false;
  /** @type {StoryPreviewResult | null} */
  let result = null;
  let errorText = '';
  /** @type {AbortController | null} */
  let activeController = null;
  /** @type {HTMLElement | null} */
  let seenContainerEl = null;
  /** @type {HTMLElement | null} */
  let resultContainerEl = null;
  /** @type {HTMLElement | null} */
  let errorEl = null;
  /** @type {HTMLButtonElement | null} */
  let runBtnEl = null;

  function abort() {
    activeController?.abort();
    activeController = null;
    running = false;
  }

  function reset() {
    abort();
    result = null;
    errorText = '';
    seenEventIds.clear();
    seenUnnamedEvents.clear();
  }

  /** @param {OnceEventItem} item */
  function isItemSeen(item) {
    return item.rawId ? seenEventIds.has(item.rawId) : seenUnnamedEvents.has(item.ref);
  }

  /**
   * @param {OnceEventItem} item
   * @param {boolean} checked
   */
  function setItemSeen(item, checked) {
    if (item.rawId) {
      if (checked) seenEventIds.add(item.rawId);
      else seenEventIds.delete(item.rawId);
    } else if (checked) {
      seenUnnamedEvents.add(item.ref);
    } else {
      seenUnnamedEvents.delete(item.ref);
    }
  }

  /**
   * @param {Record<string, any> | null | undefined} config
   * @param {Record<string, any> | null} [builtConfig]
   * @returns {string[]}
   */
  function resolveSeenEventIds(config, builtConfig = null) {
    /** @type {Set<string>} */
    const resolved = new Set();
    for (const item of listOnceEvents(config, builtConfig)) {
      if (isItemSeen(item)) resolved.add(item.id);
    }
    return [...resolved];
  }

  function syncError() {
    if (!errorEl) return;
    errorEl.textContent = errorText;
    errorEl.classList.toggle('hidden', !errorText);
  }

  function syncButton() {
    if (!runBtnEl) return;
    const ctx = deps.getContext();
    runBtnEl.disabled = running || ctx.busy || ctx.characterId === null;
    runBtnEl.textContent = running ? '试算中…' : '试触发';
  }

  /** @param {Record<string, any> | null | undefined} config */
  function syncOnceOptions(config) {
    if (!seenContainerEl) return;
    const items = listOnceEvents(config);
    const validExplicitIds = new Set(items.filter((it) => it.rawId).map((it) => it.rawId));
    for (const id of [...seenEventIds]) {
      if (!validExplicitIds.has(id)) seenEventIds.delete(id);
    }
    const validUnnamedRefs = new Set(items.filter((it) => !it.rawId).map((it) => it.ref));
    for (const ref of [...seenUnnamedEvents]) {
      if (!validUnnamedRefs.has(ref)) seenUnnamedEvents.delete(ref);
    }
    seenContainerEl.innerHTML = '';
    if (!items.length) {
      const note = deps.doc.createElement('p');
      note.className = 'memory-panel-note';
      note.textContent = '当前没有一次性事件（once）。';
      seenContainerEl.appendChild(note);
      return;
    }
    const hint = deps.doc.createElement('div');
    hint.className = 'memory-panel-note';
    hint.textContent = '勾选当作「已触发过」的一次性事件：';
    seenContainerEl.appendChild(hint);

    const row = deps.doc.createElement('div');
    row.style.display = 'flex';
    row.style.flexWrap = 'wrap';
    row.style.gap = '6px 12px';
    row.style.marginTop = '4px';
    for (const item of items) {
      const label = deps.doc.createElement('label');
      label.className = 'check-line';
      const cb = deps.doc.createElement('input');
      cb.type = 'checkbox';
      cb.checked = isItemSeen(item);
      cb.setAttribute('data-story-preview-seen', item.id);
      cb.addEventListener('change', () => {
        setItemSeen(item, cb.checked);
      });
      const span = deps.doc.createElement('span');
      span.textContent = item.label;
      label.append(cb, span);
      row.appendChild(label);
    }
    seenContainerEl.appendChild(row);
  }

  function syncResult() {
    if (!resultContainerEl) return;
    resultContainerEl.innerHTML = '';
    if (!result) return;

    const doc = deps.doc;
    const summaryWrap = doc.createElement('div');
    summaryWrap.style.marginTop = '8px';

    if (result.triggered) {
      const pillRow = doc.createElement('div');
      pillRow.appendChild(makeStatusPill(doc, 'strong', `会触发：${result.triggered.title}（${result.triggered.id}）`, 'tag-configured'));
      summaryWrap.appendChild(pillRow);

      const hintP = doc.createElement('p');
      hintP.className = 'memory-panel-note';
      hintP.style.marginTop = '4px';
      hintP.textContent = `导演提示：${result.triggered.prompt_hint}`;
      summaryWrap.appendChild(hintP);

      if (Array.isArray(result.triggered.choices) && result.triggered.choices.length > 0) {
        const choicesP = doc.createElement('p');
        choicesP.className = 'memory-panel-note';
        choicesP.textContent = `玩家选项：${result.triggered.choices.join('、')}`;
        summaryWrap.appendChild(choicesP);
      }
    } else {
      const pillRow = doc.createElement('div');
      pillRow.appendChild(makeStatusPill(doc, 'strong', '本次不会触发任何剧情事件'));
      summaryWrap.appendChild(pillRow);
    }

    if (Array.isArray(result.checks) && result.checks.length > 0) {
      const list = doc.createElement('ul');
      list.className = 'memory-panel-note';
      list.setAttribute('data-story-preview-checks', 'true');
      list.style.paddingLeft = '18px';
      list.style.marginTop = '6px';
      for (const item of result.checks) {
        const li = doc.createElement('li');
        li.setAttribute('data-story-preview-reason', item.reason);
        li.style.marginBottom = '3px';
        const titleEl = doc.createElement('strong');
        titleEl.textContent = item.title || item.id;
        const msgEl = doc.createElement('span');
        msgEl.textContent = item.message;
        const reasonLabel = Object.hasOwn(STORY_PREVIEW_REASON_LABELS, item.reason)
          ? STORY_PREVIEW_REASON_LABELS[item.reason]
          : '';
        if (reasonLabel) {
          const tagEl = doc.createElement('span');
          tagEl.className = 'status-card-meta-tag';
          tagEl.style.marginLeft = '6px';
          tagEl.style.marginRight = '6px';
          tagEl.textContent = reasonLabel;
          li.append(titleEl, tagEl, msgEl);
        } else {
          msgEl.style.marginLeft = '6px';
          li.append(titleEl, msgEl);
        }
        list.appendChild(li);
      }
      summaryWrap.appendChild(list);
    }

    resultContainerEl.appendChild(summaryWrap);
  }

  async function runPreview() {
    const ctx = deps.getContext();
    if (running || ctx.busy || ctx.disposed || ctx.characterId === null || !ctx.draftConfig) return;
    const gen = ctx.generation;
    const targetId = ctx.characterId;
    const builtConfig = buildGuidedPayload(ctx.draftConfig);
    const checked = validateBehaviorDraft(builtConfig);
    if (!checked.ok) {
      abort();
      result = null;
      errorText = checked.error;
      syncButton();
      syncError();
      syncResult();
      return;
    }
    const payload = {
      config: builtConfig,
      level,
      message,
      scene: scene.trim() || null,
      seen_event_ids: resolveSeenEventIds(ctx.draftConfig, builtConfig),
    };

    abort();
    const controller = new AbortController();
    activeController = controller;
    running = true;
    errorText = '';
    result = null;
    syncButton();
    syncError();
    syncResult();

    try {
      const data = await deps.requestJson(
        `/api/characters/${encodeURIComponent(String(targetId))}/behavior/story-preview`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
          signal: controller.signal,
        },
      );
      const after = deps.getContext();
      if (after.disposed || gen !== after.generation || controller.signal.aborted) return;
      result = {
        triggered: data?.triggered || null,
        checks: Array.isArray(data?.checks) ? data.checks : [],
      };
    } catch (err) {
      const after = deps.getContext();
      if (after.disposed || gen !== after.generation || err?.name === 'AbortError') return;
      result = null;
      errorText = extractErrorDetail(err);
    } finally {
      if (activeController === controller) activeController = null;
      const after = deps.getContext();
      if (!after.disposed && gen === after.generation) {
        running = false;
        syncButton();
        syncError();
        syncResult();
      }
    }
  }

  /**
   * Renders the 「试一试」 card inside the story events section. Always editable even for
   * built-in read-only characters because preview never writes disk or database.
   * @param {Record<string, any>} config
   */
  function render(config) {
    const doc = deps.doc;
    const card = doc.createElement('div');
    card.className = 'rel-card';
    card.setAttribute('data-story-preview-panel', 'true');
    card.style.marginTop = '8px';

    const heading = doc.createElement('div');
    heading.className = 'memory-layer-heading';
    const title = doc.createElement('h5');
    title.className = 'memory-layer-title';
    title.textContent = '试一试（不写入存档）';
    const note = doc.createElement('span');
    note.className = 'memory-layer-count';
    note.textContent = '用当前草稿模拟触发';
    heading.append(title, note);
    card.appendChild(heading);

    const topRow = doc.createElement('div');
    topRow.className = 'field-row-2';

    const levelWrap = doc.createElement('div');
    levelWrap.className = 'field';
    const levelLabel = doc.createElement('label');
    levelLabel.textContent = '好感等级 (1~5)';
    const levelInput = doc.createElement('input');
    levelInput.type = 'number';
    levelInput.min = '1';
    levelInput.max = '5';
    levelInput.step = '1';
    levelInput.value = String(level);
    levelInput.setAttribute('data-story-preview-field', 'level');
    const syncLevel = () => { level = toInt(levelInput.value, level); };
    levelInput.addEventListener('input', syncLevel);
    levelInput.addEventListener('change', syncLevel);
    levelWrap.append(levelLabel, levelInput);

    const sceneWrap = doc.createElement('div');
    sceneWrap.className = 'field';
    const sceneLabel = doc.createElement('label');
    sceneLabel.textContent = '当前场景（可选）';
    const sceneInput = doc.createElement('input');
    sceneInput.type = 'text';
    sceneInput.placeholder = '如：cafe/rain';
    sceneInput.value = scene;
    sceneInput.setAttribute('data-story-preview-field', 'scene');
    const syncScene = () => { scene = sceneInput.value; };
    sceneInput.addEventListener('input', syncScene);
    sceneInput.addEventListener('change', syncScene);
    sceneWrap.append(sceneLabel, sceneInput);

    topRow.append(levelWrap, sceneWrap);
    card.appendChild(topRow);

    const msgWrap = doc.createElement('div');
    msgWrap.className = 'field';
    const msgLabel = doc.createElement('label');
    msgLabel.textContent = '玩家说的话';
    const msgInput = doc.createElement('input');
    msgInput.type = 'text';
    msgInput.placeholder = '输入一句模拟发言，测试关键词与顺序…';
    msgInput.value = message;
    msgInput.setAttribute('data-story-preview-field', 'message');
    const syncMsg = () => { message = msgInput.value; };
    msgInput.addEventListener('input', syncMsg);
    msgInput.addEventListener('change', syncMsg);
    msgWrap.append(msgLabel, msgInput);
    card.appendChild(msgWrap);

    const seenWrap = doc.createElement('div');
    seenWrap.setAttribute('data-story-preview-seen-wrap', 'true');
    seenContainerEl = seenWrap;
    syncOnceOptions(config);
    card.appendChild(seenWrap);

    const actBar = doc.createElement('div');
    actBar.className = 'status-card-act';
    actBar.style.marginTop = '8px';
    const runBtn = doc.createElement('button');
    runBtn.type = 'button';
    runBtn.className = 'btn ghost';
    runBtn.setAttribute('data-story-preview-action', 'run');
    runBtn.addEventListener('click', () => { void runPreview(); });
    runBtnEl = runBtn;
    syncButton();
    actBar.appendChild(runBtn);
    card.appendChild(actBar);

    const errNode = doc.createElement('p');
    errNode.className = `settings-error${errorText ? '' : ' hidden'}`;
    errNode.setAttribute('role', 'status');
    errNode.setAttribute('data-story-preview-error', 'true');
    errNode.style.marginTop = '6px';
    errorEl = errNode;
    syncError();
    card.appendChild(errNode);

    const resWrap = doc.createElement('div');
    resWrap.setAttribute('data-story-preview-result', 'true');
    resultContainerEl = resWrap;
    syncResult();
    card.appendChild(resWrap);

    return card;
  }

  return {
    render,
    runPreview,
    syncOnceOptions,
    abort,
    reset,
  };
}
