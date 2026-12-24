// @ts-check
import { requestJson } from './api.js';
import { wellFormed } from './session_data.js';

const writes = new Map();
const deletions = new Map();
const deleted = new Set();
const importing = new Set();
const deletionTokens = new Map();

export const isSessionDeleting = id => deletions.has(id);
export const isSessionImporting = id => importing.has(id);

export function reserveSessionImport(ids) {
  for (const id of ids) {
    if (deletions.has(id) || writes.has(id) || importing.has(id)) {
      throw new Error('有对话正在保存或删除中，请稍后重试。');
    }
  }
  for (const id of ids) importing.add(id);
  let released = false;
  return () => {
    if (released) return;
    released = true;
    for (const id of ids) importing.delete(id);
  };
}

// Serialize before yielding so later UI edits cannot change an in-flight save.
export function persistSession(session) {
  if (importing.has(session.id)) {
    return Promise.reject(new Error('该对话正在导入中，请稍后重试。'));
  }
  if (deletions.has(session.id) || deleted.has(session.id)) {
    return Promise.reject(new Error('该对话正在删除或已删除，请新建对话后保存。'));
  }
  const options = {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ id: session.id, title: wellFormed(session.title),
      voice_profile_id: session.settings?.voiceProfileId ?? null, settings: session.settings }),
  };
  const pending = writes.get(session.id);
  const write = pending
    ? pending.catch(() => {}).then(() => requestJson('/api/chat/sessions', options))
    : requestJson('/api/chat/sessions', options);
  writes.set(session.id, write);
  const cleanup = () => { if (writes.get(session.id) === write) writes.delete(session.id); };
  write.then(cleanup, cleanup);
  return write;
}

/**
 * Renames a persisted session via `PATCH /api/chat/sessions/{id}`.
 * @param {string} id
 * @param {string} title
 */
export function renamePersistedSession(id, title) {
  if (importing.has(id)) {
    return Promise.reject(new Error('该对话正在导入中，请稍后重试。'));
  }
  if (deletions.has(id) || deleted.has(id)) {
    return Promise.reject(new Error('该对话正在删除或已删除，无法重命名。'));
  }
  const cleanTitle = wellFormed(String(title ?? '').trim());
  const options = {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ title: cleanTitle }),
  };
  const pending = writes.get(id);
  const run = () => requestJson(`/api/chat/sessions/${encodeURIComponent(id)}`, options);
  const write = pending ? pending.catch(() => {}).then(run) : run();
  writes.set(id, write);
  const cleanup = () => { if (writes.get(id) === write) writes.delete(id); };
  write.then(cleanup, cleanup);
  return write;
}

/**
 * Creates a guarded UI rename handler for persisted chat sessions.
 * @param {{
 *   getSession: (id: string) => any,
 *   saveState: () => void,
 *   onUpdated: () => void,
 *   onRevert: () => void,
 *   showToast: (msg: string, type?: string) => void,
 *   persist?: (session: any) => Promise<any>,
 *   persistSession?: (session: any) => Promise<any>,
 * }} deps
 */
export function createSessionRenamer({ getSession, saveState, onUpdated, onRevert, showToast, persist = persistSession, persistSession: persistSessionOpt }) {
  const persistFn = persistSessionOpt || persist;
  const renamingIds = new Set();
  return async function rename(id, rawTitle) {
    if (renamingIds.has(id) || isSessionDeleting(id) || isSessionImporting(id)) {
      if (isSessionImporting(id)) showToast('该对话正在导入中，请稍后重试。', 'info');
      return false;
    }
    const title = String(rawTitle ?? '').trim();
    if (!title || title.length > 120) {
      showToast(!title ? '对话标题不能为空' : '对话标题不能超过 120 个字符', 'error');
      onRevert();
      return false;
    }
    const sess = getSession(id);
    if (!sess) return false;
    if (sess.title === title) return true;
    renamingIds.add(id);
    try {
      let updated;
      try {
        updated = await renamePersistedSession(id, title);
      } catch (err) {
        if (err?.status === 404 && typeof persistFn === 'function') {
          updated = await persistFn({ ...sess, title });
        } else {
          throw err;
        }
      }
      sess.title = updated?.title || title;
      saveState();
      onUpdated();
      showToast(`已重命名为「${sess.title}」`, 'success');
      return true;
    } catch (error) {
      showToast(`重命名失败：${error?.message || error}`, 'error');
      onRevert();
      return false;
    } finally {
      renamingIds.delete(id);
    }
  };
}

/**
 * Forks a persisted session via `POST /api/chat/sessions/{id}/fork`.
 * @param {string} id
 * @param {{ upToMessageId?: number | null, title?: string | null }} [options]
 */
export function forkPersistedSession(id, { upToMessageId = null, title = null } = {}) {
  if (importing.has(id)) {
    return Promise.reject(new Error('该对话正在导入中，请稍后重试。'));
  }
  if (deletions.has(id) || deleted.has(id)) {
    return Promise.reject(new Error('该对话正在删除或已删除，无法创建分支。'));
  }
  /** @type {Record<string, any>} */
  const payload = {};
  if (Number.isInteger(upToMessageId) && /** @type {number} */ (upToMessageId) > 0) {
    payload.up_to_message_id = upToMessageId;
  }
  if (typeof title === 'string' && title.trim()) {
    payload.title = wellFormed(title.trim());
  }
  const options = {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  };
  const pending = writes.get(id);
  const run = () => requestJson(`/api/chat/sessions/${encodeURIComponent(id)}/fork`, options);
  return pending ? pending.catch(() => {}).then(run) : run();
}

