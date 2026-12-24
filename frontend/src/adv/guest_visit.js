// @ts-check
/**
 * guest_visit.js - 「请人来」: a second character joins this chat, or leaves it. The model writes both
 * (chat_pipelines/guest.py); whoever says a line is in `act.by`, which is empty for the chat's own character.
 */
import { addChoiceBox } from './choice_overlay.js';

const MAX_SHOWN = 4;

/** @param {any} line @param {string} name the chat's own character @returns {string} */
export const speakerOf = (line, name) => line?.act?.by || name;

/**
 * @param {{
 *   overlay: any,
 *   getSession: () => any,
 *   listCharacters: () => { id: number, name: string }[],
 *   save: (guest: number | null) => any,
 *   send: (text: string) => void,
 *   focusInput: () => void,
 *   onNotice: (message: string, kind: 'info' | 'error') => void,
 * }} options `save` settles once the server knows who is here.
 */
export function createGuestVisit({ overlay, getSession, listCharacters, save, send, focusInput, onNotice }) {
  let busy = false;
  const others = () => listCharacters().filter(one => one.id !== getSession()?.settings?.voiceProfileId && one.name?.trim());
  const here = () => others().find(one => one.id === getSession()?.settings?.advGuest) || null;

  /** @param {number | null} guest @param {string} words */
  async function change(guest, words) {
    if (busy) return;
    busy = true;
    const session = getSession();
    overlay.clear();
    try {
      await save(guest);
      // Another chat may have been opened meanwhile.
      if (getSession() === session) send(`【${words}】`);
    } catch (error) {
      onNotice(`没有成功：${/** @type {Error} */ (error).message}`, 'error');
    } finally {
      busy = false;
    }
  }

  /** @param {string} [find] */
  function ask(find = '') {
    const everyone = others();
    const shown = everyone.filter(one => one.name.toLowerCase().includes(find.toLowerCase())).slice(0, MAX_SHOWN);
    if (!shown.length) { onNotice(`没有叫「${find}」的角色`, 'info'); return; }
    const come = (/** @type {{ id: number, name: string }} */ one) => change(one.id, `${one.name.trim()}来了`);
    if (shown.length === 1) { come(shown[0]); return; }
    const names = shown.map(one => one.name.trim());
    overlay.show(names, [{ label: '算了', run: () => overlay.clear() }], (/** @type {string} */ name) => come(shown[names.indexOf(name)]));
    if (everyone.length <= MAX_SHOWN) return;
    /** @type {any} */
    const box = addChoiceBox(overlay, {
      label: '找一个角色', placeholder: '写名字找别的角色，按回车', maxLength: 40, value: find,
      onEnter: () => ask(String(box?.value || '').trim()), onEscape: focusInput,
    });
  }

  return {
    ask,
    here,
    /** The button for it; none when there is nobody else to ask. */
    tools() {
      const guest = here();
      if (guest) return [{ label: '听你们聊', run: () => { overlay.clear(); send('【我先不说话，听你们聊】'); } }, { label: `让${guest.name}先走`, run: () => change(null, `${guest.name.trim()}先走了`) }];
      const everyone = others();
      return everyone.length ? [{ label: everyone.length === 1 ? `请${everyone[0].name}来` : '请人来', run: () => ask() }] : [];
    },
  };
}
