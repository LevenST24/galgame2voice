// @ts-check
/**
 * story_opening.js - 「设个开场」: the situation a new chat begins with, picked from a few or written
 * by the player. It is kept with the chat (`advOpening`), so the character knows it from then on.
 */
import { requestJson } from '../request.js';
import { MAX_OPENING_CHARS } from '../session_data.js';

// 「我」 is the player and 「你」 the character, as the server tells the model.
export const OPENINGS = [
  '突然下起大雨，我们挤在同一个屋檐下躲雨',
  '约好一起出门，你已经先到了，正在等我',
  '昨天刚吵了一架，今天又碰面了',
  '深夜睡不着，我给你打了个电话',
];
// The server gives the model 45 s, and answers with the reason when that is not enough.
const TIMEOUT_MS = 60000;
const MAX_AVOIDED = 12;

/**
 * @param {{
 *   overlay: any,
 *   getSession: () => any,
 *   save: (opening: string) => any,
 *   begin: () => void,
 *   focusInput: () => void,
 *   onNotice: (message: string, kind: 'info' | 'error') => void,
 *   request?: typeof requestJson,
 * }} options `save` settles once the server has the opening; `begin` lets the character speak first.
 */
export function createStoryOpening({ overlay, getSession, save, begin, focusInput, onNotice, request = requestJson }) {
  let saving = false;
  let latest = 0;
  // What the model thought of for this chat, so that asking again brings others.
  /** @type {string[]} */
  let offered = [];
  let offeredFor = '';

  /**
   * Asks the model for situations that suit this character.
   * @param {string[]} shown what to go back to when that fails @param {string} written the player's own text so far
   */
  async function think(shown, written) {
    const session = getSession();
    if (!session || overlay.isWaiting()) return;
    if (session.id !== offeredFor) offered = [];
    offeredFor = session.id;
    const mine = ++latest;
    overlay.wait('正在想适合的开场…');
    let ideas = null, problem = '';
    try {
      ({ ideas } = await request(`/api/chat/sessions/${encodeURIComponent(session.id)}/opening-ideas`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ voice_profile_id: session.settings?.voiceProfileId || null, avoid: offered }),
      }, { timeoutMs: TIMEOUT_MS }));
    } catch (error) {
      problem = /** @type {Error} */ (error).message;
    }
    if (mine !== latest || !overlay.isWaiting()) return;
    if (!problem && offer(ideas, written)) {
      offered = [...offered, ...overlay.choices].slice(-MAX_AVOIDED);
      return;
    }
    offer(shown, written);
    onNotice(problem || '这次没想出合适的情景，再点一次试试。', 'error');
  }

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
    offer(OPENINGS, session.settings?.advOpening || '');
  }

  /** @param {any} openings @param {string} written @returns {boolean} whether there was anything to pick */
  function offer(openings, written) {
    const session = getSession();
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
    const shown = overlay.show(openings, [
      { label: '从这里开始', run: () => useOwn(true) },
      { label: '我先说', run: () => useOwn(false) },
      { label: openings === OPENINGS ? '按角色想几个' : '换几个', run: () => think(openings, String(box?.value || '')) },
      { label: '不用了', run: () => overlay.clear() },
    ], (/** @type {string} */ text) => start(text, true));
    const element = overlay.element;
    if (!shown || !element) return shown;
    box = element.ownerDocument.createElement('textarea');
    box.className = 'adv-choice-btn';
    box.rows = 2;
    box.maxLength = MAX_OPENING_CHARS;
    box.placeholder = '或者自己写：在哪里，发生了什么。「我」是你自己，「你」是对方';
    box.setAttribute('aria-label', '自己写开场');
    box.value = written;
    Object.assign(box.style, { resize: 'none', userSelect: 'text' });
    box.addEventListener('keydown', (/** @type {any} */ event) => {
      event.stopPropagation();
      if (event.isComposing || event.keyCode === 229) return;
      if (event.key === 'Escape') { overlay.clear(); focusInput(); }
      if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); useOwn(true); }
    });
    element.insertBefore(box, element.lastElementChild);
    return true;
  }

  return { ask };
}
