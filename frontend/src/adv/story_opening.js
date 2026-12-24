// @ts-check
/**
 * story_opening.js - 「设个开场」: the situation a new chat begins with, picked from a few or written
 * by the player; those in the character's own pack come first. It is kept with the chat (`advOpening`), so the character knows it from then on.
 */
import { requestJson } from '../request.js';
import { openingLabel } from '../controllers/behavior_schema.js';
import { addChoiceBox, MAX_TURN_CHOICES } from './choice_overlay.js';

// 「我」 is the player and 「你」 the character, as the server tells the model.
export const OPENINGS = [
  '突然下起大雨，我们挤在同一个屋檐下躲雨',
  '约好一起出门，你已经先到了，正在等我',
  '昨天刚吵了一架，今天又碰面了',
  '深夜睡不着，我给你打了个电话',
];
// The server gives the model 45 s, and answers with the reason when that is not enough.
const TIMEOUT_MS = 60000;
const MAX_WRITTEN_CHARS = 300;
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
  // The openings in the character's pack, by the label they are picked with.
  /** @type {Map<string, string>} */
  let own = new Map();

  /**
   * Asks the model for situations that suit this character.
   * @param {string[]} shown what to go back to when that fails @param {string} written the player's own text so far
   * @param {((typed: string) => void) | null} more @param {boolean} ready
   */
  async function think(shown, written, more, ready) {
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
    offer(shown, written, more, ready);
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

  /** @param {any} session */
  async function readOwn(session) {
    const id = session.settings?.voiceProfileId;
    if (!id) return new Map();
    try {
      const { config } = await request(`/api/characters/${id}/behavior`, {}, { timeoutMs: 5000 });
      const written = Array.isArray(config?.openings) ? config.openings : [];
      return new Map(written.map((/** @type {any} */ entry) => [openingLabel(entry), entry.text]));
    } catch {
      return new Map(); // The ones every character has are still there.
    }
  }

  async function ask() {
    const session = getSession();
    if (!session || saving) return;
    const mine = ++latest;
    if (session.settings?.voiceProfileId) {
      own = await readOwn(session);
      if (mine !== latest || getSession()?.id !== session.id || overlay.isWaiting()) return;
    } else own = new Map();
    offerReady(0, written(session));
  }

  /** The player's own text for the box; one from the pack is picked, not edited. @param {any} session */
  function written(session) {
    const chosen = session.settings?.advOpening || '';
    return [...own.values()].includes(chosen) || [...chosen].length > MAX_WRITTEN_CHARS ? '' : chosen;
  }

  /** The ones that need no model, a few at a time. @param {number} from @param {string} text */
  function offerReady(from, text) {
    const all = [...own.keys(), ...OPENINGS];
    const next = from + MAX_TURN_CHOICES < all.length ? from + MAX_TURN_CHOICES : 0;
    // A last page of one has the one before it for company.
    const start = Math.min(from, all.length - 2);
    offer(all.slice(start, start + MAX_TURN_CHOICES), text,
      all.length > MAX_TURN_CHOICES ? (/** @type {string} */ typed) => offerReady(next, typed) : null, true);
  }

  /**
   * @param {any} openings @param {string} written
   * @param {((typed: string) => void) | null} [more] shows others that are ready
   * @param {boolean} [ready] these did not come from the model
   * @returns {boolean} whether there was anything to pick
   */
  function offer(openings, written, more = null, ready = false) {
    const session = getSession();
    /** @type {any} */
    let box = null;
    const typed = () => String(box?.value || '');
    /** @param {boolean} characterFirst */
    const useOwn = characterFirst => {
      const text = typed().trim();
      if (!text && (characterFirst || !session.settings?.advOpening)) { box?.focus?.(); return; }
      overlay.clear();
      start(text, characterFirst);
    };
    const shown = overlay.show(openings, [
      { label: '从这里开始', run: () => useOwn(true) },
      { label: '我先说', run: () => useOwn(false) },
      ...(more ? [{ label: '看别的', run: () => more(typed()) }] : []),
      { label: ready ? '按角色想几个' : '换几个', run: () => think(openings, typed(), more, ready) },
      { label: '不用了', run: () => overlay.clear() },
    ], (/** @type {string} */ text) => start(own.get(text) ?? text, true));
    if (!shown) return false;
    box = addChoiceBox(overlay, {
      label: '自己写开场', placeholder: '或者自己写：在哪里，发生了什么。「我」是你自己，「你」是对方',
      maxLength: MAX_WRITTEN_CHARS, value: written, onEnter: () => useOwn(true), onEscape: focusInput,
    });
    return true;
  }

  return { ask };
}
