// @ts-check
/**
 * backlog_global_search.js - Cross-session LOG search controller and safe DOM rendering.
 *
 * Uses strictly textContent / createElement / createTextNode (zero innerHTML)
 * to render search snippets, session titles, and <mark> highlights.
 */
import { isStarterGreeting } from '../store.js';
import { lastSpokenLine } from './actions.js';

export const GLOBAL_SEARCH_DEBOUNCE_MS = 250;
export const GLOBAL_SEARCH_EMPTY_PROMPT = '输入关键词搜索全部会话记录';

/**
 * Formats an ISO timestamp or epoch value into a compact local date/time label.
 * @param {unknown} raw
 * @returns {string}
 */
export function formatSearchTimestamp(raw) {
  if (raw === null || raw === undefined || raw === '') return '';
  const date = new Date(/** @type {string | number} */ (raw));
  if (Number.isNaN(date.getTime())) return String(raw);
  const pad = (n) => String(n).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

/**
 * Appends text to `parent`, wrapping case-insensitive matches of `query` in `<mark>` nodes.
 * Uses only safe DOM APIs (never innerHTML).
 * @param {any} parent
 * @param {unknown} rawText
 * @param {string} rawQuery
 * @param {any} doc
 */
export function appendHighlightedText(parent, rawText, rawQuery, doc) {
  const text = String(rawText ?? '');
  const query = String(rawQuery ?? '').trim();
  const appendPlain = (segment) => {
    if (!segment) return;
    if (typeof doc.createTextNode === 'function') {
      parent.appendChild(doc.createTextNode(segment));
    } else {
      const span = doc.createElement('span');
      span.textContent = segment;
      parent.appendChild(span);
    }
  };
  if (!query) {
    parent.textContent = text;
    return;
  }
  const lowerText = text.toLocaleLowerCase();
  const lowerQuery = query.toLocaleLowerCase();
  let cursor = 0;
  let matched = false;
  while (cursor < text.length) {
    const idx = lowerText.indexOf(lowerQuery, cursor);
    if (idx < 0) {
      appendPlain(text.slice(cursor));
      break;
    }
    matched = true;
    if (idx > cursor) appendPlain(text.slice(cursor, idx));
    const mark = doc.createElement('mark');
    mark.textContent = text.slice(idx, idx + query.length);
    parent.appendChild(mark);
    cursor = idx + query.length;
  }
  if (!matched) {
    parent.textContent = text;
  }
}

/**
 * Renders a single clickable cross-session search hit.
 * @param {any} hit
 * @param {string} query
 * @param {any} doc
 * @param {{ playerName?: string, onSelect: (hit: any) => void }} options
 */
export function renderGlobalSearchHit(hit, query, doc, { playerName = '我', onSelect }) {
  const isUser = hit?.role === 'user';
  const entryEl = doc.createElement('button');
  entryEl.type = 'button';
  entryEl.className = `adv-log-entry adv-log-hit ${isUser ? 'is-user' : 'is-assistant'}`;
  entryEl.dataset.sessionId = String(hit?.session_id ?? '');
  entryEl.dataset.messageId = String(hit?.message_id ?? '');
  entryEl.setAttribute('data-session-id', String(hit?.session_id ?? ''));

  const header = doc.createElement('div');
  header.className = 'adv-log-entry-header';

  const speakerEl = doc.createElement('span');
  speakerEl.className = 'adv-log-speaker';
  speakerEl.textContent = isUser ? (playerName || '我') : '角色';
  header.appendChild(speakerEl);

  const timeText = formatSearchTimestamp(hit?.created_at);
  if (timeText) {
    const metaEl = doc.createElement('span');
    metaEl.className = 'adv-log-hit-meta';
    metaEl.textContent = timeText;
    header.appendChild(metaEl);
  }

  const textWrap = doc.createElement('div');
  textWrap.className = 'adv-log-text-wrap';

  const titleEl = doc.createElement('div');
  titleEl.className = 'adv-log-hit-title';
  titleEl.textContent = String(hit?.session_title || '未命名对话');
  textWrap.appendChild(titleEl);

  const snippetEl = doc.createElement('div');
  snippetEl.className = 'adv-log-primary';
  appendHighlightedText(snippetEl, hit?.snippet ?? '', query, doc);
  textWrap.appendChild(snippetEl);

  entryEl.appendChild(header);
  entryEl.appendChild(textWrap);

  entryEl.onclick = (e) => {
    e.stopPropagation();
    onSelect(hit);
  };

  return entryEl;
}

/**
 * Manages debounced, abortable cross-session search inside the LOG list.
 * @param {{
 *   doc: any,
 *   listEl: any,
 *   countEl: any,
 *   searchChatMessages: (params: any) => Promise<any>,
 *   getRoleFilter: () => 'assistant' | null,
 *   getPlayerName?: () => string,
 *   onSelectHit: (hit: any) => void,
 *   debounceMs?: number,
 * }} options
 */
export function createGlobalSearchController({
  doc,
  listEl,
  countEl,
  searchChatMessages,
  getRoleFilter,
  getPlayerName = () => '我',
  onSelectHit,
  debounceMs = GLOBAL_SEARCH_DEBOUNCE_MS,
}) {
  let active = false;
  let destroyed = false;
  let requestSeq = 0;
  /** @type {string | null} */
  let nextCursor = null;
  let loadingMore = false;
  let activeQuery = '';
  /** @type {ReturnType<typeof setTimeout> | null} */
  let debounceTimer = null;
  /** @type {AbortController | null} */
  let activeController = null;

  function renderNotice(message) {
    const notice = doc.createElement('div');
    notice.className = 'adv-log-empty';
    notice.textContent = message;
    listEl.replaceChildren(notice);
  }

  function cancelPending() {
    requestSeq += 1;
    loadingMore = false;
    if (debounceTimer !== null) {
      clearTimeout(debounceTimer);
      debounceTimer = null;
    }
    if (activeController) {
      activeController.abort();
      activeController = null;
    }
  }

  function createMoreButton(seq) {
    const btn = doc.createElement('button');
    btn.type = 'button';
    btn.className = 'adv-log-more-btn';
    btn.textContent = '加载更多匹配';
    btn.setAttribute('aria-label', '加载更多匹配');
    btn.onclick = async (e) => {
      e?.stopPropagation?.();
      if (destroyed || !active || loadingMore || seq !== requestSeq) return;
      loadingMore = true;
      btn.disabled = true;
      btn.textContent = '正在加载更多匹配…';
      const controller = new AbortController();
      activeController = controller;
      try {
        const res = await searchChatMessages({
          q: activeQuery,
          role: getRoleFilter(),
          limit: 30,
          cursor: nextCursor,
          signal: controller.signal,
        });
        if (destroyed || !active || seq !== requestSeq || controller.signal.aborted) return;
        const results = Array.isArray(res?.results) ? res.results : [];
        nextCursor = typeof res?.next_cursor === 'string' ? res.next_cursor : null;
        const playerName = getPlayerName();
        for (const hit of results) {
          const node = renderGlobalSearchHit(hit, activeQuery, doc, { playerName, onSelect: onSelectHit });
          listEl.insertBefore(node, btn);
        }
        if (res?.has_more === true && results.length > 0 && nextCursor) {
          btn.disabled = false;
          btn.textContent = '加载更多匹配';
        } else {
          btn.remove?.();
        }
      } catch (err) {
        if (destroyed || !active || seq !== requestSeq || controller.signal.aborted || err?.name === 'AbortError') return;
        btn.disabled = false;
        btn.textContent = '加载更多匹配（点击重试）';
      } finally {
        loadingMore = false;
        if (activeController === controller) activeController = null;
      }
    };
    return btn;
  }

  /** @param {string} rawQuery */
  function runQuery(rawQuery) {
    if (destroyed || !active) return;
    cancelPending();
    const query = String(rawQuery ?? '').trim();
    if (!query) {
      countEl.hidden = true;
      countEl.textContent = '';
      renderNotice(GLOBAL_SEARCH_EMPTY_PROMPT);
      return;
    }
    const seq = requestSeq;
    activeQuery = query;
    nextCursor = null;
    countEl.hidden = true;
    countEl.textContent = '';
    renderNotice('正在搜索全部会话…');

    debounceTimer = setTimeout(async () => {
      debounceTimer = null;
      if (destroyed || !active || seq !== requestSeq) return;
      const controller = new AbortController();
      activeController = controller;
      const role = getRoleFilter();
      try {
        const res = await searchChatMessages({
          q: query,
          role,
          limit: 30,
          offset: 0,
          signal: controller.signal,
        });
        if (destroyed || !active || seq !== requestSeq || controller.signal.aborted) return;
        const results = Array.isArray(res?.results) ? res.results : [];
        const total = Number.isFinite(Number(res?.total)) ? Number(res.total) : results.length;
        countEl.hidden = false;
        countEl.textContent = `共 ${total} 条匹配`;
        if (results.length === 0) {
          renderNotice('没有找到匹配的对话记录');
          return;
        }
        const playerName = getPlayerName();
        nextCursor = typeof res?.next_cursor === 'string' ? res.next_cursor : null;
        const nodes = results.map((hit) => renderGlobalSearchHit(hit, query, doc, {
          playerName,
          onSelect: onSelectHit,
        }));
        if (res?.has_more === true && nextCursor) nodes.push(createMoreButton(seq));
        listEl.replaceChildren(...nodes);
        listEl.scrollTop = 0;
      } catch (err) {
        if (destroyed || !active || seq !== requestSeq || controller.signal.aborted || err?.name === 'AbortError') return;
        countEl.hidden = true;
        countEl.textContent = '';
        const detail = err?.message || '请稍后重试';
        renderNotice(`搜索失败：${detail}`);
      } finally {
        if (activeController === controller) activeController = null;
      }
    }, debounceMs);
  }

  /** @param {string} currentQuery */
  function activate(currentQuery) {
    if (destroyed) return;
    active = true;
    runQuery(currentQuery);
  }

  function deactivate() {
    active = false;
    cancelPending();
  }

  function destroy() {
    destroyed = true;
    deactivate();
  }

  return {
    isActive: () => active,
    activate,
    deactivate,
    runQuery,
    cancel: cancelPending,
    destroy,
  };
}

/**
 * Resolves the display line and speaker role for a global-search jump target or latest history entry.
 * @param {any[] | null | undefined} messages
 * @param {{ message_id?: string | number | null, role?: string | null, snippet?: string | null } | null} [hit]
 * @returns {{ line: { zh: string, ja: string, emotion: string, act: Record<string, any> }, role: string } | null}
 */
export function resolveHistoryHitLine(messages, hit = null) {
  const list = Array.isArray(messages) ? messages : [];
  const rawHitId = hit?.message_id != null ? String(hit.message_id) : '';
  const hitNorm = rawHitId.replace(/^m_/, '');
  let target = rawHitId
    ? list.find((m) => {
        const mid = String(m?.id ?? '');
        const sid = m?.serverMessageId != null ? String(m.serverMessageId) : '';
        return mid === rawHitId || sid === rawHitId
          || (hitNorm && (mid.replace(/^m_/, '') === hitNorm || sid === hitNorm));
      })
    : null;
  const snippet = String(hit?.snippet || '').trim();
  const needle = snippet.replace(/^(?:…|\.\.\.)+|(?:…|\.\.\.)+$/g, '').trim();
  if (rawHitId && !target && snippet) {
    return {
      line: { zh: snippet, ja: '', emotion: 'gentle', act: {} },
      role: hit?.role === 'user' ? 'user' : 'assistant',
    };
  }
  if (!target) {
    for (let i = list.length - 1; i >= 0; i -= 1) {
      const m = list[i];
      const hasLines = Array.isArray(m?.lines) && m.lines.some((l) => String(l?.zh || l?.ja || '').trim());
      if (hasLines || String(m?.content || m?.japanese || '').trim()) {
        target = m;
        break;
      }
    }
  }
  const role = target?.role || (hit?.role === 'user' ? 'user' : 'assistant');
  /** @type {{ zh: string, ja: string, emotion: string, act: Record<string, any> } | null} */
  let line = null;
  if (target?.role === 'assistant' && Array.isArray(target.lines) && target.lines.length) {
    const valid = target.lines.filter((l) => String(l?.zh || l?.ja || '').trim());
    const matched = needle
      ? valid.find((l) => String(l.zh || '').includes(needle) || String(l.ja || '').includes(needle))
      : null;
    const chosen = matched || lastSpokenLine(valid);
    if (chosen) line = { zh: String(chosen.zh || ''), ja: String(chosen.ja || ''), emotion: chosen.emotion || 'gentle', act: chosen.act || {} };
  }
  if (!line && target) {
    const zh = String(target.content || '').trim();
    const ja = String(target.japanese || '').trim();
    if (zh || ja) line = { zh: zh || ja, ja: zh ? ja : '', emotion: 'gentle', act: {} };
  }
  if (!line && snippet) line = { zh: snippet, ja: '', emotion: 'gentle', act: {} };
  return line ? { line, role } : null;
}

/**
 * The last line of the newest reply, or null when the character has not answered yet.
 * @param {any} messages
 * @param {string} [speaker]
 */
export function lastCharacterLine(messages, speaker = '') {
  const last = resolveHistoryHitLine(Array.isArray(messages) ? messages.filter(m => !isStarterGreeting(m)) : []);
  return last?.role === 'assistant' ? { line: last.line, speaker: last.line?.act?.by || speaker } : null;
}
