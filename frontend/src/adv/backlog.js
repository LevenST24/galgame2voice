// @ts-check
/**
 * backlog.js - ADV dedicated LOG (backlog) overlay component.
 *
 * Coordinates local session history, filters, favorites, audio replay/recovery,
 * live turn updates, keyboard/wheel navigation, and cross-session global search.
 */

import { searchChatMessages as defaultSearchChatMessages } from '../api.js';
import { createLineFavoritesStore, migrateFavoriteMessageKeys } from './line_favorites.js';
import {
  buildEntriesForMessage,
  entryKey,
  entryMatches,
  regenerationKey,
  renderAssistantLineEntry,
} from './backlog_render.js';
import { createGlobalSearchController } from './backlog_global_search.js';
import { exportDialogueScript } from './script_export.js';
import { createSavedLines, createSavedLinesView } from './saved_lines.js';
import { createDiaryView } from './diary.js';
import { createSavesView } from './save_slots.js'; import { createAlbumView } from './album.js';
import { isStarterGreeting } from '../store.js';

const SCROLL_KEYS = new Set(['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End']);
const LINE_SCROLL_PX = 40;
/** @type {ReadonlyArray<['all' | 'assistant' | 'voiced' | 'favorites' | 'diary' | 'saves' | 'album', string]>} */
const LOG_FILTERS = [['all', '全部'], ['assistant', '仅角色'], ['voiced', '有语音'], ['favorites', '已收藏'], ['diary', '日记'], ['saves', '存档'], ['album', '相册']];
const TABS = new Set(['favorites', 'diary', 'saves', 'album']);

