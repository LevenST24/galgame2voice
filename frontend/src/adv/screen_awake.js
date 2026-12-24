// @ts-check
/**
 * screen_awake.js - Listening is not touching: a screen that dims in the middle of a reply, or of a talk by voice, is
 * kept on. Each step of the conversation holds it for a few minutes more, so a stage left open still lets it sleep.
 *
 * Browsers offer this on https and on this computer only, and let go of it by themselves while the page is hidden.
 */
export const HOLD_MS = 5 * 60 * 1000;

/** @param {{ clock: { setTimeout: Function, clearTimeout: Function }, wakeLock?: any }} options */
export function createScreenAwake({ clock, wakeLock = globalThis.navigator?.wakeLock }) {
  /** @type {any} */
  let lock = null;
  /** @type {any} */
  let timer = null;
  let asking = false;

  function release() {
    if (timer !== null) clock.clearTimeout(timer);
    timer = null;
    const held = lock;
    lock = null;
    held?.release().catch(() => {});
  }

  async function hold() {
    if (!wakeLock) return;
    if (timer !== null) clock.clearTimeout(timer);
    timer = clock.setTimeout(release, HOLD_MS);
    if (asking || (lock && !lock.released)) return;
    asking = true;
    try {
      const granted = await wakeLock.request('screen');
      // Let go of while the browser was still deciding.
      if (timer === null) granted.release().catch(() => {}); else lock = granted;
    } catch { /* A low battery or a hidden page: the next step asks again. */ }
    asking = false;
  }

  return { hold, release };
}
