// @ts-check
/**
 * keyboard_fit.js - Keeps the whole stage above a phone's on-screen keyboard.
 *
 * The keyboard covers the page instead of shrinking it, and the browser only brings the line being
 * written into view: the send button below it stays covered. While the player writes on an upright
 * phone, the stage takes just the part of the screen that is still visible.
 */
const KEYBOARD_MIN = 120; // px; a browser's own bars coming and going hide less than this

/**
 * @param {{ field: HTMLElement, root: HTMLElement,
 *   listen: (el: any, type: string, handler: () => void) => void }} options
 */
export function createKeyboardFit({ field, root, listen }) {
  const view = globalThis.window?.visualViewport;
  if (!view) return;
  let fitted = false;

  function update() {
    const shell = /** @type {HTMLElement | null} */ (root.closest?.('.adv-shell') || null);
    const stage = /** @type {HTMLElement | null} */ (root.closest?.('.adv-stage') || null);
    if (!view || !shell || !stage) return;
    const doc = root.ownerDocument;
    const covered = doc.documentElement.clientHeight - view.height >= KEYBOARD_MIN;
    const zoomed = view.scale > 1.01;
    const upright = Boolean(globalThis.window?.matchMedia?.('(orientation: portrait)')?.matches);
    // Touching a button takes the focus off the field. The stage stays put then, or the button would
    // move away from under the finger.
    const fit = covered && !zoomed && upright && (fitted || doc.activeElement === field);
    if (!fit && !fitted) return;
    fitted = fit;
    shell.style.top = fit ? `${view.offsetTop}px` : '';
    shell.style.bottom = fit ? 'auto' : '';
    shell.style.height = stage.style.height = fit ? `${view.height}px` : '';
    stage.style.setProperty('--stage-vh', fit ? `${view.height / 100}px` : '');
  }

  listen(view, 'resize', update);
  listen(view, 'scroll', update);
}
