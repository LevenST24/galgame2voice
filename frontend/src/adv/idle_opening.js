// @ts-check
// Lets the character speak first when the player has been quiet for a while, or is back after hours (「主动开口」).
import { SILENCE } from './textbox.js';

const ACTIVITY = ['pointerdown', 'keydown', 'wheel', 'input', 'visibilitychange'];
// The same break after which the model is told how long the player was away (story_clock.py).
const AWAY_MS = 4 * 3600000;
// Time to see the stage and the last line, or to start typing.
const GREET_AFTER_MS = 5000;

/**
 * The character speaks once and then waits for the player's own words, so a page left open
 * cannot keep asking the model. After hours away the character says hello shortly after the player is back.
 * @param {{
 *   doc: any, clock: { setTimeout: Function, clearTimeout: Function },
 *   isReady: () => boolean, getMessages: () => Record<string, any>[] | undefined, speak: (text: string) => unknown,
 *   now?: () => number,
 * }} options
 */
export function createIdleOpening({ doc, clock, isReady, getMessages, speak, now = Date.now }) {
  /** @type {any} */
  let timer = null;
  let minutes = 0;
  /** @type {any} the last message already greeted, so that a hello which cannot be sent is not tried again */
  let greeted = null;

  /** The message the player comes back to after hours, if any. */
  const leftAt = () => {
    const last = (getMessages() || []).at(-1);
    return last?.role === 'assistant' && now() - last.ts >= AWAY_MS && last.ts !== greeted ? last : null;
  };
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
      if (doc.visibilityState !== 'hidden' && isReady()) {
        const left = leftAt();
        const may = left || mayLead();
        if (left) greeted = left.ts;
        if (may) speak(SILENCE);
      }
      restart();
    }, leftAt() ? GREET_AFTER_MS : minutes * 60000) : null;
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
