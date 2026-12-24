// @ts-check
/**
 * reply_ideas.js - 「帮我想几句」: asks the model for a few lines the player could say next and
 * offers them as choices. Whatever clears the choices (sending, another chat, leaving) also
 * drops a request still on its way.
 */
import { requestJson } from '../request.js';

// The server gives the model 45 s, and answers with the reason when that is not enough.
const TIMEOUT_MS = 60000;
const MAX_AVOIDED = 12;

/**
 * @param {{
 *   overlay: any,
 *   getSession: () => any,
 *   onNotice: (message: string, kind: 'info' | 'error') => void,
 *   onAct?: () => void,
 *   request?: typeof requestJson,
 * }} options
 */
export function createReplyIdeas({ overlay, getSession, onNotice, onAct, request = requestJson }) {
  /** @type {string[]} */
  let offered = [];
  let offeredFor = '';
  let latest = 0;

  async function ask() {
    const session = getSession();
    if (!session || overlay.isWaiting()) return;
    // Another set for the same moment should not bring the same lines back.
    const moment = `${session.id}:${session.messages?.length ?? 0}`;
    if (moment !== offeredFor) offered = [];
    offeredFor = moment;
    const mine = ++latest;
    overlay.wait('正在想可以怎么说…');
    let ideas = null, problem = '';
    try {
      ({ ideas } = await request(`/api/chat/sessions/${encodeURIComponent(session.id)}/reply-ideas`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ voice_profile_id: session.settings?.voiceProfileId || null, avoid: offered }),
      }, { timeoutMs: TIMEOUT_MS }));
    } catch (error) {
      problem = /** @type {Error} */ (error).message;
    }
    if (mine !== latest || !overlay.isWaiting()) return;
    const tools = [{ label: '换一批', run: ask }, { label: '自己写', run: () => overlay.clear() }, ...(onAct ? [{ label: '做个动作', run: onAct }] : [])];
    if (!problem && overlay.show(ideas, tools)) {
      offered = [...offered, ...overlay.choices].slice(-MAX_AVOIDED);
      return;
    }
    overlay.clear();
    onNotice(problem || '这次没想出合适的话，再点一次试试。', 'error');
  }

  return { ask };
}
