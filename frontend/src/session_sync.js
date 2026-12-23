// @ts-check
// Pure helpers that reconcile this browser's chat copy with the server's history.
import { GREETING, LEGACY_GREETINGS, DEFAULT_SESSION_SETTINGS } from './store.js';
import { serverTimestamp, normalizeLines, pickSettings } from './session_data.js';

const INTERRUPTED = Object.freeze({ error: '对话已中断，未收到回复', code: 'cancelled' });
const interrupted = () => ({ ...INTERRUPTED });

/** @param {Record<string, any>} bm */
export function mapBackendMessage(bm) {
  /** @type {Record<string, any>} */
  const msg = {
    id: `m_${bm.id}`,
    ...(Number.isSafeInteger(bm.id) && bm.id > 0 ? { serverMessageId: bm.id } : {}),
    role: bm.role,
    content: bm.content_chinese,
    japanese: bm.content_japanese || '',
    audioUrls: bm.audio_url ? [bm.audio_url] : [],
    ts: serverTimestamp(bm.created_at),
    ...(bm.picture ? { picture: bm.picture } : {}),
  };
  if (Array.isArray(bm.lines)) {
    msg.lines = normalizeLines(bm.lines);
  }
  return msg;
}

/** @param {Record<string, any> | null | undefined} msg @returns {number | null} */
export function extractServerId(msg) {
  if (!msg) return null;
  if (Number.isSafeInteger(msg.serverMessageId) && msg.serverMessageId > 0) {
    return msg.serverMessageId;
  }
  if (typeof msg.id === 'string') {
    const match = /^m_(\d+)$/.exec(msg.id);
    if (match) {
      const parsed = Number(match[1]);
      if (Number.isSafeInteger(parsed) && parsed > 0) return parsed;
    }
  }
  return null;
}

/** @param {Record<string, any>} msg */
export function isLocalStarterGreeting(msg) {
  return Boolean(
    msg.noVoice &&
    msg.role === 'assistant' &&
    (msg.content === GREETING || LEGACY_GREETINGS.includes(msg.content)) &&
    extractServerId(msg) === null
  );
}

/** @param {Record<string, any> | null | undefined} bs */
export function hasServerChatMessages(bs) {
  const count = Number(bs?.message_count) || 0;
  if (count <= 0) return false;
  if (count === 1 && (bs?.last_message === GREETING || LEGACY_GREETINGS.includes(bs?.last_message))) {
    return false;
  }
  return true;
}

/**
 * A chat the server lists but this browser has never seen; its messages load when it is opened.
 * @param {Record<string, any>} bs one entry of /api/chat/sessions
 * @returns {import('./session_data.js').ChatSession}
 */
export function sessionFromBackend(bs) {
  return /** @type {any} */ ({
    id: bs.id,
    title: bs.title || '新对话',
    createdAt: serverTimestamp(bs.created_at),
    updatedAt: serverTimestamp(bs.updated_at),
    messages: [],
    lastLine: bs.last_message || '',
    hasServerMessages: hasServerChatMessages(bs),
    settings: pickSettings({
      ...DEFAULT_SESSION_SETTINGS,
      ...(bs.settings || {}),
      voiceProfileId: bs.voice_profile_id || null,
      systemPrompt: '',
    }, DEFAULT_SESSION_SETTINGS),
  });
}

/**
 * Mirrors SovitsEndpoint.is_local: plain http on a loopback host without a subpath,
 * the only kind of engine this app starts itself from a local folder.
 * @param {unknown} url
 */
export function isManagedEngineUrl(url) {
  try {
    const u = new URL(String(url || ''));
    const host = u.hostname.replace(/^\[|\]$/g, '').toLowerCase();
    return u.protocol === 'http:' && (u.pathname === '/' || u.pathname === '')
      && (host === 'localhost' || host === '::1' || /^127\.\d+\.\d+\.\d+$/.test(host));
  } catch {
    return false;
  }
}

/** @param {Record<string, any>} m */
const isLocalFailedPrompt = (m) => m.role === 'user' && Boolean(m.failed) && extractServerId(m) === null;

// 服务端会删掉没得到回复的提问，所以每条失败提问都只在本地；只有末尾那条提供「重新发送」。
/** @template {Record<string, any>} T @param {T[]} [messages] @returns {T[]} */
export function retainLocalOnlyMessages(messages = []) {
  return messages.filter((m) => isLocalStarterGreeting(m) || isLocalFailedPrompt(m));
}

/** @param {Record<string, any> | null | undefined} msg */
export function isUnpersistedLocalReply(msg) {
  return Boolean(
    msg &&
    msg.role === 'assistant' &&
    extractServerId(msg) === null &&
    Number.isSafeInteger(msg.serverUserMessageId) &&
    !msg.turnConflict
  );
}

