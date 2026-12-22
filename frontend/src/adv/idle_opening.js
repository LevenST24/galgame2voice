// @ts-check
// Lets the character speak first when the player has been quiet for a while (「安静久了」).
import { SILENCE } from './textbox.js';

const ACTIVITY = ['pointerdown', 'keydown', 'wheel', 'input', 'visibilitychange'];

/**
 * The character speaks once and then waits for the player's own words, so a page left open
 * cannot keep asking the model.
 * @param {{
 *   doc: any, clock: { setTimeout: Function, clearTimeout: Function },
 *   isReady: () => boolean, getMessages: () => Record<string, any>[] | undefined, speak: (text: string) => unknown,
 * }} options
 */
export function createIdleOpening({ doc, clock, isReady, getMessages, speak }) {
  /** @type {any} */
  let timer = null;
  let minutes = 0;

  const mayLead = () => {
    const messages = getMessages() || [];
    const said = messages.findLast(message => message.role === 'user');
    return messages.at(-1)?.role !== 'user' && said?.content !== SILENCE;
  };
  /** Starts the wait over. */
  function restart() {
    if (timer !== null) clock.clearTimeout(timer);
    timer = minutes ? clock.setTimeout(() => {
      timer = null;
      if (doc.visibilityState !== 'hidden' && isReady() && mayLead()) speak(SILENCE);
      restart();
    }, minutes * 60000) : null;
  }
  for (const type of ACTIVITY) doc.addEventListener?.(type, restart, { capture: true, passive: true });

  return {
    restart,
    /** @param {unknown} setting minutes, or 'off' */
    configure(setting) {
      const next = Number(setting) || 0;
      if (next === minutes) return;
      minutes = next;
      restart();
    },
    destroy() {
      minutes = 0;
      restart();
      for (const type of ACTIVITY) doc.removeEventListener?.(type, restart, { capture: true });
    },
  };
}
