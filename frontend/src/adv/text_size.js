// @ts-check
/**
 * text_size.js - How large the character's lines are written on the stage.
 *
 * Kept in this browser: a phone and a computer opening the same chat want different sizes.
 * The styles read `--adv-type`; the lines are split into pages again after a change, as after a resize.
 */
export const TEXT_SIZE_STORAGE_KEY = 'g2v.textSize.v1';
export const TEXT_SIZE = { min: 100, max: 160, step: 10, normal: 100 };

/** Percent; the usual size when nothing sensible was kept. */
export function getTextSize() {
  let kept = NaN;
  try { kept = Number(globalThis.localStorage?.getItem(TEXT_SIZE_STORAGE_KEY) || NaN); } catch { /* the usual size */ }
  return Number.isFinite(kept) ? Math.min(TEXT_SIZE.max, Math.max(TEXT_SIZE.min, kept)) : TEXT_SIZE.normal;
}

/** @param {number} percent */
function apply(percent) {
  globalThis.document?.documentElement?.style?.setProperty?.('--adv-type', String(percent / 100));
}

/** @param {HTMLElement} root the text box, whose own unit the size multiplies */
export function useTextSize(root) {
  apply(getTextSize());
  root.style.setProperty?.('--t', 'calc(var(--u) * var(--adv-type, 1))');
}

/** @param {number} percent */
export function setTextSize(percent) {
  if (percent === getTextSize()) return;
  try { globalThis.localStorage?.setItem(TEXT_SIZE_STORAGE_KEY, String(percent)); } catch { /* lasts until the page closes */ }
  apply(percent);
  globalThis.window?.dispatchEvent?.(new Event('resize'));
}