export function createBacklog(container, deps = {}) {
  const doc = container?.ownerDocument || globalThis.document;
  const disposers = [];

  const overlayEl = doc.createElement('div');
  overlayEl.className = 'adv-log-overlay';
  overlayEl.setAttribute('role', 'dialog');
  overlayEl.setAttribute('aria-modal', 'true');
  overlayEl.setAttribute('aria-label', '对话记录');

  const headerEl = doc.createElement('div');
  headerEl.className = 'adv-log-header';

  // What the LOG shows; the search and the filters below belong to the page on show.
  const tabsEl = doc.createElement('div');
  tabsEl.className = 'adv-log-tabs';
  const chatTab = doc.createElement('button');
  chatTab.type = 'button';
  chatTab.className = 'adv-log-title';
  chatTab.textContent = '对话记录';
  tabsEl.appendChild(chatTab);

  const closeBtn = doc.createElement('button');
  closeBtn.type = 'button';
  closeBtn.className = 'adv-log-close-btn';
  closeBtn.textContent = '关闭';
  closeBtn.setAttribute('aria-label', '关闭对话记录');

  headerEl.appendChild(tabsEl);
  headerEl.appendChild(closeBtn);

  // Search & filter bar
  const toolsEl = doc.createElement('div');
  toolsEl.className = 'adv-log-tools';
  const searchInput = doc.createElement('input');
  searchInput.type = 'search';
  searchInput.id = 'advLogSearch';
  searchInput.placeholder = '搜索对话记录…';
  searchInput.setAttribute('aria-label', '搜索对话记录');
  searchInput.autocomplete = 'off';
  toolsEl.appendChild(searchInput);

  /** @type {Array<any>} */
  const filterButtons = LOG_FILTERS.filter(([value]) => !['diary', 'saves', 'album'].includes(value) || !deps.favoritesStore).map(([value, label]) => {
    const button = doc.createElement('button');
    button.type = 'button';
    button.dataset.logFilter = value;
    button.setAttribute('data-log-filter', value);
    button.textContent = label;
    button.setAttribute('aria-pressed', String(value === 'all'));
    (TABS.has(value) ? tabsEl : toolsEl).appendChild(button);
    return button;
  });

  const globalBtn = doc.createElement('button');
  globalBtn.type = 'button';
  globalBtn.dataset.logFilter = 'global';
  globalBtn.setAttribute('data-log-filter', 'global');
  globalBtn.textContent = '跨会话';
  globalBtn.setAttribute('aria-pressed', 'false');
  const globalSearchAllowed = deps.globalSearch !== false; // false in the offline demo: no real history
  if (globalSearchAllowed) toolsEl.appendChild(globalBtn);

  const exportScriptBtn = Object.assign(doc.createElement('button'), { type: 'button', className: 'log-chip', textContent: '导出剧本' });
  exportScriptBtn.dataset.logAction = 'export-script';
  exportScriptBtn.setAttribute('data-log-action', 'export-script');
  exportScriptBtn.setAttribute('aria-label', '导出对话剧本为 Markdown');
  toolsEl.appendChild(exportScriptBtn);

  const countEl = doc.createElement('span');
  countEl.id = 'advLogFilterCount';
  countEl.setAttribute('aria-live', 'polite');
  countEl.hidden = true;
  toolsEl.appendChild(countEl);

  const emptyEl = doc.createElement('div');
  emptyEl.className = 'adv-log-empty';
  emptyEl.textContent = '没有找到匹配的对话记录';

  // List
  const listEl = doc.createElement('div');
  listEl.className = 'adv-log-list';
  // Clicking a line's text focuses the list itself rather than the stage behind it,
  // so the arrow and page keys go on scrolling the LOG afterwards.
  listEl.setAttribute('tabindex', '-1');

  // More button for older history paging
  const moreBtn = doc.createElement('button');
  moreBtn.type = 'button';
  moreBtn.className = 'adv-log-more-btn';
  moreBtn.textContent = '加载更早的记录';
  moreBtn.setAttribute('aria-label', '加载更早的记录');

  overlayEl.appendChild(headerEl);
  overlayEl.appendChild(toolsEl);
  overlayEl.appendChild(listEl);

  let searchQuery = '';
  /** @type {'all' | 'assistant' | 'voiced' | 'favorites' | 'diary' | 'saves' | 'album'} */
  let logFilter = 'all';
  let globalMode = false;
  // A store of its own (the demo's) stays in the browser; the player's stars live on the server.
  const saved = deps.favoritesStore ? null : createSavedLines({
    store: createLineFavoritesStore(undefined, Infinity), onToast: deps.onToast, ...deps.savedLines,
    onChange: () => listEl.querySelectorAll('.adv-log-fav').forEach(star => star._sync?.()),
  });
  const favorites = saved?.favorites || deps.favoritesStore;

  let loadingOlder = false;
  /** @type {any} */
  let renderedMessages = null;
  let renderRevision = 0;

  const state = {
    destroyed: false,
    replaySequence: 0,
    /** @type {string | null} */
    activeReplayKey: null,
    /** @type {any} */
    activeReplayButton: null,
    // Line index of a replay started on the streaming reply, whose saved copy gets a new id.
    /** @type {number | null} */
    activeReplayLiveIndex: null,
    /** @type {any} */
    activeRegeneration: null,
  };

  const regenerationFeedback = new Map();
  /** @type {Map<string, any>} */
  const assistantLineEntries = new Map();
  /** @type {Map<string, any>} */
  const legacyEntries = new Map();
  const failedAudio = new Set();
  const loadNotes = new Map();

  function getNow() {
    return typeof deps.wallNow === 'function' ? deps.wallNow() : Date.now();
  }

  function isVoiceEnabled() {
    return typeof deps.voiceEnabled === 'function' ? Boolean(deps.voiceEnabled()) : true;
  }

  function isHiddenLine(msg, line) {
    const hidden = deps.getHiddenFrom?.();
    return Boolean(hidden)
      && (hidden.messageIds || []).some(id => String(id) === String(msg?.id))
      && Number(line?.index) > Number(hidden.after);
  }

  function refreshAllAudioStates() {
    if (globalMode) return;
    const storedMessages = new Set(deps.getSession?.()?.messages || []);
    for (const entry of listEl.querySelectorAll('.adv-log-entry')) {
      entry._refreshAudioState?.(storedMessages);
    }
    if (logFilter === 'voiced') applyFilter();
  }

  /** @param {{ feedback?: any }} [opts] */
  function cancelRegeneration({ feedback } = {}) {
    if (!state.activeRegeneration) return;
    const pending = state.activeRegeneration;
    state.activeRegeneration = null;
    if (feedback) regenerationFeedback.set(pending.key, feedback);
    else regenerationFeedback.delete(pending.key);
    pending.controller.abort();
    refreshAllAudioStates();
  }

  function stopReplay() {
    ++state.replaySequence;
    state.activeReplayButton?.classList.remove('is-playing');
    state.activeReplayButton = null;
    state.activeReplayKey = null;
    state.activeReplayLiveIndex = null;
    deps.stopOtherVoice?.();
    deps.audio?.stopLine?.({ fadeMs: 0 });
  }

  const renderCtx = {
    doc,
    deps,
    state,
    favorites,
    failedAudio,
    loadNotes,
    regenerationFeedback,
    assistantLineEntries,
    getNow,
    isVoiceEnabled,
    isHiddenLine,
    getLogFilter: () => logFilter,
    applyFilter: () => applyFilter(),
    refreshAllAudioStates, rerender: () => renderAll(),
    cancelRegeneration,
    stopReplay,
  };

  function syncFilterButtons() {
    for (const button of filterButtons) {
      button.setAttribute('aria-pressed', String(button.dataset.logFilter === logFilter));
    }
    globalBtn.setAttribute('aria-pressed', String(globalMode && !onPage()));
    const chatShown = !TABS.has(logFilter);
    chatTab.setAttribute('aria-pressed', String(chatShown));
    const what = chatShown ? '对话记录' : LOG_FILTERS.find(([value]) => value === logFilter)?.[1].replace('已', '');
    searchInput.placeholder = `搜索${what}…`;
    searchInput.setAttribute('aria-label', `搜索${what}`);
    for (const button of [...filterButtons, globalBtn, exportScriptBtn]) if (button.parentNode === toolsEl) button.hidden = !chatShown;
  }

  const globalSearch = createGlobalSearchController({
    doc,
    listEl,
    countEl,
    searchChatMessages: deps.searchChatMessages || defaultSearchChatMessages,
    getRoleFilter: () => (logFilter === 'assistant' ? 'assistant' : null),
    getPlayerName: () => deps.getSettings?.()?.advPlayerName || '我',
    onSelectHit: jumpTo,
    ...(deps.globalSearchDebounceMs !== undefined ? { debounceMs: deps.globalSearchDebounceMs } : {}),
  });

  function jumpTo(hit) {
    if (state.destroyed) return;
    handleClose();
    deps.onJumpSession?.(hit?.session_id, hit);
  }

  const replay = { state, stop: stopReplay, audio: deps.audio };
  /** Filters that show something else than this chat. @type {Record<string, any>} */
  const pages = saved ? { diary: createDiaryView({ doc, listEl, countEl, getSession: () => deps.getSession?.(), voiceEnabled: isVoiceEnabled, replay, ...deps.diary }), saves: createSavesView({
    doc, listEl, countEl, getSession: () => deps.getSession?.(), isBusy: () => Boolean(deps.controller?.busy),
    onLoad: saveId => { handleClose(); deps.onForkFromMessage?.({ saveId }); }, ...deps.saves,
  }), album: createAlbumView({ doc, listEl, countEl, ...deps.album }), favorites: createSavedLinesView({
    doc, listEl, countEl, saved, getSettings: () => deps.getSettings?.() || {}, voiceEnabled: isVoiceEnabled,
    replay,
    onOpen: line => jumpTo({ session_id: line.session_id, message_id: line.message_id, role: 'assistant', snippet: line.zh }),
  }) } : {};
  const onPage = () => Boolean(pages[logFilter]);
  const hidePages = () => Object.values(pages).forEach(page => page.hide());

  /** Fills the list with a page of its own, or with the lines of every chat that match the search. */
  function showEveryChat() {
    for (const [name, page] of Object.entries(pages)) if (name !== logFilter) page.hide();
    if (onPage()) { globalSearch.deactivate(); pages[logFilter].show(searchInput.value); } else globalSearch.activate(searchInput.value);
  }

  function registerRenderedEntry(entryEl) {
    if (!entryEl?.classList?.contains('is-assistant')) return;
    const msgId = String(entryEl.dataset?.msgId ?? '');
    if (entryEl.classList.contains('is-legacy')) {
      legacyEntries.set(msgId, entryEl);
    }
    if (entryEl.dataset?.lineIndex !== undefined) {
      assistantLineEntries.set(entryKey(msgId, entryEl.dataset.lineIndex), entryEl);
    }
  }

  function renderAll() {
    if (state.destroyed || globalMode) return;
    const hadFocus = listEl.contains(doc.activeElement);
    assistantLineEntries.clear();
    legacyEntries.clear();
    const session = deps.getSession?.();
    const settings = deps.getSettings?.() || {};
    renderedMessages = session?.messages;
    renderRevision += 1;

    const fragment = typeof doc.createDocumentFragment === 'function' ? doc.createDocumentFragment() : null;
    /** @type {any[] | null} */
    const nodes = fragment ? null : [];
    const appendNode = (node) => {
      if (fragment) fragment.appendChild(node);
      else /** @type {any[]} */ (nodes).push(node);
    };

    if (session?.hasMoreHistory) {
      moreBtn.hidden = false;
      moreBtn.disabled = Boolean(session.loadingOlder || loadingOlder || deps.controller?.busy);
      moreBtn.textContent = session.loadingOlder || loadingOlder ? '正在加载更早的记录…'
        : deps.controller?.busy ? '回复完成后可查看更早的记录' : '加载更早的记录';
      appendNode(moreBtn);
    } else {
      moreBtn.hidden = true;
    }

    const sessionMessages = session?.messages || [];
    const storedMessages = new Set(sessionMessages);
    const messageIds = new Set(sessionMessages.map(msg => msg?.id));
    const messages = sessionMessages.filter(msg => sessionMessages.length === 1 || !isStarterGreeting(msg)); // Not the character's words.
    const live = deps.getLiveMessage?.();
    if (live && !messageIds.has(live.id)) messages.push(live);
    for (const msg of messages) {
      const entries = buildEntriesForMessage(msg, settings, storedMessages, renderCtx);
      for (const entry of entries) {
        registerRenderedEntry(entry);
        appendNode(entry);
      }
    }
    if (fragment) listEl.replaceChildren(fragment);
    else listEl.replaceChildren(.../** @type {any[]} */ (nodes));
    applyFilter();
    // The list itself stays in place; only a focused entry inside it is gone.
    if (hadFocus && doc.activeElement !== listEl) closeBtn.focus();
  }

  function rendersMessages(messages) {
    return messages === renderedMessages;
  }

  const filtering = () => Boolean(searchQuery) || logFilter !== 'all';
  let filterApplied = false;

  // Hides the entries the search or filter leaves out and reports how many are left.
  function applyFilter() {
    if (state.destroyed) return;
    syncFilterButtons();
    if (globalMode) return showEveryChat();
    const active = filtering();
    countEl.hidden = !active;
    if (!active && !filterApplied) return;
    filterApplied = active;
    let total = 0, shown = 0;
    for (const entry of listEl.querySelectorAll('.adv-log-entry')) {
      const visible = !active || entryMatches(entry, logFilter, searchQuery);
      entry.hidden = !visible;
      total += 1;
      if (visible) shown += 1;
    }
    countEl.textContent = active ? `匹配 ${shown} / ${total}` : '';
    if (active && shown === 0) listEl.appendChild(emptyEl);
    else emptyEl.remove?.();
  }

  function setGlobalMode(enabled) {
    const next = Boolean(enabled) && globalSearchAllowed;
    if (next === globalMode) return;
    globalMode = next;
    if (globalMode) {
      if (logFilter === 'voiced') logFilter = 'all';
      filterApplied = false;
      syncFilterButtons();
      showEveryChat();
    } else {
      globalSearch.deactivate(); hidePages();
      syncFilterButtons();
      renderAll();
      listEl.scrollTop = listEl.scrollHeight;
    }
  }

  function resetFilter() {
    const wasGlobal = globalMode;
    searchQuery = '';
    searchInput.value = '';
    logFilter = 'all';
    globalMode = false;
    globalSearch.deactivate(); hidePages();
    syncFilterButtons();
    if (wasGlobal) renderAll(); else applyFilter();
  }

  searchInput.addEventListener?.('input', () => {
    searchQuery = String(searchInput.value || '').trim().toLocaleLowerCase();
    applyFilter();
  });

  for (const button of filterButtons) {
    button.onclick = event => {
      event.stopPropagation();
      const nextFilter = /** @type {'all' | 'assistant' | 'voiced' | 'favorites' | 'diary' | 'saves' | 'album'} */ (button.dataset.logFilter);
      const wasPage = onPage();
      logFilter = nextFilter;
      const everyChat = onPage() || (globalMode && !wasPage && nextFilter !== 'voiced');
      if (everyChat !== globalMode) setGlobalMode(everyChat); else applyFilter();
    };
  }

  chatTab.onclick = event => {
    event.stopPropagation();
    if (!TABS.has(logFilter)) return;
    logFilter = 'all';
    if (globalMode) setGlobalMode(false); else applyFilter();
  };

  globalBtn.onclick = event => {
    event.stopPropagation();
    setGlobalMode(!globalMode);
  };

  exportScriptBtn.onclick = event => { event.stopPropagation();
    if (!state.destroyed) exportDialogueScript({ doc, session: deps.getSession?.(), liveMessage: deps.getLiveMessage?.(), settings: deps.getSettings?.() || {}, character: deps.getCharacter?.(), favorites, exportedAt: getNow(), onToast: deps.onToast });
  };

  moreBtn.onclick = async () => {
    const session = deps.getSession?.();
    if (state.destroyed || globalMode || !session || session.loadingOlder || loadingOlder || deps.controller?.busy) return;
    loadingOlder = true;
    // Disabling and re-rendering the button drops its focus; a keyboard player pages on with Enter.
    const hadFocus = doc.activeElement === moreBtn;
    moreBtn.disabled = true;
    moreBtn.textContent = '正在加载更早的记录…';

    const prevScrollHeight = listEl.scrollHeight;
    const prevScrollTop = listEl.scrollTop;
    const revBeforeLoad = renderRevision;

    try {
      await deps.loadOlderHistory?.(session);
    } catch (err) {
      console.warn('Failed to load older history:', err);
    } finally {
      loadingOlder = false;
      moreBtn.disabled = Boolean(session.loadingOlder || deps.controller?.busy);
      moreBtn.textContent = session.loadingOlder ? '正在加载更早的记录…'
        : deps.controller?.busy ? '回复完成后可查看更早的记录' : '加载更早的记录';
    }

    if (state.destroyed || globalMode || deps.getSession?.() !== session) return;
    if (renderRevision === revBeforeLoad || !rendersMessages(session.messages) || moreBtn.hidden !== !session.hasMoreHistory) {
      renderAll();
    }
    const delta = listEl.scrollHeight - prevScrollHeight;
    listEl.scrollTop = Math.max(0, prevScrollTop + delta);
    if (hadFocus) (moreBtn.hidden ? closeBtn : moreBtn).focus();
  };

  // Close handlers
  function handleClose() {
    globalSearch.deactivate();
    cancelRegeneration();
    stopReplay();
    deps.onClose?.();
  }

  closeBtn.onclick = event => {
    // The log is gone once this runs, but the click still bubbles to the stage,
    // which would read it as an advance.
    event.stopPropagation();
    handleClose();
  };

  // Esc and focus trap
  function handleKeydown(e) {
    // Native dialog controls keep their defaults; stage shortcuts never own these events.
    e.stopPropagation();
    if (e.key === 'F5' && e.repeat) {
      e.preventDefault();
      return;
    }
    if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      // A typed search is cleared first; the next Esc closes the LOG.
      if (searchInput.value) {
        searchQuery = '';
        searchInput.value = '';
        applyFilter();
        return;
      }
      handleClose();
      return;
    }
    // The LOG opens with focus on 关闭, which sits outside the scrolling list, so the
    // browser has nothing to scroll for these keys. Inside the list it scrolls natively.
    if (SCROLL_KEYS.has(e.key) && !e.altKey && !e.ctrlKey && !e.metaKey && !listEl.contains(e.target) && e.target !== searchInput) {
      e.preventDefault();
      const max = Math.max(0, listEl.scrollHeight - listEl.clientHeight);
      const page = Math.max(LINE_SCROLL_PX, listEl.clientHeight - LINE_SCROLL_PX);
      const next = {
        ArrowUp: listEl.scrollTop - LINE_SCROLL_PX,
        ArrowDown: listEl.scrollTop + LINE_SCROLL_PX,
        PageUp: listEl.scrollTop - page,
        PageDown: listEl.scrollTop + page,
        Home: 0,
        End: max,
      }[e.key];
      listEl.scrollTop = Math.min(max, Math.max(0, next));
      return;
    }
    if (e.key === 'Tab') {
      const focusable = [
        ...overlayEl.querySelectorAll('button, input, select, textarea, [tabindex]'),
      ].filter((node) => !node.disabled && !node.hidden && node.isConnected && node.tabIndex >= 0
        && !node.closest?.('.adv-log-entry')?.hidden);
      if (!focusable.length) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      // Focus on the list itself (after clicking a line) has no Tab neighbour inside the dialog.
      if (!focusable.includes(doc.activeElement) || first === last) {
        e.preventDefault();
        first.focus();
      } else if (e.shiftKey && doc.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && doc.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    }
  }

  overlayEl.addEventListener('keydown', handleKeydown);
  disposers.push(() => overlayEl.removeEventListener('keydown', handleKeydown));
  // A button that redraws the list is gone with the focus it had; the keys then go to the page itself.
  const handleLostKey = e => { if (e.target === doc.body) handleKeydown(e); };
  doc.addEventListener?.('keydown', handleLostKey);
  disposers.push(() => doc.removeEventListener?.('keydown', handleLostKey));
  const stopPointer = e => e.stopPropagation();
  overlayEl.addEventListener('pointerdown', stopPointer);
  disposers.push(() => overlayEl.removeEventListener('pointerdown', stopPointer));

  // Wheel down at bottom to close
  function handleWheel(e) {
    // Ctrl+wheel and a touchpad pinch zoom the page; they do not close the log.
    if (e.ctrlKey || e.metaKey) return;
    if (e.deltaY > 0) {
      const atBottom = listEl.scrollHeight - listEl.scrollTop - listEl.clientHeight <= 2;
      if (atBottom) {
        e.preventDefault();
        e.stopPropagation();
        handleClose();
      }
    }
  }

  listEl.addEventListener('wheel', handleWheel, { passive: false });
  disposers.push(() => listEl.removeEventListener('wheel', handleWheel));

  // Controller live turn subscriptions
  const controller = deps.controller;
  if (controller?.on) {
    disposers.push(
      controller.on('turnstart', (event) => {
        if (globalMode) return;
        const session = deps.getSession?.();
        if (event.originId && session && event.originId !== session.id) return;
        renderAll();
        listEl.scrollTop = listEl.scrollHeight;
      })
    );

    disposers.push(
      controller.on('line', (event) => {
        if (globalMode) return;
        const session = deps.getSession?.();
        const msg = session?.messages?.find(m => m.id === event.messageId) || deps.getLiveMessage?.();
        if (!msg || msg.id !== event.messageId) return;
        if (isHiddenLine(msg, event.line)) return;
        const settings = deps.getSettings?.() || {};
        const atBottom = listEl.scrollHeight - listEl.scrollTop - listEl.clientHeight <= 20;
        const msgIdStr = String(event.messageId);
        const key = entryKey(msgIdStr, event.line.index);
        let existing = assistantLineEntries.get(key) || legacyEntries.get(msgIdStr) || null;
        if (existing && existing.parentNode !== listEl) existing = null;
        const entryEl = renderAssistantLineEntry(event.line, msg, settings, undefined, renderCtx);
        if (existing) {
          existing.replaceWith(entryEl);
          if (legacyEntries.get(msgIdStr) === existing) legacyEntries.delete(msgIdStr);
        } else {
          listEl.appendChild(entryEl);
        }
        assistantLineEntries.set(key, entryEl);
        if (filterApplied) applyFilter();
        if (atBottom) listEl.scrollTop = listEl.scrollHeight;
      })
    );

    disposers.push(
      controller.on('line_audio', (event) => {
        if (globalMode) return;
        const match = assistantLineEntries.get(entryKey(event.messageId, event.line));
        if (match?.parentNode === listEl && match._updateLineAudio) {
          match._updateLineAudio(event.status, event.chunks);
          if (logFilter === 'voiced') applyFilter();
        }
      })
    );

    for (const kind of ['done', 'error', 'cancelled']) {
      disposers.push(
        controller.on(kind, event => {
          if (globalMode) return;
          if (event.originId && event.originId !== deps.getSession?.()?.id) return;
          // Reconcile open entries to reflect stored message snapshot
          const prevScrollHeight = listEl.scrollHeight;
          const prevScrollTop = listEl.scrollTop;
          const wasAtBottom = prevScrollHeight - prevScrollTop - listEl.clientHeight <= 20;
          // The saved reply replaces the streaming one under a new id; keep its replay marked.
          if (state.activeReplayLiveIndex !== null && event.message?.id != null) {
            state.activeReplayKey = regenerationKey(event.message.id, state.activeReplayLiveIndex);
          }
          state.activeReplayLiveIndex = null;
          if (kind === 'done' && event.message) migrateFavoriteMessageKeys(favorites, { sessionId: deps.getSession?.()?.id, fromMessageId: deps.getLiveMessage?.()?.id, toMessage: event.message });

          renderAll();

          if (wasAtBottom) {
            listEl.scrollTop = listEl.scrollHeight;
          } else {
            const delta = listEl.scrollHeight - prevScrollHeight;
            listEl.scrollTop = Math.max(0, prevScrollTop + delta);
          }
        })
      );
    }
  }

  renderAll();
  syncFilterButtons();
  saved?.load().catch(() => {}); // Offline, the browser's own stars still show.

  if (container) container.appendChild(overlayEl);

  // Open at the newest entry
  listEl.scrollTop = listEl.scrollHeight;

  // Initial focus into dialog
  closeBtn.focus?.();

  return {
    element: overlayEl,
    listElement: listEl,
    closeButton: closeBtn,
    moreButton: moreBtn,
    searchInput,
    favoritesStore: favorites,
    renderAll,
    rendersMessages,
    resetFilter,
    stopReplay,
    destroy() {
      if (state.destroyed) return;
      state.destroyed = true;
      globalSearch.destroy();
      cancelRegeneration();
      stopReplay();
      assistantLineEntries.clear();
      legacyEntries.clear();
      for (const off of disposers.splice(0)) off();
      overlayEl.remove();
    },
  };
}
