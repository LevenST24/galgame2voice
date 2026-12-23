// @ts-check
/**
 * hands_free.js - 「连续语音对话」: a talk begun with the microphone goes on with it.
 *
 * The reply turns its pages by itself, and once the voice has ended the microphone opens again. It ends when the player
 * stays silent, types, taps the microphone without having spoken, or leaves the stage. Off unless chosen, and kept in this
 * browser: it is about the microphone of this device.
 */
export const HANDS_FREE_STORAGE_KEY = 'g2v.handsFree.v1';
const TICK_MS = 250;
/** Times the microphone opens in a row without hearing a word. The browser listens for a few seconds each time. */
const SILENT_ROUNDS = 3;
export const SILENCE_NOTICE = '没听到你说话，麦克风先关了。再点一下麦克风就能接着聊。';

export function getHandsFree() {
  try { return globalThis.localStorage?.getItem(HANDS_FREE_STORAGE_KEY) === 'on'; } catch { return false; }
}

/** @param {boolean} on */
export function setHandsFree(on) {
  try { globalThis.localStorage?.setItem(HANDS_FREE_STORAGE_KEY, on ? 'on' : 'off'); } catch { /* stays off */ }
}

/**
 * @param {{
 *   clock: { setTimeout: Function, clearTimeout: Function },
 *   player: { state: string, auto: boolean, setAuto: (on: boolean) => void },
 *   input: any,
 *   listen: () => boolean,
 *   isListening: () => boolean,
 *   mayListen: () => boolean,
 *   isAway: () => boolean,
 *   getSession: () => any,
 *   notice: (text: string) => void,
 *   isOn?: () => boolean,
 * }} options `listen` opens the microphone; `isAway` is true while something covers the stage
 */
export function createHandsFree({ clock, player, input, listen, isListening, mayListen, isAway, getSession, notice, isOn = getHandsFree }) {
  /** @type {any} */
  let timer = null;
  let sessionId = '';
  let silentRounds = 0;
  // Turning automatic play off by hand holds for the rest of that reply.
  let turning = false;

  function stop() {
    if (timer !== null) clock.clearTimeout(timer);
    timer = null;
  }

  function tick() {
    timer = null;
    const session = getSession();
    if (!isOn() || isAway() || session?.id !== sessionId || player.state === 'error') return;
    if (player.state === 'input') {
      turning = false;
      if (!isListening() && !input.value.trim() && mayListen()) {
        if (session?.messages?.at(-1)?.failed) return;
        if (silentRounds >= SILENT_ROUNDS) { notice(SILENCE_NOTICE); return; }
        silentRounds += 1;
        if (listen() === false) return;
      }
    } else if (player.state !== 'suspended' && player.state !== 'idle') {
      silentRounds = 0;
      if (!turning) { turning = true; if (!player.auto) player.setAuto(true); }
    }
    timer = clock.setTimeout(tick, TICK_MS);
  }

  // What the microphone heard is put in the box without this event.
  input.addEventListener('input', stop);

  return {
    /** The microphone button was pressed. @param {boolean} opened */
    pressed(opened) {
      if (!opened && input.value.trim()) return; // 「说完了」: what was heard is about to be sent.
      stop();
      if (!opened || !isOn()) return;
      sessionId = getSession()?.id;
      silentRounds = 1;
      turning = false;
      timer = clock.setTimeout(tick, TICK_MS);
    },
    /** The microphone failed. Silence is no failure here: it listens again. @param {string} code */
    trouble(code) {
      if (timer === null) return false;
      if (code === 'no-speech') return true;
      stop();
      return false;
    },
    destroy() { stop(); input.removeEventListener('input', stop); },
  };
}