/** Opens a saved moment (「读档」) as a new chat. @param {number} saveId */
const loadSavedMoment = saveId => requestJson(`/api/saves/${saveId}/load`, { method: 'POST' });

/**
 * Creates a guarded UI fork handler that branches a session, or opens a save (`saveId`), inserts it locally,
 * switches into it, and synchronizes the stage to the forked anchor message.
 * @param {{
 *   insertSession: (backendSession: any) => any,
 *   switchSession: (id: string, opts?: { focusInput?: boolean }) => Promise<any>,
 *   showHistoryMessage?: (hit: any) => void,
 *   showToast: (msg: string, type?: string) => void,
 * }} deps
 */
export function createSessionForker({ insertSession, switchSession, showHistoryMessage, showToast }) {
  let forking = false;
  /** @param {{ sessionId?: string, messageId?: number | null, title?: string | null, saveId?: number }} [opts] */
  return async function forkFromMessage({ sessionId, messageId = null, title = null, saveId = 0 } = {}) {
    if (!(sessionId || saveId) || forking) return null;
    if (sessionId && (isSessionDeleting(sessionId) || isSessionImporting(sessionId))) {
      if (isSessionImporting(sessionId)) showToast('该对话正在导入中，请稍后重试。', 'info');
      return null;
    }
    forking = true;
    try {
      const result = saveId ? await loadSavedMoment(saveId) : await forkPersistedSession(sessionId || '', { upToMessageId: messageId, title });
      const created = result?.session;
      if (!created?.id) throw new Error('服务端未返回分支会话信息');
      const localSess = insertSession(created);
      const switched = await switchSession(created.id, { focusInput: false });
      if (switched === false) throw new Error(saveId ? '没有切换过去' : '切换到分支会话失败');
      if (saveId) {
        showHistoryMessage?.({ message_id: result.last_message_id });
        showToast('已回到存档的那一刻，原来的对话还在', 'success');
        return result;
      }
      const mappedId = messageId != null ? result?.message_id_map?.[String(messageId)] ?? result?.message_id_map?.[messageId] : null;
      if (mappedId) showHistoryMessage?.({ message_id: Number(mappedId) });
      else showHistoryMessage?.(null);
      showToast(`已创建分支会话「${localSess?.title || created.title || '新分支'}」`, 'success');
      return result;
    } catch (error) {
      showToast(`${saveId ? '没有读成' : '创建分支失败'}：${error?.message || error}`, 'error');
      return null;
    } finally {
      forking = false;
    }
  };
}

export function deletePersistedSession(id) {
  if (importing.has(id)) {
    return Promise.reject(new Error('该对话正在导入中，请稍后重试。'));
  }
  if (deletions.has(id)) return deletions.get(id);
  const token = Symbol();
  deletionTokens.set(id, token);
  // Let earlier saves finish first; a delayed upsert must not recreate a deletion.
  const removal = (writes.get(id) || Promise.resolve()).catch(() => {}).then(async () => {
    const result = await requestJson(`/api/chat/sessions/${encodeURIComponent(id)}`, { method: 'DELETE' });
    if (deletionTokens.get(id) === token && !importing.has(id)) deleted.add(id);
    return result;
  });
  deletions.set(id, removal);
  const cleanup = () => { if (deletions.get(id) === removal) deletions.delete(id); if (deletionTokens.get(id) === token) deletionTokens.delete(id); };
  removal.then(cleanup, cleanup);
  return removal;
}

// A confirmed import brings these ids back on the server, so an earlier deletion no longer applies.
export function forgetDeletedSessions(ids) {
  for (const id of ids) {
    deleted.delete(id);
    deletionTokens.delete(id);
  }
}

/** @param {{ deletedIds?: Set<string> }} [options] deletedIds receives chats the server says were deleted. */
export async function fetchAllSessions({ deletedIds } = {}) {
  const sessions = [];
  for (let offset = 0; ; offset += 200) {
    const page = await requestJson(`/api/chat/sessions?limit=200&offset=${offset}`);
    if (!Array.isArray(page.sessions)) throw new Error('对话列表无法读取，请重试。');
    sessions.push(...page.sessions);
    if (deletedIds && Array.isArray(page.deleted_session_ids)) {
      for (const id of page.deleted_session_ids) if (typeof id === 'string') deletedIds.add(id);
    }
    if (!page.has_more) return sessions;
  }
}

/**
 * @param {string} sessionId
 * @param {{ limit?: number, beforeId?: number | null, signal?: AbortSignal | null }} [options]
 */
export async function fetchSessionHistoryPage(sessionId, { limit = 100, beforeId = null, signal = null } = {}) {
  const params = new URLSearchParams({
    session_id: sessionId,
    limit: String(limit),
  });
  if (Number.isInteger(beforeId) && /** @type {number} */ (beforeId) > 0) {
    params.set('before_id', String(beforeId));
  }
  return requestJson(`/api/chat/history?${params.toString()}`, /** @type {RequestInit} */ ({ signal }));
}

export function earliestServerMessageId(messages) {
  /** @type {number | null} */
  let oldest = null;
  for (const m of messages || []) {
    const match = typeof m?.id === 'string' ? /^m_(\d+)$/.exec(m.id) : null;
    if (match) {
      const num = Number(match[1]);
      if (Number.isInteger(num) && num > 0 && (oldest === null || num < oldest)) {
        oldest = num;
      }
    }
  }
  return oldest;
}
