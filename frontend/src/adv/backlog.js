// @ts-check
/**
 * backlog.js - ADV dedicated LOG (backlog) overlay component.
 *
 * Implements §4.2, §4.4 and SPEC Part 1:
 * - One entry per logical line from active session messages
 * - Assistant lines with speaker, primary text, and subtitle (honoring advSubtitleLanguage)
 * - Legacy assistant messages with whole text
 * - User messages with advPlayerName and recording playback
 * - Failed user messages with inline reason, retry/settings and recording playback
 * - Per-line voice replay with exclusive playback and 7-day expiration checks
 * - Paging via loadOlderSessionHistory with scroll position preservation
 * - Live turn updates via controller subscriptions (turnstart, line, line_audio, done, error, cancelled); while the stage presents a turn, only its shown lines are listed
 * - Accessibility: role="dialog", aria-modal="true", accessible name, focus trap and focus return
 * - Keyboard & gesture controls: Esc / close button / wheel-down at bottom to close
 * - Text rendered strictly with textContent
 */

import { createLineFavoritesStore, makeLineFavoriteKey } from './line_favorites.js';

const SEVEN_DAYS_MS = 7 * 24 * 60 * 60 * 1000;
// A double-click's second hit lands on the button that just became「取消生成」.
const REGENERATE_CANCEL_GRACE_MS = 500;
const SCROLL_KEYS = new Set(['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End']);
const LINE_SCROLL_PX = 40;
/** @type {ReadonlyArray<['all' | 'assistant' | 'voiced' | 'favorites', string]>} */
const LOG_FILTERS = [['all', '全部'], ['assistant', '仅角色'], ['voiced', '有语音'], ['favorites', '已收藏']];

/** @param {Array<unknown>} parts */
const searchText = (...parts) => parts.map(part => String(part ?? '')).join('\n').toLocaleLowerCase();
/** @param {any} audio */
const hasPlayableAudio = audio => Array.isArray(audio?.chunks) && audio.chunks.length > 0
  && (audio.status === 'ready' || audio.status === 'failed');

function resolveLogTexts(lineOrMsg, settings = {}) {
  const primaryLang = settings.advPrimaryLanguage || 'zh';
  const subtitleLang = settings.advSubtitleLanguage !== undefined ? settings.advSubtitleLanguage : 'ja';

  let primary = (lineOrMsg[primaryLang] ?? '').trim();
  const fallbackLang = primaryLang === 'zh' ? 'ja' : 'zh';
  if (!primary) {
    primary = (lineOrMsg[fallbackLang] ?? '').trim();
  }

  let subtitle = '';
  if (subtitleLang !== 'none' && subtitleLang !== primaryLang) {
    subtitle = (lineOrMsg[subtitleLang] ?? '').trim();
    if (subtitle === primary) {
      subtitle = '';
    }
  }

  return { primary, subtitle };
}

