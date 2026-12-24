// @ts-check
/**
 * stage_star.js - The star beside the character's name: keeps the line on screen without opening LOG.
 *
 * LOG keeps a store of its own while it is open. This one reads the browser's stars again on each
 * return to the stage, so both show the same.
 */
import { createLineFavoritesStore, makeLineFavoriteKey, migrateFavoriteMessageKeys } from './line_favorites.js';
import { createSavedLines } from './saved_lines.js';

/**
 * @param {{
 *   getTurn: () => { sessionId: any, turnId: any },
 *   onToast?: (message: string, kind?: string) => void,
 *   onChange?: () => void,
 *   savedLines?: Partial<Parameters<typeof createSavedLines>[0]>,
 * }} options `onChange`: a star went back to what it was, because the server did not take it.
 */
export function createStageStar({ getTurn, onToast, onChange, savedLines }) {
  /** The stored reply of the turn on stage, which is known by another id than while it was written. @type {any} */
  let stored = null;
  /** @type {any} */
  let storedFor = null;
  const store = createLineFavoritesStore(undefined, Infinity);
  const { favorites } = createSavedLines({ store, onToast, onChange, ...savedLines });

  /** @param {any} line */
  function keyOf(line) {
    const { sessionId, turnId } = getTurn();
    if (!line || line.act?.aside || turnId == null) return '';
    const message = stored && storedFor === turnId ? stored : null;
    return makeLineFavoriteKey({
      sessionId, serverId: message?.serverMessageId, messageId: message?.id ?? turnId,
      lineIndex: line.index, zh: line.zh, ja: line.ja,
    });
  }

  return {
    /** Another place may have changed the stars. */
    refresh: store.reload,
    /** @param {any} line @returns {boolean | null} null when this line cannot be starred */
    has(line) {
      const key = keyOf(line);
      return key ? favorites.has(key) : null;
    },
    /** @param {any} line */
    toggle(line) {
      const key = keyOf(line);
      if (key) favorites.toggle(key);
    },
    /** The reply is stored: its stars move to its lasting id. @param {any} message @param {any} [logStore] LOG's store while it is open */
    settle(message, logStore) {
      const { sessionId, turnId } = getTurn();
      stored = message;
      storedFor = turnId;
      migrateFavoriteMessageKeys(logStore || favorites, { sessionId, fromMessageId: turnId, toMessage: message });
    },
  };
}
