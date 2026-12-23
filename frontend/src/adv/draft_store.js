// @ts-check
/** Unsent text of each chat. It survives a page reload, but not closing the tab. */

const STORAGE_KEY = 'g2v_adv_drafts';

/**
 * @param {object} options
 * @param {() => [sessionId: string | undefined, text: string]} options.current The chat on screen and its unsent text.
 * @param {(target: any, type: string, handler: () => void) => void} options.listen
 * @param {any} [options.page]
 * @param {boolean} [options.disabled] Keep the drafts in memory only.
 */
export function createDraftStore({ current, listen, page = globalThis.window, disabled = false }) {
  /** @type {Map<string, string>} */
  const drafts = new Map();
  if (disabled) return drafts;
  try {
    const saved = JSON.parse(page.sessionStorage.getItem(STORAGE_KEY) || '{}');
    page.sessionStorage.removeItem(STORAGE_KEY);
    for (const [id, text] of Object.entries(saved)) if (typeof text === 'string') drafts.set(id, text);
  } catch { /* storage is blocked or damaged: start without drafts */ }
  if (page) {
    listen(page, 'pagehide', () => {
      const [id, text] = current();
      if (id !== undefined) drafts.set(id, text);
      const unsent = [...drafts].filter(([, draft]) => draft.trim());
      try {
        if (!unsent.length) page.sessionStorage.removeItem(STORAGE_KEY);
        else page.sessionStorage.setItem(STORAGE_KEY, JSON.stringify(Object.fromEntries(unsent)));
      } catch { /* storage is blocked or full: the drafts end with the page */ }
    });
  }
  return drafts;
}