/** @param {import('./session_data.js').ChatSession | null | undefined} session */
export function hasPersistedServerState(session) {
  return Boolean(
    session?.hasServerMessages ||
    session?.messages?.some((m) =>
      extractServerId(m) !== null ||
      (Number.isSafeInteger(m?.serverUserMessageId) && /** @type {number} */ (m.serverUserMessageId) > 0)
    )
  );
}

/** @param {Record<string, any> | null | undefined} msg */
export function isImportableHistoryMessage(msg) {
  return Boolean(msg && !isLocalStarterGreeting(msg) && !isLocalFailedPrompt(msg));
}

/** @param {Record<string, any> | null | undefined} msg */
const isUnsentTailPrompt = (msg) => Boolean(msg && msg.role === 'user' && !msg.failed && extractServerId(msg) === null);

/**
 * A last question the server never counted was cut off before its reply: mark it so it offers 重新发送.
 * @param {{ messages?: Array<Record<string, any>> }} session
 * @param {unknown} [serverCount]
 */
export function markInterruptedPrompt(session, serverCount = 0) {
  const lastMsg = session.messages ? session.messages[session.messages.length - 1] : null;
  if (lastMsg && isUnsentTailPrompt(lastMsg) && typeof serverCount === 'number'
    && serverCount < /** @type {any[]} */ (session.messages).length) {
    lastMsg.failed = interrupted();
  }
}

/**
 * How many of the local messages the server should also hold: everything except local-only
 * prompts, replies not yet saved there, and an unsent last question.
 * @param {Array<Record<string, any>>} [messages]
 */
export function countPersistedLocalMessages(messages = []) {
  return messages.length - retainLocalOnlyMessages(messages).length
    - messages.filter(isUnpersistedLocalReply).length
    - (isUnsentTailPrompt(messages[messages.length - 1]) ? 1 : 0);
}

/** @param {Record<string, any>} localMsg @param {Record<string, any>} serverMsg @param {Map<any, any> | null | undefined} audioStore */
function carryRecording(localMsg, serverMsg, audioStore) {
  if (!localMsg.voiceKey) return;
  serverMsg.voiceKey = localMsg.voiceKey;
  if (localMsg.dur !== undefined) serverMsg.dur = localMsg.dur;
  if (audioStore && audioStore.has(localMsg.id)) audioStore.set(serverMsg.id, audioStore.get(localMsg.id));
}

/**
 * Merges the newest server history page with the local copy and returns the list to show.
 * Local messages keep their recordings, and failed or unsent questions that only this
 * browser holds stay in place with 重新发送.
 * @param {Array<Record<string, any>>} localMessages
 * @param {Array<Record<string, any>>} incoming the mapped server page; it is reordered in place
 * @param {{ audioStore?: Map<any, any> | null, uid: (prefix: string) => string }} deps
 */
