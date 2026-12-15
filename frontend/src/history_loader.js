// @ts-check
/**
 * history_loader.js - Session history and pagination loader for main.js.
 */

import {
  mapBackendMessage,
  mergeServerHistory,
  olderMessagesToKeep,
  retainLocalOnlyMessages,
} from './session_sync.js';
import { earliestServerMessageId } from './session_api.js';

/**
 * @param {{
 *   sessionsBehindServer: Set<string>,
 *   isBusy: () => boolean,
 *   getActive: () => any,
 *   getSession: (id: string) => any,
 *   getSyncGen: () => number,
 *   audioStore: any,
 *   uid: () => string,
 *   autoTitle: (session: any) => void,
 *   saveState: () => void,
 *   showToast: (msg: string, type?: string) => void,
 *   updateControls: () => void,
 *   fullRender: () => void,
 *   fetchSessionHistoryPage: (sessionId: string, opts?: any) => Promise<any>,
 * }} ctx
 */
export function createHistoryLoader(ctx) {
  const {
    sessionsBehindServer, isBusy, getActive, getSession, getSyncGen,
    audioStore, uid, autoTitle, saveState, showToast, updateControls, fullRender,
    fetchSessionHistoryPage,
  } = ctx;

  async function loadSessionHistory(session) {
    if (!session) return;
    const isBehind = sessionsBehindServer.has(session.id);
    if (!isBehind && session.messages && session.messages.length > 0) return;
    const initialCount = session.messages ? session.messages.length : 0;
    if (isBusy() && getActive() === session) return;
    const historyGen = getSyncGen();
    try {
      const data = await fetchSessionHistoryPage(session.id, { limit: 100 });
      const loadedSession = getSession(session.id);
      if (historyGen !== getSyncGen() || loadedSession !== session || (session.messages ? session.messages.length : 0) !== initialCount) {
        if (loadedSession === session) sessionsBehindServer.add(session.id);
        return;
      }
      if (Array.isArray(data.messages) && data.messages.length > 0) {
        const incoming = mergeServerHistory(session.messages, data.messages.map(mapBackendMessage), { audioStore, uid });
        const freshOldestId = Number.isInteger(data.oldest_id) ? data.oldest_id : earliestServerMessageId(incoming);
        const keptOlder = olderMessagesToKeep(session, freshOldestId, data.has_more);
        session.messages = keptOlder.length ? [...keptOlder, ...incoming] : incoming;
        session.hasServerMessages = Boolean(data.has_more) || incoming.some((m) => m.role === 'user');
        session.hasMoreHistory = keptOlder.length ? session.hasMoreHistory : Boolean(data.has_more);
        session.oldestMessageId = keptOlder.length
          ? session.oldestMessageId
          : Number.isInteger(data.oldest_id) ? data.oldest_id : earliestServerMessageId(session.messages);
        autoTitle(session);
        sessionsBehindServer.delete(session.id);
        saveState();
      } else {
        if (Array.isArray(data.messages)) {
          const retained = retainLocalOnlyMessages(session.messages);
          const changed = initialCount !== retained.length || Boolean(session.lastLine);
          session.messages = retained;
          session.lastLine = '';
          session.hasServerMessages = false;
          if (changed) saveState();
        }
        session.hasMoreHistory = false;
        session.oldestMessageId = null;
        sessionsBehindServer.delete(session.id);
      }
    } catch (e) {
      console.debug('Failed to load session history:', e);
      const loadedSession = getSession(session.id);
      if (historyGen !== getSyncGen() || loadedSession !== session || getActive() !== session) {
        if (historyGen !== getSyncGen() && loadedSession === session) sessionsBehindServer.add(session.id);
        return;
      }
      showToast(`历史记录暂时无法读取：${e.message} 恢复连接后点击当前对话可重试。`, 'error');
    }
  }

  async function loadOlderSessionHistory(session) {
    if (!session || session.loadingOlder) return;
    if (isBusy()) {
      showToast('回复完成后即可查看更早的聊天记录。', 'info');
      return;
    }
    const beforeId = Number.isInteger(session.oldestMessageId)
      ? session.oldestMessageId
      : earliestServerMessageId(session.messages);
    if (!beforeId || beforeId <= 1) {
      session.hasMoreHistory = false;
      if (getActive() === session) fullRender();
      return;
    }
    session.loadingOlder = true;
    updateControls();
    if (getActive() === session) fullRender();
    try {
      const data = await fetchSessionHistoryPage(session.id, { limit: 100, beforeId });
      if (getSession(session.id) !== session) return;
      const incoming = Array.isArray(data.messages) ? data.messages.map(mapBackendMessage) : [];
      const existingIds = new Set((session.messages || []).map((m) => m.id));
      const uniqueOlder = incoming.filter((m) => !existingIds.has(m.id));
      if (uniqueOlder.length > 0) {
        session.messages = [...uniqueOlder, ...(session.messages || [])];
      }
      session.hasMoreHistory = Boolean(data.has_more);
      session.oldestMessageId = Number.isInteger(data.oldest_id)
        ? data.oldest_id
        : earliestServerMessageId(session.messages);
      autoTitle(session);
      saveState();
    } catch (e) {
      if (getSession(session.id) !== session || getActive() !== session) return;
      showToast('加载更早消息失败：请恢复连接后点「加载更早的记录」重试。', 'error');
    } finally {
      session.loadingOlder = false;
      updateControls();
      if (getActive() === session) {
        fullRender();
      }
    }
  }

  return { loadSessionHistory, loadOlderSessionHistory };
}
