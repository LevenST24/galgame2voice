// @ts-check
/**
 * choice_overlay.js - Interactive Galgame branching choice stack on the ADV stage.
 *
 * Lazily mounts a Night-Glass choice group above the textbox without blocking
 * free-text input. Supports mouse click and 1..4 keyboard selection when focus
 * is not inside an editable field.
 */

export const MIN_TURN_CHOICES = 2;
export const MAX_TURN_CHOICES = 4;
export const MAX_CHOICE_TEXT_LENGTH = 80;

/**
 * Normalizes a turn's optional branching choices into 2..4 unique, non-empty
 * strings capped at 80 chars each. Returns [] if fewer than 2 valid choices remain.
 * @param {unknown} raw
 * @returns {string[]}
 */
export function normalizeTurnChoices(raw) {
  if (!Array.isArray(raw)) return [];
  /** @type {string[]} */
  const out = [];
  const seen = new Set();
  for (const item of raw) {
    if (typeof item !== 'string') continue;
    const trimmed = item.trim().slice(0, MAX_CHOICE_TEXT_LENGTH).trim();
    if (!trimmed || seen.has(trimmed)) continue;
    seen.add(trimmed);
    out.push(trimmed);
    if (out.length >= MAX_TURN_CHOICES) break;
  }
  return out.length >= MIN_TURN_CHOICES ? out : [];
}

/** @param {any} node */
function isTypingElement(node) {
  if (!node) return false;
  const tag = typeof node.tagName === 'string' ? node.tagName.toUpperCase() : '';
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true;
  if (node.isContentEditable) return true;
  if (typeof node.getAttribute === 'function') {
    const ce = node.getAttribute('contenteditable');
    if (ce !== null && ce !== 'false') return true;
  }
  return false;
}

/**
 * Adds a box for the player's own words between the choices on show and the buttons under them.
 * @param {any} overlay
 * @param {{ label: string, placeholder: string, maxLength: number, value?: string, onEnter: () => void, onEscape: () => void }} options
 * @returns {any} the textarea, or null when no choices are on show
 */
export function addChoiceBox(overlay, { label, placeholder, maxLength, value = '', onEnter, onEscape }) {
  const element = overlay.element;
  if (!element || !overlay.isVisible()) return null;
  const box = element.ownerDocument.createElement('textarea');
  box.className = 'adv-choice-btn';
  box.rows = 2;
  box.maxLength = maxLength;
  box.placeholder = placeholder;
  box.setAttribute('aria-label', label);
  box.value = value;
  Object.assign(box.style, { resize: 'none', userSelect: 'text' });
  box.addEventListener('keydown', (/** @type {any} */ event) => {
    event.stopPropagation();
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === 'Escape') { overlay.clear(); onEscape(); }
    if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); onEnter(); }
  });
  element.insertBefore(box, element.lastElementChild);
  return box;
}

/**
 * @param {HTMLElement | null | undefined} stageEl
 * @param {{ onSelect?: (choiceText: string) => void }} [options]
 */
