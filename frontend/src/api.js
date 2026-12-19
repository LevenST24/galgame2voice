// @ts-check
// Settings operations have deadlines and never retry writes automatically.
import { requestJson } from './request.js';
export { requestJson } from './request.js';

const post = (body) => ({
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
});
export const fetchProviders = () => requestJson('/api/providers');
export const saveProvider = (payload) => requestJson('/api/providers', post(payload));
export const clearProviderKey = (id) => requestJson(`/api/providers/${encodeURIComponent(id)}/api_key`, { method: 'DELETE' });
export const activateProvider = (id) => requestJson(`/api/providers/${encodeURIComponent(id)}/activate`, { method: 'POST' });
export const fetchSystemVersion = (checkRemote = true) => requestJson(`/api/system/version?check_remote=${checkRemote ? 'true' : 'false'}`, {}, { timeoutMs: 60000 });

/** 把连通性测试的 HTTP 错误还原成界面用的结果，并保留服务端诊断字段。没有 HTTP 状态时原样抛出。 */
export function providerTestResultFromError(error) {
  if (!error.status) throw error;
  const data = error.data || {};
  return {
    success: false,
    message: error.message,
    error: data.error || error.message,
    error_code: data.error_code || null,
    error_title: data.error_title || data.error || null,
    diagnostic: data.diagnostic || null,
    status_code: data.status_code ?? error.status,
    latency_ms: 0,
    diagnostic_code: data.diagnostic_code ?? null,
    summary_zh: data.summary_zh ?? null,
    action_zh: data.action_zh ?? null,
    retryable: data.retryable ?? null,
  };
}

/**
 * @param {any} payload
 * @param {{ signal?: AbortSignal | null }} [options]
 */
export async function testProviderConnection(payload, { signal = null } = {}) {
  try {
    const options = post(payload);
    if (signal) options.signal = signal;
    return await requestJson('/api/providers/test', options, { timeoutMs: 60000 });
  } catch (error) {
    return providerTestResultFromError(error);
  }
}

/**
 * Cross-session chat message search (`GET /api/chat/search`).
 * @param {{
 *   q: string,
 *   characterId?: number | string | null,
 *   role?: 'user' | 'assistant' | null,
 *   limit?: number,
 *   offset?: number,
 *   cursor?: string | null,
 *   signal?: AbortSignal | null,
 * }} params
 */
export function searchChatMessages({ q, characterId = null, role = null, limit = 30, offset = 0, cursor = null, signal = null }) {
  const params = new URLSearchParams();
  params.set('q', String(q ?? ''));
  if (characterId !== null && characterId !== undefined && characterId !== '') {
    params.set('character_id', String(characterId));
  }
  if (role === 'user' || role === 'assistant') {
    params.set('role', role);
  }
  params.set('limit', String(limit));
  if (cursor) {
    params.set('cursor', String(cursor));
  } else {
    params.set('offset', String(offset));
  }
  /** @type {RequestInit} */
  const options = {};
  if (signal) options.signal = signal;
  return requestJson(`/api/chat/search?${params.toString()}`, options);
}

/**
 * Renames a chat session (`PATCH /api/chat/sessions/{id}`).
 * @param {string} sessionId
 * @param {string} title
 */
export function renameSession(sessionId, title) {
  return requestJson(`/api/chat/sessions/${encodeURIComponent(sessionId)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ title: String(title ?? '').trim() }),
  });
}

/**
 * Forks an existing chat session into a new branch (`POST /api/chat/sessions/{id}/fork`).
 * @param {string} sessionId
 * @param {{ upToMessageId?: number | null, title?: string | null }} [options]
 */
export function forkSession(sessionId, { upToMessageId = null, title = null } = {}) {
  /** @type {Record<string, any>} */
  const payload = {};
  if (Number.isInteger(upToMessageId) && /** @type {number} */ (upToMessageId) > 0) {
    payload.up_to_message_id = upToMessageId;
  }
  if (typeof title === 'string' && title.trim()) {
    payload.title = title.trim();
  }
  return requestJson(`/api/chat/sessions/${encodeURIComponent(sessionId)}/fork`, post(payload));
}
