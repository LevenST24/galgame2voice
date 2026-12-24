// @ts-check
/**
 * player_actions.js - 「做个动作」: on the player's turn, a click on the character offers things to do
 * instead of saying something, such as 「摸摸你的头」. What is done is sent in brackets, and the model is
 * told that brackets hold an action (chat_pipelines/player_action.py).
 */
import { addChoiceBox } from './choice_overlay.js';

export const MAX_ACTION_CHARS = 80;
export const FACE_ACTIONS = ['摸摸你的头', '轻轻捏一下你的脸', '帮你理好头发', '凑近看着你的眼睛'];
export const BODY_ACTIONS = ['牵起你的手', '轻轻抱住你', '拉了拉你的袖子', '递给你一杯热饮'];
// Someone clicking through the lines may click once or twice more than there are lines.
const QUIET_MS = 900;

/** @param {string} text */
export const asAction = text => `（${text.trim().replace(/^[（(]+|[）)]+$/g, '')}）`;

/**
 * @param {{
 *   stage: HTMLElement,
 *   overlay: any,
 *   hit: (x: number, y: number) => 'face' | 'body' | null,
 *   isReady: () => boolean,
 *   input: { inputElement: any, draft: string, setDraft: (text: string) => void },
 *   send: (text: string) => void,
 *   now: () => number,
 *   onSkip?: () => void,
 *   moreTools?: () => { label: string, run: () => void }[],
 * }} options
 */
export function createPlayerActions({ stage, overlay, hit, isReady, input, send, now, onSkip, moreTools = () => [] }) {
  let lastClick = -Infinity;
  let wasTyping = false;

  const free = (/** @type {any} */ event) => isReady() && !overlay.isVisible() && !overlay.isWaiting()
    && !event.target?.closest?.('button, a, input, textarea, select, [role="dialog"], .adv-choices, .adv-textbox-root > *, .adv-layer-overlay, .adv-layer-quickmenu');

  /** @param {'face' | 'body'} where */
  function ask(where) {
    const act = (/** @type {string} */ text) => {
      overlay.clear();
      const words = input.draft.trim();
      // What is already written goes along, once the player has seen both together.
      if (words) { input.setDraft(`${asAction(text)}${words}`); input.inputElement?.focus?.(); }
      else send(asAction(text));
    };
    /** @type {any} */
    let box = null;
    const own = () => {
      const text = String(box?.value || '').trim();
      if (asAction(text) !== '（）') act(text); else box?.focus?.();
    };
    overlay.show(where === 'face' ? FACE_ACTIONS : BODY_ACTIONS, [
      { label: '照我写的做', run: own },
      ...(onSkip ? [{ label: '跳到之后', run: onSkip }] : []),
      ...moreTools(),
      { label: '算了', run: () => overlay.clear() },
    ], act);
    box = addChoiceBox(overlay, {
      label: '想做的动作', placeholder: '或者自己写：想做什么？例如：把外套披在你肩上',
      maxLength: MAX_ACTION_CHARS, onEnter: own, onEscape: () => input.inputElement?.focus?.(),
    });
  }

  // Before the stage's own handler, which may only now be ending the last line.
  function onClick(/** @type {any} */ event) {
    const quiet = now() - lastClick >= QUIET_MS;
    lastClick = now();
    if (event.button || !quiet || wasTyping || !free(event)) return;
    const where = hit(event.clientX, event.clientY);
    if (where) ask(where);
  }

  // On a phone a tap beside the input box only puts the keyboard away.
  function onDown(/** @type {any} */ event) {
    wasTyping = event.pointerType === 'touch' && Boolean(input.inputElement) && stage.ownerDocument.activeElement === input.inputElement;
  }

  function onMove(/** @type {any} */ event) {
    if (event.pointerType === 'touch') return;
    stage.style.cursor = free(event) && hit(event.clientX, event.clientY) ? 'pointer' : '';
  }

  stage.addEventListener('pointerdown', onDown, true);
  stage.addEventListener('pointermove', onMove);
  stage.addEventListener('click', onClick, true);

  return {
    ask,
    destroy() {
      stage.removeEventListener('pointerdown', onDown, true);
      stage.removeEventListener('pointermove', onMove);
      stage.removeEventListener('click', onClick, true);
      stage.style.cursor = '';
    },
  };
}
