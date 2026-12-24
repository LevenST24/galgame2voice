// @ts-check
/**
 * story_opening.js - 「设个开场」: the situation a new chat begins with, picked from a few or written
 * by the player. It is kept with the chat (`advOpening`), so the character knows it from then on.
 */
import { MAX_OPENING_CHARS } from '../session_data.js';

// 「我」 is the player and 「你」 the character, as the server tells the model.
export const OPENINGS = [
  '突然下起大雨，我们挤在同一个屋檐下躲雨',
  '约好一起出门，你已经先到了，正在等我',
  '昨天刚吵了一架，今天又碰面了',
  '深夜睡不着，我给你打了个电话',
];

/**
 * @param {{
 *   overlay: any,
 *   getSession: () => any,
 *   save: (opening: string) => any,
 *   begin: () => void,
 *   focusInput: () => void,
 *   onNotice: (message: string, kind: 'info' | 'error') => void,
 * }} options `save` settles once the server has the opening; `begin` lets the character speak first.
 */
export function createStoryOpening({ overlay, getSession, save, begin, focusInput, onNotice }) {
  let saving = false;

  /** @param {string} text @param {boolean} characterFirst */
  async function start(text, characterFirst) {
    const session = getSession();
    if (!session || saving) return;
    saving = true;
    try {
      await save(text);
    } catch (error) {
      onNotice(`开场没有存好：${/** @type {Error} */ (error).message}`, 'error');
      return;
    } finally {
      saving = false;
    }
    // Another chat may have been opened, or a message sent, while it was being stored.
    if (getSession()?.id !== session.id || session.messages?.some((/** @type {any} */ m) => m.role === 'user')) return;
    if (characterFirst) { begin(); return; }
    onNotice(text ? '开场设好了，你先说吧。' : '这段聊天没有开场了。', 'info');
    focusInput();
  }

  function ask() {
    const session = getSession();
    if (!session || saving) return;
    /** @type {any} */
    let box = null;
    const own = () => String(box?.value || '').trim();
    /** @param {boolean} characterFirst */
    const useOwn = characterFirst => {
      const text = own();
      if (!text && (characterFirst || !session.settings?.advOpening)) { box?.focus?.(); return; }
      overlay.clear();
      start(text, characterFirst);
    };
    const shown = overlay.show(OPENINGS, [
      { label: '从这里开始', run: () => useOwn(true) },
      { label: '我先说', run: () => useOwn(false) },
      { label: '不用了', run: () => overlay.clear() },
    ], (/** @type {string} */ text) => start(text, true));
    const element = overlay.element;
    if (!shown || !element) return;
    box = element.ownerDocument.createElement('textarea');
    box.className = 'adv-choice-btn';
    box.rows = 2;
    box.maxLength = MAX_OPENING_CHARS;
    box.placeholder = '或者自己写：在哪里，发生了什么。「我」是你自己，「你」是对方';
    box.setAttribute('aria-label', '自己写开场');
    box.value = session.settings?.advOpening || '';
    Object.assign(box.style, { resize: 'none', userSelect: 'text' });
    box.addEventListener('keydown', (/** @type {any} */ event) => {
      event.stopPropagation();
      if (event.isComposing || event.keyCode === 229) return;
      if (event.key === 'Escape') { overlay.clear(); focusInput(); }
      if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); useOwn(true); }
    });
    element.insertBefore(box, element.lastElementChild);
  }

  return { ask };
}
