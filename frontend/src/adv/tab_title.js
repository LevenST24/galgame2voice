// @ts-check
/**
 * Says in the tab and taskbar title that the character has answered while the player is in another window.
 * @param {{
 *   doc: any, win?: any, getCharacter: () => any,
 *   controller: { on: (type: string, fn: (event: any) => void) => () => void },
 * }} options
 * @returns {() => void} puts the title back and stops
 */
export function createTabTitle({ doc, win = globalThis.window, getCharacter, controller }) {
  /** The page's own title while a notice stands in for it. @type {string | null} */
  let own = null;
  /** @param {string} text */
  const show = text => {
    if (doc.visibilityState !== 'hidden' && doc.hasFocus?.() !== false) return;
    own ??= doc.title;
    doc.title = `● ${text}`;
  };
  const clear = () => {
    if (own === null) return;
    doc.title = own;
    own = null;
  };
  // A hidden tab can hold the window's focus event back until it is shown, so either one will do.
  const onVisibility = () => { if (doc.visibilityState !== 'hidden') clear(); };
  doc.addEventListener?.('visibilitychange', onVisibility);
  win?.addEventListener?.('focus', clear);
  const offs = [
    controller.on('line', () => show(`${getCharacter()?.name || '角色'} 回复了`)),
    controller.on('error', () => show('回复没有完成')),
  ];
  return () => {
    for (const off of offs) off?.();
    doc.removeEventListener?.('visibilitychange', onVisibility);
    win?.removeEventListener?.('focus', clear);
    clear();
  };
}
