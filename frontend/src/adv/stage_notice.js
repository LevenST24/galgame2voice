// @ts-check
/**
 * stage_notice.js - One-line notices on the ADV stage for what a finished turn unlocked:
 * an affection level-up, new milestones, an easter egg, a story event, or what the character will remember.
 *
 * The pill sits at the top centre of the stage, above the sprite and below the overlays, takes no
 * pointer input and is announced politely to screen readers. Notices queue and show one at a time.
 */

export const MAX_NOTICES_PER_TURN = 6;

/** @typedef {{ kind: 'level_up' | 'milestone' | 'easter_egg' | 'story_event' | 'place' | 'memory', badge: string, title: string }} StageNotice */

/** @param {unknown} value */
const text = (value) => (typeof value === 'string' ? value.trim() : '');

/**
 * The notices one finished turn earned, in the order they are shown.
 * @param {{ affection?: Record<string, any> | null, storyEvent?: Record<string, any> | null, remembered?: unknown[] | null } | null | undefined} meta
 * @returns {StageNotice[]}
 */
export function collectTurnStageNotices(meta) {
  const affection = meta?.affection && typeof meta.affection === 'object' ? meta.affection : null;
  const storyEvent = meta?.storyEvent && typeof meta.storyEvent === 'object' ? meta.storyEvent : null;
  /** @type {StageNotice[]} */
  const notices = [];
  const seen = new Set();
  /** @param {StageNotice['kind']} kind @param {string} badge @param {string} title */
  const add = (kind, badge, title) => {
    const key = `${kind}\u0000${title}`;
    if (!title || seen.has(key) || notices.length >= MAX_NOTICES_PER_TURN) return;
    seen.add(key);
    notices.push({ kind, badge, title });
  };
  if (affection?.level_up === true && Number.isInteger(affection.level)) {
    const name = text(affection.level_name);
    add('level_up', '好感提升', `Lv.${affection.level}${name ? ` ${name}` : ''}`);
  }
  for (const milestone of Array.isArray(affection?.new_milestones) ? affection.new_milestones : []) {
    add('milestone', '解锁里程碑', text(milestone?.title));
  }
  add('easter_egg', '触发彩蛋', text(affection?.easter_egg?.title));
  add('story_event', '剧情事件', text(storyEvent?.title));
  for (const note of Array.isArray(meta?.remembered) ? meta.remembered : []) add('memory', '记住了', text(note));
  return notices;
}

/**
 * @param {HTMLElement | null | undefined} stageEl
 * @param {{ durationMs?: number, clock?: { setTimeout: (fn: () => void, ms: number) => any, clearTimeout: (id: any) => void } }} [options]
 */
export function createStageNotice(stageEl, { durationMs = 3600, clock } = {}) {
  const timers = clock || {
    setTimeout: (/** @type {() => void} */ fn, /** @type {number} */ ms) => globalThis.setTimeout(fn, ms),
    clearTimeout: (/** @type {any} */ id) => globalThis.clearTimeout(id),
  };
  /** @type {StageNotice[]} */
  const queue = [];
  /** @type {any} */
  let timer = null;
  /** @type {any} */
  let el = null;
  /** @type {any} */
  let badgeEl = null;
  /** @type {any} */
  let titleEl = null;
  /** @type {StageNotice | null} */
  let current = null;
  let disposed = false;

  function ensureElement() {
    if (el) return el;
    const doc = stageEl?.ownerDocument || globalThis.document;
    if (!stageEl || typeof doc?.createElement !== 'function') return null;
    el = doc.createElement('div');
    el.className = 'adv-stage-notice';
    el.setAttribute?.('role', 'status');
    el.setAttribute?.('aria-live', 'polite');
    el.hidden = true;
    badgeEl = doc.createElement('b');
    titleEl = doc.createElement('span');
    el.appendChild?.(badgeEl);
    el.appendChild?.(titleEl);
    stageEl.appendChild?.(el);
    return el;
  }

  function showNext() {
    timer = null;
    current = queue.shift() || null;
    if (!current) {
      if (el) el.hidden = true;
      return;
    }
    const node = ensureElement();
    if (node) {
      badgeEl.textContent = current.badge;
      titleEl.textContent = current.title;
      if (node.dataset) node.dataset.kind = current.kind;
      node.hidden = false;
    }
    timer = timers.setTimeout(showNext, durationMs);
  }

  return {
    /** @param {StageNotice[] | null | undefined} notices */
    enqueue(notices) {
      if (disposed || !Array.isArray(notices) || notices.length === 0) return;
      queue.push(...notices.filter(n => n && n.title));
      if (!current && timer === null) showNext();
    },
    clear() {
      queue.length = 0;
      if (timer !== null) timers.clearTimeout(timer);
      timer = null;
      current = null;
      if (el) el.hidden = true;
    },
    dispose() {
      this.clear();
      disposed = true;
      el?.remove?.();
      el = badgeEl = titleEl = null;
    },
    get current() { return current; },
    get pending() { return queue.length; },
    get element() { return el; },
  };
}