export function createBacklog(container, deps = {}) {
  const doc = container?.ownerDocument || globalThis.document;
  const disposers = [];

  const overlayEl = doc.createElement('div');
  overlayEl.className = 'adv-log-overlay';
  overlayEl.setAttribute('role', 'dialog');
  overlayEl.setAttribute('aria-modal', 'true');
  overlayEl.setAttribute('aria-label', '对话记录');

  // Header
  const headerEl = doc.createElement('div');
  headerEl.className = 'adv-log-header';

  const titleEl = doc.createElement('span');
  titleEl.className = 'adv-log-title';
  titleEl.textContent = '对话记录';

  const closeBtn = doc.createElement('button');
  closeBtn.type = 'button';
  closeBtn.className = 'adv-log-close-btn';
  closeBtn.textContent = '关闭';
  closeBtn.setAttribute('aria-label', '关闭对话记录');

  headerEl.appendChild(titleEl);
  headerEl.appendChild(closeBtn);

  // Search & filter bar: narrows the loaded entries without touching history.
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
  const filterButtons = LOG_FILTERS.map(([value, label]) => {
    const button = doc.createElement('button');
    button.type = 'button';
    button.dataset.logFilter = value;
    button.setAttribute('data-log-filter', value);
    button.textContent = label;
    button.setAttribute('aria-pressed', String(value === 'all'));
    toolsEl.appendChild(button);
    return button;
  });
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
  /** @type {'all' | 'assistant' | 'voiced' | 'favorites'} */
  let logFilter = 'all';
  const favorites = deps.favoritesStore || createLineFavoritesStore();

  let loadingOlder = false;
  let destroyed = false;
  /** @type {any} */
  let renderedMessages = null;
  let renderRevision = 0;
  let replaySequence = 0;
  let activeReplayKey = null;
  let activeReplayButton = null;
  // Line index of a replay started on the streaming reply, whose saved copy gets a new id.
  let activeReplayLiveIndex = null;
  let activeRegeneration = null;
  const regenerationFeedback = new Map();
  const regenerationKey = (messageId, lineIndex) => `${messageId}:${lineIndex}`;
  /** @type {Map<string, any>} */
  const assistantLineEntries = new Map();
  /** @type {Map<string, any>} */
  const legacyEntries = new Map();
  const entryKey = (messageId, lineIndex) => `${String(messageId ?? '')}:${String(lineIndex)}`;
  const failedAudio = new Set();
  const loadNotes = new Map();
  const audioKey = line => JSON.stringify(line?.audio?.chunks || []);

  function extractLegacyChunks(msg) {
    if (Array.isArray(msg?.audioChunks) && msg.audioChunks.length > 0) {
      return msg.audioChunks.map((c, i) => {
        const url = typeof c === 'string' ? c : (c?.url || c?.audio_url || '');
        const sentence = typeof c === 'object' ? (c?.sentence || msg.japanese || '') : (msg.japanese || '');
        return { index: i, url, audio_url: url, sentence };
      }).filter(c => Boolean(c.url));
    }
    if (Array.isArray(msg?.audioUrls) && msg.audioUrls.length > 0) {
      return msg.audioUrls.map((url, i) => ({
        index: i,
        url: typeof url === 'string' ? url : (url?.url || url?.audio_url || ''),
        audio_url: typeof url === 'string' ? url : (url?.audio_url || url?.url || ''),
        sentence: i === 0 ? (msg.japanese || '') : '',
      })).filter(c => Boolean(c.url));
    }
    if (msg?.audio_url) {
      return [{
        index: 0,
        url: msg.audio_url,
        audio_url: msg.audio_url,
        sentence: msg.japanese || '',
      }];
    }
    if (Array.isArray(msg?.audio?.chunks) && msg.audio.chunks.length > 0) {
      return msg.audio.chunks.map((c, i) => {
        const url = typeof c === 'string' ? c : (c?.audio_url || c?.url || '');
        const sentence = typeof c === 'object' ? (c?.sentence || msg.japanese || '') : (msg.japanese || '');
        return { index: i, url, audio_url: url, sentence };
      }).filter(c => Boolean(c.url));
    }
    return [];
  }
  const loadRetryText = {
    timeout: '音频加载超时，请稍后在「对话记录」里再点「语音」重试。',
    network: '音频加载失败，请稍后在「对话记录」里再点「语音」重试。',
  };

  function refreshAllAudioStates() {
    const storedMessages = new Set(deps.getSession?.()?.messages || []);
    for (const entry of listEl.querySelectorAll('.adv-log-entry')) {
      entry._refreshAudioState?.(storedMessages);
    }
    if (logFilter === 'voiced') applyFilter();
  }

  /** @param {{ feedback?: any }} [opts] */
  function cancelRegeneration({ feedback } = {}) {
    if (!activeRegeneration) return;
    const pending = activeRegeneration;
    activeRegeneration = null;
    if (feedback) regenerationFeedback.set(pending.key, feedback);
    else regenerationFeedback.delete(pending.key);
    pending.controller.abort();
    refreshAllAudioStates();
  }

  function stopReplay() {
    ++replaySequence;
    activeReplayButton?.classList.remove('is-playing');
    activeReplayButton = null;
    activeReplayKey = null;
    activeReplayLiveIndex = null;
    deps.stopOtherVoice?.();
    deps.audio?.stopLine?.({ fadeMs: 0 });
  }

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

  function updateReplayButtonState(btn, line, msg, statusSpan) {
    const chunks = line?.audio?.chunks || [];
    const status = line?.audio?.status;
    const hasPlayableChunks = Array.isArray(chunks) && chunks.length > 0 && (status === 'ready' || status === 'failed');
    const voiceOn = isVoiceEnabled();
    const now = getNow();
    const msgTs = line?.audio?.generated_at ?? msg?.ts ?? now;
    const isExpired = (now - msgTs) > SEVEN_DAYS_MS;

    let unavailable = false;
    let retryText = '';
    if (line && (failedAudio.size > 0 || loadNotes.size > 0)) {
      const key = audioKey(line);
      unavailable = failedAudio.has(key);
      if (!unavailable && loadNotes.size > 0) {
        retryText = loadNotes.get(key) || '';
      }
    }
    const isPartialFailed = !unavailable && !retryText && status === 'failed' && hasPlayableChunks && voiceOn && !isExpired;
    statusSpan.hidden = !unavailable && !retryText && !isPartialFailed;
    statusSpan.textContent = unavailable
      ? '语音已过期或不可用'
      : (retryText || (isPartialFailed ? '部分语音未生成，可重新生成' : ''));
    if (unavailable) {
      btn.disabled = true;
      btn.title = '语音已过期或不可用';
      btn.setAttribute('aria-disabled', 'true');
      btn.setAttribute('aria-label', btn.title);
    } else if (!hasPlayableChunks && status === 'pending') {
      btn.disabled = true;
      btn.title = '语音生成中';
      btn.setAttribute('aria-disabled', 'true');
      btn.setAttribute('aria-label', '语音生成中');
    } else if (!hasPlayableChunks) {
      btn.disabled = true;
      btn.title = '无语音';
      btn.setAttribute('aria-disabled', 'true');
      btn.setAttribute('aria-label', '无语音');
    } else if (!voiceOn) {
      btn.disabled = true;
      btn.title = '语音已关闭';
      btn.setAttribute('aria-disabled', 'true');
      btn.setAttribute('aria-label', '语音已关闭');
    } else if (isExpired) {
      btn.disabled = true;
      btn.title = '语音已过期（超过7天）';
      btn.setAttribute('aria-disabled', 'true');
      btn.setAttribute('aria-label', '语音已过期（超过7天）');
    } else {
      btn.disabled = false;
      btn.title = '播放语音';
      btn.removeAttribute('aria-disabled');
      btn.setAttribute('aria-label', '播放语音');
    }
  }

  function bindRegenerateControl({
    msg,
    lineIndex,
    getText,
    getStatus,
    replayBtn,
    regenerateBtn,
    refreshAudioState,
    onSuccess,
  }) {
    const lineKey = regenerationKey(msg.id, lineIndex);

    /** @param {Set<any>} [storedMessages] */
    function refreshRepairButton(storedMessages) {
      const generating = activeRegeneration?.key === lineKey;
      const isExplicitEmpty = Array.isArray(msg.lines) && msg.lines.length === 0;
      const status = getStatus();
      const needsRepair = !isExplicitEmpty && status !== 'pending'
        && (replayBtn.disabled || status === 'failed') && isVoiceEnabled();
      regenerateBtn.hidden = !deps.regenerateLineAudio || (!generating && !needsRepair);
      const voice = deps.getRecoveryVoice?.();
      regenerateBtn.textContent = generating ? '取消生成' : voice ? '用当前音色重新生成' : '选择音色';
      regenerateBtn.title = generating ? '取消本次语音生成' : voice ? `使用「${voice.name}」重新生成这一句` : '先为当前会话选择音色';
      regenerateBtn.setAttribute('aria-label', regenerateBtn.title);
      const text = getText();
      const inSession = () => (storedMessages
        ? storedMessages.has(msg)
        : Boolean(deps.getSession?.()?.messages?.includes(msg)));
      regenerateBtn.disabled = !generating && (isExplicitEmpty || Boolean(deps.controller?.busy)
        || !inSession()
        || !text?.trim() || !/[\p{L}\p{N}]/u.test(text) || text.length > 2000);
      if (regenerateBtn.disabled && !generating) {
        regenerateBtn.title = deps.controller?.busy ? '请等待当前回复完成后再重新生成'
          : !text?.trim() || !/[\p{L}\p{N}]/u.test(text) ? '这句缺少可配音的日文台词'
          : text.length > 2000 ? '这句台词过长，暂时无法单句重新生成' : '请等待历史记录保存完成';
        regenerateBtn.setAttribute('aria-label', regenerateBtn.title);
      }
      if (generating) regenerateBtn.setAttribute('aria-busy', 'true');
      else regenerateBtn.removeAttribute('aria-busy');
    }

    regenerateBtn.onclick = async e => {
      e.stopPropagation();
      if (destroyed) return;
      if (activeRegeneration?.key === lineKey) {
        if (getNow() - activeRegeneration.startedAt < REGENERATE_CANCEL_GRACE_MS) return;
        cancelRegeneration({ feedback: '已取消本次生成，原音频已保留。' });
        return;
      }
      refreshRepairButton();
      if (regenerateBtn.disabled || regenerateBtn.hidden) return;
      if (!deps.getRecoveryVoice?.()) { deps.onChooseVoice?.(); return; }
      cancelRegeneration();
      const controller = new AbortController();
      const pending = { key: lineKey, controller, startedAt: getNow() };
      activeRegeneration = pending;
      regenerationFeedback.set(lineKey, '正在生成这句语音…');
      refreshAudioState();
      let feedback = '';
      try {
        const result = await deps.regenerateLineAudio({ messageId: msg.id, lineIndex, signal: controller.signal });
        if (destroyed || controller.signal.aborted || activeRegeneration !== pending) return;
        onSuccess(result);
        feedback = result.remoteUpdated
          ? (result.saved === false
            ? '这一句已在另一网页修好；本地缓存未更新'
            : '这一句已在另一网页修好，已更新')
          : result.persisted === true && result.saved === false
          ? '语音已生成；浏览器记录未更新，点语音播放。'
          : result.saved === false ? '语音已生成，但保存失败。请到「设置中心 → 备份与更新」导出聊天备份。'
          : result.persisted === false ? '语音已生成，修复记录保存在本浏览器；点语音播放。' : '语音已生成，点语音播放。';
      } catch (error) {
        if (destroyed || controller.signal.aborted || activeRegeneration !== pending || error.name === 'AbortError') return;
        feedback = /[\u3400-\u9fff]/.test(error.message || '') ? error.message : '这句语音未能生成，原音频已保留，请检查语音服务后再试。';
      } finally {
        if (activeRegeneration === pending) {
          activeRegeneration = null;
          if (feedback) regenerationFeedback.set(lineKey, feedback);
          else regenerationFeedback.delete(lineKey);
          refreshAllAudioStates();
        }
      }
    };

    return { lineKey, refreshRepairButton };
  }

  /** @param {string} favKey */
  function createFavoriteButton(favKey) {
    const favBtn = doc.createElement('button');
    favBtn.type = 'button';
    favBtn.className = 'adv-log-fav';
    const syncFav = () => {
      const saved = favorites.has(favKey);
      favBtn.textContent = saved ? '★' : '☆';
      favBtn.setAttribute('aria-pressed', String(saved));
      favBtn.title = saved ? '取消收藏' : '收藏台词';
      favBtn.setAttribute('aria-label', favBtn.title);
    };
    syncFav();
    favBtn.onclick = (e) => {
      e.stopPropagation();
      if (destroyed) return;
      favorites.toggle(favKey);
      syncFav();
      if (logFilter === 'favorites') applyFilter();
    };
    return favBtn;
  }

  function renderAssistantLineEntry(line, msg, settings, storedMessages) {
    const entryEl = doc.createElement('div');
    entryEl.className = 'adv-log-entry is-assistant';
    entryEl.dataset.lineIndex = String(line.index);
    entryEl.dataset.msgId = String(msg.id || '');

    const header = doc.createElement('div');
    header.className = 'adv-log-entry-header';

    const speakerEl = doc.createElement('span');
    speakerEl.className = 'adv-log-speaker';
    speakerEl.textContent = deps.getCharacter?.()?.name || '角色';

    const rightControls = doc.createElement('div');
    rightControls.className = 'adv-log-entry-controls';

    const statusSpan = doc.createElement('span');
    statusSpan.className = 'adv-log-audio-status';
    statusSpan.hidden = true;

    const replayBtn = doc.createElement('button');
    replayBtn.type = 'button';
    replayBtn.className = 'adv-log-replay-btn';
    replayBtn.textContent = '语音';

    const regenerateBtn = doc.createElement('button');
    regenerateBtn.type = 'button';
    regenerateBtn.className = 'adv-log-regenerate-btn';
    const hasVoice = !msg.noVoice && !line.noVoice;

    /** @param {Set<any>} [nextStoredMessages] */
    function refreshAudioState(nextStoredMessages) {
      if (!hasVoice) return;
      updateReplayButtonState(replayBtn, line, msg, statusSpan);
      refreshRepairButton(nextStoredMessages);
      const note = regenerationFeedback.get(lineKey);
      if (note) {
        statusSpan.hidden = false;
        statusSpan.textContent = note;
      }
    }

    const { lineKey, refreshRepairButton } = bindRegenerateControl({
      msg,
      lineIndex: line.index,
      getText: () => line.ja,
      getStatus: () => line.audio?.status,
      replayBtn,
      regenerateBtn,
      refreshAudioState,
      onSuccess: result => {
        line = { ...line, audio: structuredClone(result.audio) };
      },
    });

    refreshAudioState(storedMessages);

    if (hasVoice && (activeReplayKey === lineKey || (line.index === 0 && activeReplayKey === `legacy:${msg.id}`))) {
      activeReplayKey = lineKey;
      replayBtn.classList.add('is-playing');
      activeReplayButton = replayBtn;
    }

    replayBtn.onclick = async (e) => {
      e.stopPropagation();
      if (destroyed) return;
      const key = audioKey(line);
      const hadRetryNote = loadNotes.delete(key);
      updateReplayButtonState(replayBtn, line, msg, statusSpan);
      if (hadRetryNote) {
        refreshAllAudioStates();
      }
      if (replayBtn.disabled) return;
      stopReplay();
      const thisReplay = replaySequence;
      activeReplayKey = lineKey;
      activeReplayButton = replayBtn;
      activeReplayLiveIndex = msg === deps.getLiveMessage?.() ? line.index : null;

      replayBtn.classList.add('is-playing');
      let result;
      try {
        if (deps.audio?.playLine) {
          result = await deps.audio.playLine(line.index, line.audio.chunks, { msgId: msg.id });
        } else {
          result = 'ended';
        }
      } catch {
        result = 'failed';
      }

      if (destroyed) return;
      if (activeRegeneration?.key !== lineKey && (result === 'ended' || result === 'interrupted')) {
        regenerationFeedback.delete(lineKey);
      }

      if (replaySequence === thisReplay) {
        const currentBtn = activeReplayButton || replayBtn;
        currentBtn.classList.remove('is-playing');
        activeReplayButton = null;
        activeReplayKey = null;
        activeReplayLiveIndex = null;
        if (result === 'failed') {
          failedAudio.add(key);
          loadNotes.delete(key);
          regenerationFeedback.delete(lineKey);
        } else if (loadRetryText[result]) {
          loadNotes.set(key, loadRetryText[result]);
          regenerationFeedback.delete(lineKey);
        } else if (result === 'blocked') {
          refreshAudioState();
        }
        if (result === 'failed' || loadRetryText[result]) {
          updateReplayButtonState(currentBtn, line, msg, statusSpan);
          refreshAllAudioStates();
        }
      }
    };

    const favKey = makeLineFavoriteKey({
      sessionId: deps.getSession?.()?.id,
      serverId: msg.serverMessageId,
      messageId: msg.id,
      lineIndex: line.index,
      zh: line.zh,
      ja: line.ja,
    });
    const favBtn = createFavoriteButton(favKey);

    header.appendChild(speakerEl);
    rightControls.appendChild(favBtn);
    if (hasVoice) {
      rightControls.appendChild(replayBtn);
      rightControls.appendChild(regenerateBtn);
    }
    header.appendChild(rightControls);

    const textWrap = doc.createElement('div');
    textWrap.className = 'adv-log-text-wrap';

    const { primary, subtitle } = resolveLogTexts(line, settings);

    const primaryEl = doc.createElement('div');
    primaryEl.className = 'adv-log-primary';
    primaryEl.textContent = primary;
    textWrap.appendChild(primaryEl);

    if (subtitle && settings.advSubtitleLanguage !== 'none') {
      const subtitleEl = doc.createElement('div');
      subtitleEl.className = 'adv-log-subtitle';
      subtitleEl.textContent = subtitle;
      textWrap.appendChild(subtitleEl);
    }

    textWrap.appendChild(statusSpan);

    entryEl.appendChild(header);
    entryEl.appendChild(textWrap);

    entryEl._updateLineAudio = (status, chunks) => {
      // The controller owns stored history; the view keeps its own audio snapshot.
      line = { ...line, audio: { status, chunks: chunks || [] } };
      refreshAudioState();
    };
    entryEl._refreshAudioState = refreshAudioState;
    entryEl._search = () => ({ role: 'assistant', text: searchText(line.zh, line.ja, speakerEl.textContent),
      voiced: hasVoice && hasPlayableAudio(line.audio), favorite: favorites.has(favKey) });

    return entryEl;
  }

  function renderAssistantLegacyEntry(msg, settings, storedMessages) {
    const entryEl = doc.createElement('div');
    entryEl.className = 'adv-log-entry is-assistant is-legacy';
    entryEl.dataset.msgId = String(msg.id || '');

    const header = doc.createElement('div');
    header.className = 'adv-log-entry-header';

    const speakerEl = doc.createElement('span');
    speakerEl.className = 'adv-log-speaker';
    speakerEl.textContent = deps.getCharacter?.()?.name || '角色';

    const rightControls = doc.createElement('div');
    rightControls.className = 'adv-log-entry-controls';

    const statusSpan = doc.createElement('span');
    statusSpan.className = 'adv-log-audio-status';
    statusSpan.hidden = true;

    const replayBtn = doc.createElement('button');
    replayBtn.type = 'button';
    replayBtn.className = 'adv-log-replay-btn';
    replayBtn.textContent = '语音';

    const regenerateBtn = doc.createElement('button');
    regenerateBtn.type = 'button';
    regenerateBtn.className = 'adv-log-regenerate-btn';

    const hasVoice = !msg.noVoice;

    let repairedLine = Array.isArray(msg.lines) && msg.lines.length > 0 ? msg.lines[0] : null;

    const { lineKey, refreshRepairButton } = bindRegenerateControl({
      msg,
      lineIndex: 0,
      getText: () => msg.japanese,
      getStatus: () => getTargetLine()?.audio?.status,
      replayBtn,
      regenerateBtn,
      refreshAudioState,
      onSuccess: result => {
        repairedLine = result.line || msg.lines?.[0] || {
          index: 0,
          zh: msg.content || '',
          ja: msg.japanese || '',
          emotion: 'neutral',
          act: {},
          audio: structuredClone(result.audio),
        };
        entryEl.dataset.lineIndex = '0';
        assistantLineEntries.set(entryKey(msg.id, 0), entryEl);
      },
    });

    function getTargetLine() {
      if (repairedLine) return repairedLine;
      const chunks = extractLegacyChunks(msg);
      if (chunks.length > 0) {
        return {
          index: 0,
          zh: msg.content || '',
          ja: msg.japanese || '',
          emotion: 'neutral',
          act: {},
          audio: { status: 'ready', chunks },
        };
      }
      return null;
    }

    /** @param {Set<any>} [nextStoredMessages] */
    function refreshAudioState(nextStoredMessages) {
      if (!hasVoice) return;
      if (!repairedLine && Array.isArray(msg.lines) && msg.lines.length > 0) {
        repairedLine = msg.lines[0];
        entryEl.dataset.lineIndex = '0';
        assistantLineEntries.set(entryKey(msg.id, 0), entryEl);
      }
      const targetLine = getTargetLine();
      updateReplayButtonState(replayBtn, targetLine, msg, statusSpan);
      refreshRepairButton(nextStoredMessages);
      const note = regenerationFeedback.get(lineKey);
      if (note) {
        statusSpan.hidden = false;
        statusSpan.textContent = note;
      }
    }

    const legacyReplayKey = `legacy:${msg.id}`;

    refreshAudioState(storedMessages);

    if (hasVoice && (activeReplayKey === legacyReplayKey || activeReplayKey === lineKey)) {
      replayBtn.classList.add('is-playing');
      activeReplayButton = replayBtn;
    }

    replayBtn.onclick = async event => {
      event.stopPropagation();
      if (destroyed || replayBtn.disabled) return;
      const targetLine = getTargetLine();
      if (!targetLine) return;

      const key = audioKey(targetLine);
      const hadRetryNote = loadNotes.delete(key);
      updateReplayButtonState(replayBtn, targetLine, msg, statusSpan);
      if (hadRetryNote) {
        refreshAllAudioStates();
      }
      if (replayBtn.disabled) return;

      stopReplay();
      const thisReplay = replaySequence;
      activeReplayKey = repairedLine ? lineKey : legacyReplayKey;
      activeReplayButton = replayBtn;
      replayBtn.classList.add('is-playing');

      let result;
      try {
        if (deps.audio?.playLine) {
          result = await deps.audio.playLine(targetLine.index, targetLine.audio.chunks, { msgId: msg.id });
        } else {
          result = 'ended';
        }
      } catch {
        result = 'failed';
      }

      if (destroyed) return;
      if (activeRegeneration?.key !== lineKey && (result === 'ended' || result === 'interrupted')) {
        regenerationFeedback.delete(lineKey);
      }

      if (replaySequence === thisReplay) {
        const currentBtn = activeReplayButton || replayBtn;
        currentBtn.classList.remove('is-playing');
        activeReplayButton = null;
        activeReplayKey = null;
        if (result === 'failed') {
          failedAudio.add(key);
          loadNotes.delete(key);
          regenerationFeedback.delete(lineKey);
        } else if (loadRetryText[result]) {
          loadNotes.set(key, loadRetryText[result]);
          regenerationFeedback.delete(lineKey);
        } else if (result === 'blocked') {
          refreshAudioState();
        }
        if (result === 'failed' || loadRetryText[result]) {
          updateReplayButtonState(currentBtn, targetLine, msg, statusSpan);
          refreshAllAudioStates();
        }
      }
    };

    const favKey = makeLineFavoriteKey({
      sessionId: deps.getSession?.()?.id,
      serverId: msg.serverMessageId,
      messageId: msg.id,
      lineIndex: null,
      zh: msg.content,
      ja: msg.japanese,
    });
    const favBtn = createFavoriteButton(favKey);

    header.appendChild(speakerEl);
    rightControls.appendChild(favBtn);
    if (hasVoice) {
      rightControls.appendChild(replayBtn);
      rightControls.appendChild(regenerateBtn);
    }
    header.appendChild(rightControls);

    const textWrap = doc.createElement('div');
    textWrap.className = 'adv-log-text-wrap';

    const legacyLine = { zh: msg.content || '', ja: msg.japanese || '' };
    const { primary, subtitle } = resolveLogTexts(legacyLine, settings);

    const primaryEl = doc.createElement('div');
    primaryEl.className = 'adv-log-primary';
    primaryEl.textContent = primary;
    textWrap.appendChild(primaryEl);

    if (subtitle && settings.advSubtitleLanguage !== 'none') {
      const subtitleEl = doc.createElement('div');
      subtitleEl.className = 'adv-log-subtitle';
      subtitleEl.textContent = subtitle;
      textWrap.appendChild(subtitleEl);
    }

    textWrap.appendChild(statusSpan);

    entryEl.appendChild(header);
    entryEl.appendChild(textWrap);

    entryEl._updateLineAudio = (status, chunks) => {
      if (repairedLine) {
        repairedLine = { ...repairedLine, audio: { status, chunks: chunks || [] } };
      }
      refreshAudioState();
    };
    entryEl._refreshAudioState = refreshAudioState;
    entryEl._search = () => ({ role: 'assistant', text: searchText(msg.content, msg.japanese, speakerEl.textContent),
      voiced: hasVoice && hasPlayableAudio(getTargetLine()?.audio), favorite: favorites.has(favKey) });

    return entryEl;
  }

  function renderUserEntry(msg, settings) {
    const entryEl = doc.createElement('div');
    entryEl.className = 'adv-log-entry is-user';
    entryEl.dataset.msgId = String(msg.id || '');

    const header = doc.createElement('div');
    header.className = 'adv-log-entry-header';

    const speakerEl = doc.createElement('span');
    speakerEl.className = 'adv-log-speaker';
    speakerEl.textContent = settings.advPlayerName || '我';

    header.appendChild(speakerEl);

    const hasRecording = Boolean(msg.recording || msg.dur || msg.voiceKey || msg.audioUrl);
    if (hasRecording) {
      const userReplayKey = `user:${msg.id}`;
      const recBtn = doc.createElement('button');
      recBtn.type = 'button';
      recBtn.className = 'adv-log-user-recording-btn';
      recBtn.textContent = '播放录音';
      recBtn.setAttribute('aria-label', '播放录音');
      if (activeReplayKey === userReplayKey) {
        recBtn.classList.add('is-playing');
        activeReplayButton = recBtn;
      }
      recBtn.onclick = (e) => {
        e.stopPropagation();
        if (destroyed) return;
        stopReplay();
        const sequence = replaySequence;
        activeReplayKey = userReplayKey;
        activeReplayButton = recBtn;
        recBtn.classList.add('is-playing');
        deps.playUserVoice?.(msg, {
          setPlaying: (p) => {
            if (!destroyed && sequence === replaySequence) {
              const currentBtn = activeReplayButton || recBtn;
              currentBtn.classList.toggle('is-playing', Boolean(p));
              if (!p && activeReplayKey === userReplayKey) {
                activeReplayKey = null;
                activeReplayButton = null;
              }
            }
          },
          setProgress: () => {},
        });
      };
      header.appendChild(recBtn);
    }

    const textWrap = doc.createElement('div');
    textWrap.className = 'adv-log-text-wrap';

    const contentEl = doc.createElement('div');
    contentEl.className = 'adv-log-primary';
    contentEl.textContent = msg.content || '';
    textWrap.appendChild(contentEl);

    if (msg.failed) {
      const failEl = doc.createElement('div');
      failEl.className = 'adv-log-failure';
      const failReason = typeof msg.failed === 'string'
        ? msg.failed
        : (msg.failed.error || '发送失败');
      // A stopped turn already says so in full, and no setting would have changed it.
      const stopped = msg.failed?.code === 'cancelled';
      failEl.textContent = stopped ? failReason : `未收到回复：${failReason}`;
      textWrap.appendChild(failEl);
      const addAction = (label, run) => {
        const button = doc.createElement('button'); button.type = 'button';
        button.className = 'adv-error-btn'; button.textContent = label;
        button.onclick = event => { event.stopPropagation(); run(); };
        textWrap.appendChild(button);
      };
      if (deps.controller?.canRetry?.(msg)) addAction('重新发送', () => {
        deps.onClose?.(); deps.controller.retry(msg);
      });
      if (deps.onSettings && !stopped) addAction('去设置', () => {
        deps.onClose?.(); deps.onSettings({ message: failReason, code: msg.failed.code });
      });
    }

    entryEl.appendChild(header);
    entryEl.appendChild(textWrap);
    entryEl._search = () => ({ role: 'user', text: searchText(msg.content, speakerEl.textContent), voiced: false, favorite: false });
    return entryEl;
  }

  function buildEntriesForMessage(msg, settings, storedMessages) {
    if (msg.role === 'user') {
      return [renderUserEntry(msg, settings)];
    }
    if (msg.role === 'assistant') {
      if (Array.isArray(msg.lines) && msg.lines.length > 0) {
        return msg.lines
          .filter((line) => !isHiddenLine(msg, line))
          .map((line) => renderAssistantLineEntry(line, msg, settings, storedMessages));
      }
      return msg.content || msg.japanese ? [renderAssistantLegacyEntry(msg, settings, storedMessages)] : [];
    }
    return [];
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
    if (destroyed) return;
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
    const messageIds = new Set();
    for (const msg of sessionMessages) {
      messageIds.add(msg?.id);
    }
    const messages = [...sessionMessages];
    const live = deps.getLiveMessage?.();
    if (live && !messageIds.has(live.id)) messages.push(live);
    for (const msg of messages) {
      const entries = buildEntriesForMessage(msg, settings, storedMessages);
      for (const entry of entries) {
        registerRenderedEntry(entry);
        appendNode(entry);
      }
    }
    if (fragment) {
      listEl.replaceChildren(fragment);
    } else {
      listEl.replaceChildren(.../** @type {any[]} */ (nodes));
    }
    applyFilter();
    // The list itself stays in place; only a focused entry inside it is gone.
    if (hadFocus && doc.activeElement !== listEl) closeBtn.focus();
  }

  function rendersMessages(messages) {
    return messages === renderedMessages;
  }

  const filtering = () => Boolean(searchQuery) || logFilter !== 'all';
  let filterApplied = false;

  function entryMatches(entry) {
    const info = entry._search?.();
    if (!info) return true;
    if (logFilter !== 'all' && info.role !== 'assistant') return false;
    if (logFilter === 'voiced' && !info.voiced) return false;
    if (logFilter === 'favorites' && !info.favorite) return false;
    return !searchQuery || info.text.includes(searchQuery);
  }

  // Hides the entries the search or filter leaves out and reports how many are left.
  function applyFilter() {
    if (destroyed) return;
    const active = filtering();
    for (const button of filterButtons) button.setAttribute('aria-pressed', String(button.dataset.logFilter === logFilter));
    countEl.hidden = !active;
    if (!active && !filterApplied) return;
    filterApplied = active;
    let total = 0, shown = 0;
    for (const entry of listEl.querySelectorAll('.adv-log-entry')) {
      const visible = !active || entryMatches(entry);
      entry.hidden = !visible;
      total += 1;
      if (visible) shown += 1;
    }
    countEl.textContent = active ? `匹配 ${shown} / ${total}` : '';
    if (active && shown === 0) listEl.appendChild(emptyEl);
    else emptyEl.remove?.();
  }

  function resetFilter() {
    searchQuery = '';
    searchInput.value = '';
    logFilter = 'all';
    applyFilter();
  }

  searchInput.addEventListener?.('input', () => {
    searchQuery = String(searchInput.value || '').trim().toLocaleLowerCase();
    applyFilter();
  });
  for (const button of filterButtons) {
    button.onclick = event => {
      event.stopPropagation();
      logFilter = button.dataset.logFilter;
      applyFilter();
    };
  }

  // Paging action
  moreBtn.onclick = async () => {
    const session = deps.getSession?.();
    if (destroyed || !session || session.loadingOlder || loadingOlder || deps.controller?.busy) return;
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

    if (destroyed || deps.getSession?.() !== session) return;
    if (renderRevision === revBeforeLoad || !rendersMessages(session.messages) || moreBtn.hidden !== !session.hasMoreHistory) {
      renderAll();
    }
    const delta = listEl.scrollHeight - prevScrollHeight;
    listEl.scrollTop = Math.max(0, prevScrollTop + delta);
    if (hadFocus) (moreBtn.hidden ? closeBtn : moreBtn).focus();
  };

  // Close handlers
  function handleClose() {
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
        const session = deps.getSession?.();
        if (event.originId && session && event.originId !== session.id) return;
        renderAll();
        listEl.scrollTop = listEl.scrollHeight;
      })
    );

    disposers.push(
      controller.on('line', (event) => {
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
        const entryEl = renderAssistantLineEntry(event.line, msg, settings);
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
          if (event.originId && event.originId !== deps.getSession?.()?.id) return;
          // Reconcile open entries to reflect stored message snapshot
          const prevScrollHeight = listEl.scrollHeight;
          const prevScrollTop = listEl.scrollTop;
          const wasAtBottom = prevScrollHeight - prevScrollTop - listEl.clientHeight <= 20;
          // The saved reply replaces the streaming one under a new id; keep its replay marked.
          if (activeReplayLiveIndex !== null && event.message?.id != null) {
            activeReplayKey = regenerationKey(event.message.id, activeReplayLiveIndex);
          }
          activeReplayLiveIndex = null;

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

  // Initial render
  renderAll();

  // Mount
  if (container) {
    container.appendChild(overlayEl);
  }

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
      if (destroyed) return;
      destroyed = true;
      cancelRegeneration();
      stopReplay();
      assistantLineEntries.clear();
      legacyEntries.clear();
      for (const off of disposers.splice(0)) off();
      overlayEl.remove();
    },
  };
}
