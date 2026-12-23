// @ts-check
/**
 * line_favorites.js - Persistent voiced-line / quote bookmarks (名台词收藏) store for ADV LOG.
 *
 * Stores up to MAX_LINE_FAVORITES (200) stable line keys in localStorage with FIFO eviction,
 * falling back cleanly to an in-memory Set when storage is unavailable or throws.
 */

export const LINE_FAVORITES_STORAGE_KEY = 'g2v.lineFavorites.v1';
export const MAX_LINE_FAVORITES = 200;

/**
 * Computes a compact 32-bit FNV-1a digest for line text stability.
 * @param {unknown} zh
 * @param {unknown} ja
 * @returns {string}
 */
function textDigest(zh, ja) {
  const z = typeof zh === 'string' ? zh.trim() : '';
  const j = typeof ja === 'string' ? ja.trim() : '';
  if (!z && !j) return '';
  const raw = `${z}\u0000${j}`;
  let hash = 0x811c9dc5;
  for (let i = 0; i < raw.length; i += 1) {
    hash ^= raw.charCodeAt(i);
    hash = Math.imul(hash, 0x01000193);
  }
  return (hash >>> 0).toString(36);
}

/**
 * Builds a render-stable key for an assistant line or legacy message.
 * Uses serverId / serverMessageId when present; otherwise combines sessionId,
 * messageId, lineIndex, and a deterministic text digest.
 * @param {{
 *   sessionId?: string | number | null,
 *   serverId?: string | number | null,
 *   serverMessageId?: string | number | null,
 *   messageId?: string | number | null,
 *   lineIndex?: number | null,
 *   zh?: string | null,
 *   ja?: string | null,
 * } | null | undefined} input
 * @returns {string}
 */
export function makeLineFavoriteKey(input) {
  if (!input || typeof input !== 'object') return '';
  const idx = Number.isInteger(input.lineIndex) && /** @type {number} */ (input.lineIndex) >= 0
    ? String(input.lineIndex)
    : 'legacy';
  const rawServerId = input.serverId ?? input.serverMessageId;
  if (typeof rawServerId === 'number' && Number.isSafeInteger(rawServerId) && rawServerId > 0) {
    return `srv:${rawServerId}:${idx}`;
  }
  if (typeof rawServerId === 'string' && rawServerId.trim()) {
    return `srv:${rawServerId.trim()}:${idx}`;
  }
  if (typeof input.messageId === 'string') {
    const m = /^m_(\d+)$/.exec(input.messageId.trim());
    if (m) {
      const parsed = Number(m[1]);
      if (Number.isSafeInteger(parsed) && parsed > 0) return `srv:${parsed}:${idx}`;
    }
  }
  const sessionId = String(input.sessionId ?? '').trim();
  const messageId = String(input.messageId ?? '').trim();
  const digest = textDigest(input.zh, input.ja);
  if (!sessionId && !messageId && !digest) return '';
  return `loc:${sessionId}:${messageId}:${idx}:${digest}`;
}

/** @returns {Pick<Storage, 'getItem' | 'setItem'> & Partial<Pick<Storage, 'removeItem'>> | null} */
function defaultStorage() {
  try {
    return globalThis.localStorage || null;
  } catch {
    return null;
  }
}

/**
 * Creates a FIFO-bounded favorite-line key store backed by Storage with safe in-memory fallback.
 * @param {Pick<Storage, 'getItem' | 'setItem'> & Partial<Pick<Storage, 'removeItem'>> | null} [storage]
 * @param {number} [limit]
 */
