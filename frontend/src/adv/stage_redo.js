// @ts-check
/**
 * stage_redo.js - 「换个回答」 in the name row of the input box: another answer to the last message
 * without opening 记录, as it comes or the way the player asks for.
 */
import { addChoiceBox } from './choice_overlay.js';
import { MAX_WISH_CHARS, WISHES } from './redo_wish.js';

/**
 * @param {{
 *   overlay: any,
 *   controller: {
 *     canRedo?: (message: any) => boolean, redo?: (message: any, wish?: string) => boolean,
 *     canSwap?: (message: any) => boolean, swap?: (message: any) => Promise<any | null>,
 *   },
 *   getSession: () => any,
 *   focusInput: () => void,
 *   showSession: (sessionId: string) => any,
 * }} options `showSession` puts the stage at the end of the chat, after the earlier reply came back.
 */
export function createStageRedo({ overlay, controller, getSession, focusInput, showSession }) {
  const last = () => getSession()?.messages?.at(-1);
  const can = () => Boolean(controller.canRedo?.(last()));

  async function swap(/** @type {any} */ message) {
    const id = getSession()?.id;
    overlay.clear();
    if (last() === message && await controller.swap?.(message) && getSession()?.id === id) showSession(id);
  }

  function ask() {
    const message = last();
    if (!can()) return;
    // The choices outlive the moment only until something else is sent; then they are for another reply.
    const redo = (/** @type {string} */ wish) => {
      overlay.clear();
      if (last() === message) controller.redo?.(message, wish);
    };
    /** @type {any} */
    let box = null;
    const own = () => {
      const wish = String(box?.value || '').trim();
      if (wish) redo(wish); else box?.focus?.();
    };
    overlay.show(WISHES, [
      { label: '随便换一个', run: () => redo('') },
      { label: '照我写的', run: own },
      ...(controller.canSwap?.(message) ? [{ label: '换回上一个', run: () => { swap(message); } }] : []),
      { label: '不用了', run: () => overlay.clear() },
    ], redo);
    box = addChoiceBox(overlay, {
      label: '对新回答的要求', placeholder: '或者自己写：想要什么样的回答？例如：别急着答应，先逗我一下',
      maxLength: MAX_WISH_CHARS, onEnter: own, onEscape: focusInput,
    });
  }

  return { can, ask };
}
