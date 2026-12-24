// @ts-check
/**
 * reply_ideas.js - 「帮我想几句」: asks the model for a few lines the player could say next and
 * offers them as choices. Whatever clears the choices (sending, another chat, leaving) also
 * drops a request still on its way. With 「每次给我选项」 they are thought of while the player is
 * still reading the reply, and wait for the player's turn.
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
 *   onSkip?: () => void,
 *   isFree?: () => boolean,
 *   request?: typeof requestJson,
 * }} options `isFree`: whether choices may appear on their own now.
 */
export function createReplyIdeas({ overlay, getSession, onNotice, onAct, onSkip, isFree = () => true, request = requestJson }) {
  /** @type {string[]} */
  let offered = [];
  let offeredFor = '';
  let latest = 0;
  /** @type {{ reply: string, ideas: string[] | null, work: Promise<void> } | null} thought of ahead, not shown yet */
  let ahead = null;
  /** The set on show, for as long as it is. @type {{ reply: string, ideas: string[] | null, work: Promise<void> } | null} */
  let onShow = null;

  const lastReply = (/** @type {any} */ session) => {
    const last = session?.messages?.at(-1);
    return JSON.stringify([session?.id, last?.role, last?.content]);
  };

  /** @returns {Promise<string[]>} */
  async function think(/** @type {any} */ session) {
    // Another set for the same moment should not bring the same lines back.
    const moment = `${session.id}:${session.messages?.length ?? 0}`;
    if (moment !== offeredFor) offered = [];
    offeredFor = moment;
    const { ideas } = await request(`/api/chat/sessions/${encodeURIComponent(session.id)}/reply-ideas`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ voice_profile_id: session.settings?.voiceProfileId || null, avoid: offered }),
    }, { timeoutMs: TIMEOUT_MS });
    return ideas;
  }

  function show(/** @type {string[] | null} */ ideas) {
    const tools = [{ label: '换一批', run: ask }, { label: '自己写', run: () => overlay.clear() }, ...(onAct ? [{ label: '做个动作', run: onAct }] : []), ...(onSkip ? [{ label: '跳到之后', run: onSkip }] : [])];
    if (!overlay.show(ideas, tools)) return false;
    offered = [...offered, ...overlay.choices].slice(-MAX_AVOIDED);
    onShow = { reply: lastReply(getSession()), ideas: overlay.choices, work: Promise.resolve() };
    return true;
  }

  /** What was thought of ahead for the reply on stage. It is handed out once. */
  function takeAhead(/** @type {any} */ session) {
    if (ahead?.reply !== lastReply(session)) return null;
    const taken = ahead;
    ahead = null;
    return taken;
  }

  /** Clears the stage for the home page or another chat; a set on show is offered again on coming back. */
  function putAway() {
    if (onShow && overlay.isVisible() && String(overlay.choices) === String(onShow.ideas)) ahead = onShow;
    onShow = null;
    overlay.clear();
  }

  async function ask() {
    const session = getSession();
    if (!session || overlay.isWaiting()) return;
    const mine = ++latest;
    const taken = takeAhead(session);
    overlay.wait('正在想可以怎么说…');
    let ideas = null, problem = '';
    try {
      if (taken) await taken.work;
      ideas = taken?.ideas ?? await think(session);
    } catch (error) {
      problem = /** @type {Error} */ (error).message;
    }
    if (mine !== latest || !overlay.isWaiting()) return;
    if (!problem && show(ideas)) return;
    overlay.clear();
    onNotice(problem || '这次没想出合适的话，再点一次试试。', 'error');
  }

  /** Thinks of lines for the reply that just came, without a word when it does not work out. */
  function prepare() {
    const session = getSession();
    if (!session) return;
    /** @type {NonNullable<typeof ahead>} */
    const mine = { reply: lastReply(session), ideas: null, work: Promise.resolve() };
    mine.work = think(session).then(ideas => { mine.ideas = ideas; }, () => { if (ahead === mine) ahead = null; });
    ahead = mine;
    mine.work.then(() => { if (ahead === mine) offer(); });
  }

  /** Shows what was thought of ahead once it is the player's turn. */
  function offer() {
    if (!ahead?.ideas || overlay.isVisible() || overlay.isWaiting() || !isFree()) return;
    const taken = takeAhead(getSession());
    if (taken) show(taken.ideas);
  }

  return { ask, prepare, offer, putAway };
}