export function createLineFavoritesStore(storage = defaultStorage(), limit = MAX_LINE_FAVORITES) {
  /** @type {Set<string>} */
  const items = new Set();

  function hydrate() {
    if (!storage || typeof storage.getItem !== 'function') return;
    try {
      const raw = storage.getItem(LINE_FAVORITES_STORAGE_KEY);
      if (!raw) return;
      const parsed = JSON.parse(raw);
      if (!Array.isArray(parsed)) return;
      /** @type {string[]} */
      const valid = [];
      const seen = new Set();
      for (const entry of parsed) {
        if (typeof entry !== 'string') continue;
        const key = entry.trim();
        if (!key || seen.has(key)) continue;
        seen.add(key);
        valid.push(key);
      }
      const kept = valid.length > limit ? valid.slice(valid.length - limit) : valid;
      items.clear();
      for (const key of kept) items.add(key);
    } catch {
      // Ignore corrupt or inaccessible storage; stay operational in memory.
    }
  }

  function persist() {
    if (!storage || typeof storage.setItem !== 'function') return;
    try {
      storage.setItem(LINE_FAVORITES_STORAGE_KEY, JSON.stringify([...items]));
    } catch {
      // Quota or security errors must not break toggling in memory.
    }
  }

  hydrate();

  return {
    /** @param {string} key */
    has(key) {
      return typeof key === 'string' && key.length > 0 && items.has(key);
    },
    /** @param {string} key @returns {boolean} */
    toggle(key) {
      if (typeof key !== 'string') return false;
      const normalized = key.trim();
      if (!normalized) return false;
      if (items.has(normalized)) {
        items.delete(normalized);
        persist();
        return false;
      }
      items.add(normalized);
      while (items.size > limit) {
        const oldest = items.values().next().value;
        if (oldest !== undefined) items.delete(oldest);
      }
      persist();
      return true;
    },
    /** @param {string} oldKey @param {string} newKey @returns {boolean} */
    replaceKey(oldKey, newKey) {
      if (typeof oldKey !== 'string' || typeof newKey !== 'string') return false;
      const from = oldKey.trim();
      const to = newKey.trim();
      if (!from || !to || from === to || !items.has(from)) return false;
      items.delete(from);
      items.add(to);
      persist();
      return true;
    },
    /** Reads the browser's stars again: another store may have changed them. */
    reload: hydrate,
    keys() {
      return [...items];
    },
    count() {
      return items.size;
    },
    clear() {
      items.clear();
      if (!storage) return;
      try {
        if (typeof storage.removeItem === 'function') {
          storage.removeItem(LINE_FAVORITES_STORAGE_KEY);
        } else if (typeof storage.setItem === 'function') {
          storage.setItem(LINE_FAVORITES_STORAGE_KEY, '[]');
        }
      } catch {
        // Ignore storage errors on clear.
      }
    },
  };
}

/**
 * Migrates mid-stream local favorite keys to persisted server-ID keys once `done` assigns `serverMessageId`.
 * @param {ReturnType<typeof createLineFavoritesStore> | null | undefined} store
 * @param {{ sessionId?: string | number | null, fromMessageId?: string | number | null, toMessage?: any }} [opts]
 * @returns {number}
 */
export function migrateFavoriteMessageKeys(store, { sessionId, fromMessageId, toMessage } = {}) {
  if (!fromMessageId || !toMessage) return 0;
  const targetStore = store || createLineFavoritesStore();
  let migrated = 0;
  const lines = Array.isArray(toMessage.lines) && toMessage.lines.length > 0 ? toMessage.lines : null;
  if (lines) {
    for (let i = 0; i < lines.length; i += 1) {
      const line = lines[i];
      const lineIndex = Number.isInteger(line?.index) && line.index >= 0 ? line.index : i;
      const oldKey = makeLineFavoriteKey({ sessionId, messageId: fromMessageId, lineIndex, zh: line?.zh, ja: line?.ja });
      const newKey = makeLineFavoriteKey({ sessionId, serverId: toMessage.serverMessageId, messageId: toMessage.id, lineIndex, zh: line?.zh, ja: line?.ja });
      if (oldKey && newKey && oldKey !== newKey && targetStore.replaceKey?.(oldKey, newKey)) migrated += 1;
    }
  } else {
    const oldKey = makeLineFavoriteKey({ sessionId, messageId: fromMessageId, lineIndex: null, zh: toMessage.content, ja: toMessage.japanese });
    const newKey = makeLineFavoriteKey({ sessionId, serverId: toMessage.serverMessageId, messageId: toMessage.id, lineIndex: null, zh: toMessage.content, ja: toMessage.japanese });
    if (oldKey && newKey && oldKey !== newKey && targetStore.replaceKey?.(oldKey, newKey)) migrated += 1;
  }
  return migrated;
}
