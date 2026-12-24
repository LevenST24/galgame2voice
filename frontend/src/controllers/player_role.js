// @ts-check
/**
 * player_role.js - 「你在故事里是谁」 under the persona: who the player is to this character. Each
 * character has its own; what is typed is kept until 保存, also while another character is looked at.
 */
import { requestJson } from '../request.js';
import { charCount, tooLongMessage } from './voice_custom.js';

export const ROLE_MAX_CHARS = 1000;

/**
 * @param {{
 *   shared: any,
 *   catalog: { getVoiceProfiles: () => any[] },
 *   showToast: (message: string, kind?: string) => void,
 * }} deps
 */
export function createPlayerRole({ shared, catalog, showToast }) {
  /** @type {Map<number, string>} */
  const drafts = new Map();
  /** @type {number | null} */
  let shown = null;

  /** @param {number} id */
  const profile = (id) => catalog.getVoiceProfiles().find((p) => p.id === id);

  function hint() {
    const el = shared.dom.sPlayerRoleHint;
    if (el) el.textContent = shown !== null && drafts.has(shown) ? '改过了，点「保存」后生效。' : '';
  }

  /** Shows what was written for this character. @param {number | null} id */
  function show(id) {
    const box = shared.dom.sPlayerRole;
    if (!box) return;
    const found = id === null ? null : profile(id);
    shown = found ? id : null;
    box.disabled = !found;
    box.value = found ? drafts.get(found.id) ?? (found.player_role || '') : '';
    hint();
  }

  function onInput() {
    if (shown === null) return;
    const text = shared.dom.sPlayerRole.value;
    if (text.trim() === (profile(shown)?.player_role || '')) drafts.delete(shown);
    else drafts.set(shown, text);
    hint();
  }

  /** @returns {Promise<boolean>} false when something was not saved; the player has been told why */
  async function save() {
    for (const [id, draft] of [...drafts]) {
      const text = draft.trim();
      const target = profile(id);
      // The character has been deleted since.
      if (!target) { drafts.delete(id); continue; }
      if (charCount(text) > ROLE_MAX_CHARS) {
        showToast(`${tooLongMessage('你在故事里是谁', ROLE_MAX_CHARS, text)}设置未保存。`, 'error');
        return false;
      }
      try {
        await requestJson(`/api/voice/profiles/${id}`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ player_role: text }),
        });
      } catch (error) {
        const reason = String(/** @type {any} */ (error)?.message || error).replace(/[。.]$/, '');
        showToast(`「你在故事里是谁」没有保存：${reason}。`, 'error');
        return false;
      }
      // The list may have been read again meanwhile.
      const now = profile(id);
      if (now) now.player_role = text;
      if (drafts.get(id) === draft) drafts.delete(id);
    }
    hint();
    return true;
  }

  return { show, onInput, save, hasPending: () => drafts.size > 0, reset: () => { drafts.clear(); shown = null; } };
}