export function createChoiceOverlay(stageEl, { onSelect } = {}) {
  /** @type {any} */
  let el = null;
  /** @type {string[]} */
  let currentChoices = [];
  /** @type {string[] | null} */
  let pendingChoices = null;
  let visible = false;
  let waiting = false;
  let pick = onSelect;
  let disposed = false;

  const stopClick = (/** @type {any} */ event) => { event?.stopPropagation?.(); };

  function getDoc() {
    return stageEl?.ownerDocument || globalThis.document || null;
  }

  function ensureElement() {
    if (el) return el;
    const doc = getDoc();
    if (!stageEl || typeof doc?.createElement !== 'function') return null;
    el = doc.createElement('div');
    el.className = 'adv-choices';
    el.setAttribute?.('role', 'group');
    el.setAttribute?.('aria-label', '对话分支选项');
    el.hidden = true;
    el.addEventListener?.('click', stopClick);
    stageEl.appendChild?.(el);
    return el;
  }

  function clearDom() {
    if (!el) return;
    if (typeof el.replaceChildren === 'function') el.replaceChildren();
    else if ('innerHTML' in el) el.innerHTML = '';
    el.hidden = true;
  }

  function clear() {
    currentChoices = [];
    pendingChoices = null;
    visible = false;
    waiting = false;
    clearDom();
  }

  /**
   * Holds the place of choices that are still being thought of.
   * @param {string} note
   */
  function wait(note) {
    if (disposed) return;
    clear();
    waiting = true;
    const container = ensureElement();
    const doc = getDoc();
    if (!container || typeof doc?.createElement !== 'function') return;
    const line = doc.createElement('div');
    line.className = 'adv-choice-btn';
    line.setAttribute?.('role', 'status');
    line.textContent = note;
    container.appendChild?.(line);
    container.hidden = false;
  }

  /** @param {unknown} rawChoices */
  function queue(rawChoices) {
    if (disposed) return false;
    const choices = normalizeTurnChoices(rawChoices);
    pendingChoices = choices.length >= MIN_TURN_CHOICES ? choices : null;
    return Boolean(pendingChoices);
  }

  /** @param {boolean} [canShow] */
  function flush(canShow = true) {
    const queued = pendingChoices;
    pendingChoices = null;
    if (!canShow || !queued) return false;
    return show(queued);
  }

  /** @param {number} index */
  function selectIndex(index) {
    if (disposed || !visible || index < 0 || index >= currentChoices.length) return false;
    const text = currentChoices[index];
    clear();
    pick?.(text);
    return true;
  }

  /**
   * @param {unknown} rawChoices
   * @param {{ label: string, run: () => void }[]} [tools] buttons under the choices
   * @param {(choiceText: string) => void} [onPick] what picking one does, when it is not saying it
   */
  function show(rawChoices, tools = [], onPick = onSelect) {
    if (disposed) return false;
    const choices = normalizeTurnChoices(rawChoices);
    if (choices.length < MIN_TURN_CHOICES) {
      clear();
      return false;
    }
    currentChoices = choices;
    pick = onPick;
    visible = true;
    waiting = false;
    const container = ensureElement();
    const doc = getDoc();
    if (container && typeof doc?.createElement === 'function') {
      clearDom();
      choices.forEach((choiceText, idx) => {
        const btn = doc.createElement('button');
        btn.type = 'button';
        btn.className = 'adv-choice-btn';
        if (btn.dataset) btn.dataset.choiceIndex = String(idx);
        btn.setAttribute?.('data-choice-index', String(idx));
        btn.textContent = `${idx + 1}. ${choiceText}`;
        btn.onclick = (/** @type {any} */ event) => {
          event?.stopPropagation?.();
          selectIndex(idx);
        };
        container.appendChild?.(btn);
      });
      if (tools.length) {
        const row = doc.createElement('div');
        row.className = 'adv-choice-tools';
        for (const { label, run } of tools) {
          const btn = doc.createElement('button');
          btn.type = 'button';
          btn.textContent = label;
          btn.onclick = (/** @type {any} */ event) => {
            event?.stopPropagation?.();
            run();
          };
          row.appendChild?.(btn);
        }
        container.appendChild?.(row);
      }
      container.hidden = false;
    }
    return true;
  }

  /**
   * Selects choice 1..4 on bare digit keydown outside editable elements.
   * @param {any} event
   * @returns {boolean}
   */
  function handleKey(event) {
    if (disposed || !visible || !event) return false;
    if (event.ctrlKey || event.altKey || event.metaKey || event.repeat || event.isComposing || event.keyCode === 229) {
      return false;
    }
    if (isTypingElement(event.target) || isTypingElement(getDoc()?.activeElement)) return false;
    const key = typeof event.key === 'string' ? event.key : '';
    if (key.length !== 1 || key < '1' || key > '4') return false;
    const index = Number(key) - 1;
    if (index < 0 || index >= currentChoices.length) return false;
    event.preventDefault?.();
    event.stopPropagation?.();
    return selectIndex(index);
  }

  function dispose() {
    clear();
    disposed = true;
    el?.removeEventListener?.('click', stopClick);
    el?.remove?.();
    el = null;
  }

  return {
    show,
    wait,
    queue,
    flush,
    clear,
    handleKey,
    dispose,
    isVisible: () => visible,
    isWaiting: () => waiting,
    get choices() { return [...currentChoices]; },
    get element() { return el; },
  };
}
