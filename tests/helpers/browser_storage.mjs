// localStorage with a quota, and chats to put in it.
import { loadState } from '../../frontend/src/store.js';

export const CHAT_KEY = 'gal2voice.chat.v1';

export class BrowserStorage {
  values = new Map();
  limit = Infinity;
  writes = 0;
  getItem(key) { return this.values.get(key) ?? null; }
  removeItem(key) { this.values.delete(key); }
  setItem(key, value) {
    if (key === CHAT_KEY) this.writes++;
    let size = value.length;
    for (const [stored, data] of this.values) if (stored !== key) size += data.length;
    if (size > this.limit) throw Object.assign(new Error('quota'), { name: 'QuotaExceededError' });
    this.values.set(key, value);
  }
}

export const chat = (id, messages = [], extra = {}) => ({
  id, title: id, createdAt: 1, updatedAt: 2, settings: {}, ...extra,
  messages: messages.map((message, i) => ({ id: `${id}_${i}`, role: 'user', content: '', ts: i + 1, ...message })),
});

/** Opens the page on a browser that holds `stored`: raw text, or the chats of a healthy record. */
export function openBrowser(stored, activeId) {
  globalThis.localStorage = new BrowserStorage();
  const raw = Array.isArray(stored) ? JSON.stringify({ sessions: stored, activeId, global: {} }) : stored;
  if (raw !== undefined) localStorage.values.set(CHAT_KEY, raw);
  loadState();
}
