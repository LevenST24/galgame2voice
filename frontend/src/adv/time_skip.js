// @ts-check
/**
 * time_skip.js - 「跳到之后」: the story goes on later, such as 「第二天早上」. It is sent in 【】, which
 * the model is told moves the time (chat_pipelines/time_skip.py), and the stage takes that time of day.
 */
import { addChoiceBox } from './choice_overlay.js';

export const MAX_SKIP_CHARS = 60;
export const SKIPS = ['过了一会儿', '到了傍晚', '当天夜里', '第二天早上'];

/** What the stage should look like then; empty when the words do not say. @param {string} text */
export function timeOfDay(text) {
  const words = [['night', /夜|晚上|凌晨|睡前/], ['evening', /傍晚|黄昏|日落|夕阳|放学/], ['day', /早|清晨|天亮|上午|中午|午后|下午|白天/]];
  return String(words.find(([, said]) => /** @type {RegExp} */ (said).test(text))?.[0] || '');
}

/** @param {string} text */
const asSkip = text => text.trim().replace(/[【】\n]+/g, ' ').trim();

/**
 * @param {{
 *   overlay: any,
 *   getSession: () => any,
 *   setTime: (time: string) => any,
 *   pass: (caption: string) => void,
 *   send: (text: string) => void,
 *   focusInput: () => void,
 *   onNotice: (message: string, kind: 'info' | 'error') => void,
 * }} options `setTime` settles once the server knows the time of day; `pass` shows the stage going there.
 */
export function createTimeSkip({ overlay, getSession, setTime, pass, send, focusInput, onNotice }) {
  let leaving = false;

  /** @param {string} text */
  async function skip(text) {
    if (leaving) return;
    leaving = true;
    const session = getSession();
    overlay.clear();
    try {
      const time = timeOfDay(text);
      if (time) await setTime(time);
      // Another chat may have been opened meanwhile.
      if (getSession() !== session) return;
      pass(text);
      send(`【${text}】`);
    } catch (error) {
      onNotice(`没有跳过去：${/** @type {Error} */ (error).message}`, 'error');
    } finally {
      leaving = false;
    }
  }

  return {
    ask() {
      /** @type {any} */
      let box = null;
      const own = () => {
        const text = asSkip(String(box?.value || ''));
        if (text) skip(text); else box?.focus?.();
      };
      overlay.show(SKIPS, [
        { label: '跳到我写的时候', run: own },
        { label: '算了', run: () => overlay.clear() },
      ], skip);
      box = addChoiceBox(overlay, {
        label: '跳到什么时候', placeholder: '或者自己写，例如：三天后，雨停了的放学路上',
        maxLength: MAX_SKIP_CHARS, onEnter: own, onEscape: focusInput,
      });
    },
  };
}
