// @ts-check
/**
 * chat_namer.js - A chat starts out named after the player's first words, often just 「你好」. After a
 * few exchanges the model names it after what it is about, once. A name the player gave is left alone.
 */
import { requestJson } from './request.js';
import { autoTitle } from './store.js';

const ENOUGH = 3;
/** When it did not work out, it is tried again this many messages of the player later. */
const RETRY_AFTER = 6;

/** @param {{ onNamed: () => void, request?: typeof requestJson }} options */
export function createChatNamer({ onNamed, request = requestJson }) {
  /** @type {Map<string, number>} how much the player had said when each chat was last asked about */
  const asked = new Map();

  return async function nameChat(/** @type {import('./session_data.js').ChatSession | null | undefined} */ session) {
    if (!session) return;
    const said = session.messages.filter(message => message.role === 'user' && !message.failed).length;
    if (said < ENOUGH || said < (asked.get(session.id) ?? 0) + RETRY_AFTER && asked.has(session.id)) return;
    const first = { ...session, title: '' };
    const current = session.title;
    if (!autoTitle(first) || first.title !== current) return;
    asked.set(session.id, said);
    try {
      const { title } = await request(`/api/chat/sessions/${encodeURIComponent(session.id)}/name`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ current }),
      }, { timeoutMs: 60000 });
      // The player may have renamed it while the model was thinking.
      if (!title || title === current || session.title !== current) return;
      session.title = title;
      onNamed();
    } catch { /* The chat keeps its first words. */ }
  };
}
