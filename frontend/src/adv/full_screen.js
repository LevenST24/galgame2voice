// @ts-check
/**
 * full_screen.js - The 「全屏」 button: the stage without the browser's tabs and address bar.
 *
 * The whole page goes full screen, not the stage alone, so settings and dialogs still show.
 * A browser that cannot do it (Safari on an iPhone) gets no button.
 */
const ICON = {
  enter: '<path d="M8 3H3v5M16 3h5v5M8 21H3v-5M16 21h5v-5"/>',
  leave: '<path d="M3 8h5V3M21 8h-5V3M3 16h5v5M21 16h-5v5"/>',
};

/** @param {Document} doc */
async function toggle(doc) {
  const keyboard = /** @type {any} */ (doc.defaultView?.navigator)?.keyboard;
  try {
    if (doc.fullscreenElement) {
      keyboard?.unlock?.();
      await doc.exitFullscreen();
      return;
    }
    await doc.documentElement.requestFullscreen({ navigationUI: 'hide' });
  } catch { return; }
  // Esc closes the open panel, as in the window. Where the browser allows it, leaving takes holding Esc.
  try { await keyboard?.lock?.(['Escape']); } catch { /* Esc leaves full screen at once */ }
}

/**
 * @param {Document} doc
 * @param {(el: any, type: string, handler: (event: any) => void) => void} listen
 * @param {{ icon?: boolean, onClick?: (event: any, button: HTMLButtonElement) => void }} [options]
 * @returns {HTMLButtonElement | null}
 */
export function createFullScreenButton(doc, listen, { icon = false, onClick } = {}) {
  if (!doc.fullscreenEnabled) return null;
  const button = doc.createElement('button');
  button.type = 'button';
  button.dataset.action = 'full_screen';
  function sync() {
    const on = Boolean(doc.fullscreenElement);
    const label = on ? '退出全屏' : '全屏';
    if (icon) {
      button.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${on ? ICON.leave : ICON.enter}</svg>`;
      button.title = label;
    } else button.textContent = label;
    button.setAttribute('aria-label', label);
  }
  sync();
  listen(button, 'click', event => { onClick?.(event, button); toggle(doc); });
  listen(doc, 'fullscreenchange', sync);
  return button;
}