export function mergeServerHistory(localMessages, incoming, { audioStore, uid }) {
  const serverTail = incoming[incoming.length - 1];
  /** @type {Map<any, any>} server message -> the local message it matched */
  const pairedServer = new Map();
  const local = localMessages || [];
  if (local.length > 0) {
    const usedIndices = new Set();
    const pairedLocal = new Set();
    /** @type {Map<any, number>} local message -> matched server message id */
    const pairedLocalId = new Map();
    /** @param {Record<string, any>} localMsg @param {number} j @param {number | null} sid */
    const pair = (localMsg, j, sid) => {
      usedIndices.add(j);
      pairedLocal.add(localMsg);
      if (sid !== null) pairedLocalId.set(localMsg, sid);
      pairedServer.set(incoming[j], localMsg);
      carryRecording(localMsg, incoming[j], audioStore);
    };

    // 1. 本地消息有已知服务端 ID（serverMessageId 或 m_<数字> 形式的 id）时，只和同 ID 的服务端消息配对。
    const incomingById = new Map();
    incoming.forEach((m, j) => {
      const sid = extractServerId(m);
      if (sid !== null) incomingById.set(sid, j);
    });
    for (const localMsg of local) {
      const sid = extractServerId(localMsg);
      if (sid === null || !incomingById.has(sid)) continue;
      const j = incomingById.get(sid);
      if (!usedIndices.has(j) && incoming[j].role === localMsg.role) pair(localMsg, j, sid);
    }

    // 2. 没有已知 ID 的本地用户消息才按正文配对，而且只配给没被 ID 占用的服务端用户消息，保持从后往前的顺序。
    /** @param {number} fromIndex */
    const minLaterServerId = (fromIndex) => {
      let ceiling = Infinity;
      for (let k = fromIndex + 1; k < local.length; k++) {
        const sid = extractServerId(local[k]) ?? pairedLocalId.get(local[k]) ?? null;
        if (sid !== null && sid < ceiling) ceiling = sid;
      }
      return ceiling;
    };
    for (let i = local.length - 1; i >= 0; i--) {
      const localMsg = local[i];
      if (!localMsg || localMsg.role !== 'user' || extractServerId(localMsg) !== null) continue;
      // 本地提问只能配给它前面已知消息之后、后面已知/已配对消息之前的服务端提问。
      const floorId = Math.max(0, ...local.slice(0, i)
        .flatMap((m) => [extractServerId(m), m.serverUserMessageId])
        .filter(Number.isSafeInteger));
      const ceilingId = minLaterServerId(i);
      for (let j = incoming.length - 1; j >= 0; j--) {
        if (usedIndices.has(j)) continue;
        const serverMsg = incoming[j];
        const serverSid = extractServerId(serverMsg);
        if (localMsg.failed && !(serverSid !== null && serverSid > floorId)) continue;
        if (serverSid !== null && (serverSid <= floorId || serverSid >= ceilingId)) continue;
        if (serverMsg.role === 'user' && serverMsg.content === localMsg.content) {
          pair(localMsg, j, serverSid);
          break;
        }
      }
    }

    // 服务端已删掉的较早失败提问按原顺序留下，插在本地下一条已配对消息（或更晚窗口）之前；末尾那条由下一步处理。
    for (let i = 0; i < local.length - 1; i++) {
      const localMsg = local[i];
      if (!isLocalFailedPrompt(localMsg) || pairedLocal.has(localMsg)) continue;
      const nextPaired = local.slice(i + 1).find((m) => pairedLocal.has(m));
      let at = nextPaired ? incoming.findIndex((m) => pairedServer.get(m) === nextPaired) : -1;
      if (at === -1) {
        const ceilingId = minLaterServerId(i);
        if (ceilingId < Infinity) {
          at = incoming.findIndex((m) => {
            const sid = extractServerId(m);
            return sid !== null && sid >= ceilingId;
          });
        }
      }
      incoming.splice(at === -1 ? incoming.length : at, 0, localMsg);
    }

    // 3. 本地最后一条是带 failed 或尚无服务端 ID 的用户消息，且没有配上任何服务端消息时，补标 failed 并接到新列表末尾。
    const lastLocalMsg = local[local.length - 1];
    if (lastLocalMsg && lastLocalMsg.role === 'user' && !pairedLocal.has(lastLocalMsg)
      && (lastLocalMsg.failed || extractServerId(lastLocalMsg) === null)) {
      if (!lastLocalMsg.failed) lastLocalMsg.failed = interrupted();
      incoming.push(lastLocalMsg);
    }
    for (const localMsg of local) {
      if (!isUnpersistedLocalReply(localMsg)) continue;
      const userIdx = incoming.findIndex(
        (m) => m.role === 'user' && extractServerId(m) === localMsg.serverUserMessageId
      );
      if (userIdx !== -1 && incoming[userIdx + 1]?.role !== 'assistant') {
        incoming.splice(userIdx + 1, 0, localMsg);
      }
    }
  }
  // 服务端历史停在无回复提问且后面没有更新的本地提问时，去掉服务端身份并保留「重新发送」。
  if (serverTail && incoming[incoming.length - 1] === serverTail && serverTail.role === 'user') {
    const matchedLocal = pairedServer.get(serverTail);
    const oldId = serverTail.id;
    const serverQuestionId = extractServerId(serverTail);
    delete serverTail.serverMessageId;
    if (serverQuestionId) serverTail.serverQuestionId = serverQuestionId;
    serverTail.id = matchedLocal && extractServerId(matchedLocal) === null ? matchedLocal.id : uid('m');
    if (audioStore && serverTail.id !== oldId && audioStore.has(oldId) && !audioStore.has(serverTail.id)) {
      audioStore.set(serverTail.id, audioStore.get(oldId));
    }
    serverTail.failed = matchedLocal?.failed || interrupted();
  }
  return incoming;
}

/**
 * A long chat is held only as a window, so every refresh re-reads its newest page. When that
 * page still overlaps what is here, keep the older pages the player already scrolled back to.
 * @param {{ messages?: Array<Record<string, any>>, oldestMessageId?: number | null }} session
 * @param {number | null} freshOldestId
 * @param {unknown} hasMore
 */
export function olderMessagesToKeep(session, freshOldestId, hasMore) {
  const messages = session.messages || [];
  if (!hasMore || freshOldestId === null || !Number.isInteger(session.oldestMessageId)
    || /** @type {number} */ (session.oldestMessageId) >= freshOldestId
    || !messages.some((m) => extractServerId(m) === freshOldestId)) return [];
  return messages.filter((m) => {
    const sid = extractServerId(m);
    return sid !== null && sid < freshOldestId;
  });
}

/**
 * Swaps the other database's ids for this server's, so paging, retries and the next history
 * read pair each message (and its recording) with its own row.
 * @param {Array<Record<string, any>>} saved
 * @param {number[]} ids
 */
export function adoptImportedIds(saved, ids) {
  saved.forEach((m, i) => {
    if (/^m_\d+$/.test(m.id)) m.id = `m_${ids[i]}`;
    m.serverMessageId = ids[i];
    delete m.serverUserMessageId;
    delete m.turnConflict;
  });
}
