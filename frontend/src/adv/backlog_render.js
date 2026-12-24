// @ts-check
/**
 * backlog_render.js - Pure text-resolution, entry filtering, audio state,
 * and DOM entry rendering helpers for the ADV LOG (backlog) overlay.
 */

import { speakerOf } from './guest_visit.js';
import { makeLineFavoriteKey } from './line_favorites.js';
import { createLineEditButton } from './line_edit.js';
import { showStoredPicture } from './picture_pick.js';
import { createRedoWishButton } from './redo_wish.js';

export const SEVEN_DAYS_MS = 7 * 24 * 60 * 60 * 1000;
// A double-click's second hit lands on the button that just became「取消生成」.
export const REGENERATE_CANCEL_GRACE_MS = 500;

export const LOAD_RETRY_TEXT = {
  timeout: '音频加载超时，请稍后在「对话记录」里再点「语音」重试。',
  network: '音频加载失败，请稍后在「对话记录」里再点「语音」重试。',
};

/** @param {Array<unknown>} parts */
export const searchText = (...parts) => parts.map(part => String(part ?? '')).join('\n').toLocaleLowerCase();

/** @param {any} audio */
export const hasPlayableAudio = audio => Array.isArray(audio?.chunks) && audio.chunks.length > 0
  && (audio.status === 'ready' || audio.status === 'failed');

/** @param {any} line */
export const audioKey = line => JSON.stringify(line?.audio?.chunks || []);

/** @param {any} messageId @param {any} lineIndex */
export const regenerationKey = (messageId, lineIndex) => `${messageId}:${lineIndex}`;

/** @param {any} messageId @param {any} lineIndex */
export const entryKey = (messageId, lineIndex) => `${String(messageId ?? '')}:${String(lineIndex)}`;

/**
 * Resolves primary and optional subtitle text for a LOG entry according to language settings.
 * @param {any} lineOrMsg
 * @param {any} [settings]
 */
export function resolveLogTexts(lineOrMsg, settings = {}) {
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

/**
 * Extracts audio chunks from legacy assistant message formats.
 * @param {any} msg
 */
export function extractLegacyChunks(msg) {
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

/**
 * Checks whether a rendered local LOG entry matches the active filter & search query.
 * @param {any} entry
 * @param {'all' | 'assistant' | 'voiced' | 'favorites' | 'diary' | 'saves' | 'album'} logFilter
 * @param {string} searchQuery
 */
export function entryMatches(entry, logFilter, searchQuery) {
  const info = entry._search?.();
  if (!info) return true;
  if (logFilter !== 'all' && info.role !== 'assistant') return false;
  if (logFilter === 'voiced' && !info.voiced) return false;
  if (logFilter === 'favorites' && !info.favorite) return false;
  return !searchQuery || info.text.includes(searchQuery);
}

/**
 * Updates replay button disabled/label state and inline audio status text.
 * @param {any} btn
 * @param {any} line
 * @param {any} msg
 * @param {any} statusSpan
 * @param {any} ctx
 */
export function updateReplayButtonState(btn, line, msg, statusSpan, ctx) {
  const chunks = line?.audio?.chunks || [];
  const status = line?.audio?.status;
  const hasPlayableChunks = Array.isArray(chunks) && chunks.length > 0 && (status === 'ready' || status === 'failed');
  const voiceOn = ctx.isVoiceEnabled();
  const now = ctx.getNow();
  const msgTs = line?.audio?.generated_at ?? msg?.ts ?? now;
  const isExpired = (now - msgTs) > SEVEN_DAYS_MS;

  let unavailable = false;
  let retryText = '';
  if (line && (ctx.failedAudio.size > 0 || ctx.loadNotes.size > 0)) {
    const key = audioKey(line);
    unavailable = ctx.failedAudio.has(key);
    if (!unavailable && ctx.loadNotes.size > 0) {
      retryText = ctx.loadNotes.get(key) || '';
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

/**
 * Binds per-line audio regeneration / cancel button behavior.
 * @param {any} opts
 * @param {any} ctx
 */
export function bindRegenerateControl({
  msg,
  lineIndex,
  getText,
  getStatus,
  replayBtn,
  regenerateBtn,
  refreshAudioState,
  onSuccess,
}, ctx) {
  const { deps, state, regenerationFeedback } = ctx;
  const lineKey = regenerationKey(msg.id, lineIndex);
  const line = Array.isArray(msg.lines) ? msg.lines.find((/** @type {any} */ item) => item.index === lineIndex) : null;

  /** @param {Set<any>} [storedMessages] */
  function refreshRepairButton(storedMessages) {
    const generating = state.activeRegeneration?.key === lineKey;
    const isExplicitEmpty = Array.isArray(msg.lines) && msg.lines.length === 0;
    const status = getStatus();
    const voice = deps.getRecoveryVoice?.(line);
    // A guest who is gone or has no voice cannot be given one here.
    const textOnlyChar = line?.act?.by ? !voice : Boolean(deps.getCharacter?.()?.textOnly);
    const needsRepair = !textOnlyChar && !isExplicitEmpty && status !== 'pending'
      && (replayBtn.disabled || status === 'failed') && ctx.isVoiceEnabled();
    // The engine reads each take differently, so a line that came out badly can simply be read again.
    const canRetake = !needsRepair && !textOnlyChar && !isExplicitEmpty && Boolean(voice)
      && status === 'ready' && !replayBtn.disabled;
    regenerateBtn.hidden = !deps.regenerateLineAudio || (!generating && !needsRepair && !canRetake);
    // 「取消生成」 stays where it was pressed, and in sight after a redraw.
    if (!generating || !regenerateBtn.parentNode) regenerateBtn._place?.(canRetake && !generating);
    regenerateBtn.textContent = generating ? '取消生成' : canRetake ? '重念' : voice ? '用当前音色重新生成' : '选择音色';
    regenerateBtn.title = generating ? '取消本次语音生成' : canRetake ? `让「${voice.name}」把这一句重新念一遍，换掉现在的语音`
      : voice ? `使用「${voice.name}」重新生成这一句` : '先为当前会话选择音色';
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
    if (state.destroyed) return;
    if (state.activeRegeneration?.key === lineKey) {
      if (ctx.getNow() - state.activeRegeneration.startedAt < REGENERATE_CANCEL_GRACE_MS) return;
      ctx.cancelRegeneration({ feedback: '已取消本次生成，原音频已保留。' });
      return;
    }
    refreshRepairButton();
    if (regenerateBtn.disabled || regenerateBtn.hidden) return;
    if (!deps.getRecoveryVoice?.(line)) { deps.onChooseVoice?.(); return; }
    const retake = !replayBtn.disabled && getStatus() === 'ready';
    let playNow = false;
    ctx.cancelRegeneration();
    const controller = new AbortController();
    const pending = { key: lineKey, controller, startedAt: ctx.getNow() };
    state.activeRegeneration = pending;
    regenerationFeedback.set(lineKey, '正在生成这句语音…');
    refreshAudioState();
    let feedback = '';
    try {
      const result = await deps.regenerateLineAudio({ messageId: msg.id, lineIndex, signal: controller.signal });
      if (state.destroyed || controller.signal.aborted || state.activeRegeneration !== pending) return;
      onSuccess(result);
      playNow = retake;
      feedback = result.remoteUpdated
        ? (result.saved === false
          ? '这一句已在另一网页修好；本地缓存未更新'
          : '这一句已在另一网页修好，已更新')
        : result.persisted === true && result.saved === false
        ? '语音已生成；浏览器记录未更新，点语音播放。'
        : result.saved === false ? '语音已生成，但保存失败。请到「设置中心 → 备份与更新」导出聊天备份。'
        : retake ? '已换成重念的语音'
        : result.persisted === false ? '语音已生成，修复记录保存在本浏览器；点语音播放。' : '语音已生成，点语音播放。';
    } catch (error) {
      if (state.destroyed || controller.signal.aborted || state.activeRegeneration !== pending || error.name === 'AbortError') return;
      feedback = /[\u3400-\u9fff]/.test(error.message || '') ? error.message : '这句语音未能生成，原音频已保留，请检查语音服务后再试。';
    } finally {
      if (state.activeRegeneration === pending) {
        state.activeRegeneration = null;
        if (feedback) regenerationFeedback.set(lineKey, feedback);
        else regenerationFeedback.delete(lineKey);
        ctx.refreshAllAudioStates();
        // They asked for another take to hear it. A reply that began meanwhile keeps the speaker.
        if (playNow && !replayBtn.disabled && !deps.controller?.busy) replayBtn.click();
      }
    }
  };

  return { lineKey, refreshRepairButton };
}

/**
 * Puts a line's buttons beside its speaker: `main` in sight, the ones seldom needed behind 「更多」.
 * @param {any} container
 * @param {any} regenerateBtn in sight when the line needs a voice, behind 「更多」 when it is just 「重念」
 * @param {{ main: any[], extra: any[], doc: any }} buttons
 */
function arrangeControls(container, regenerateBtn, { main, extra, doc }) {
  const group = doc.createElement('span');
  const toggle = doc.createElement('button');
  toggle.type = 'button';
  toggle.className = 'adv-log-line-more';
  let open = false;
  const sync = () => {
    const several = group.children.length > 1;
    toggle.hidden = !several;
    group.hidden = several && !open;
    group.style.display = group.hidden ? 'none' : 'contents';
    toggle.textContent = open ? '收起' : '更多';
    toggle.setAttribute('aria-expanded', String(open));
  };
  toggle.onclick = (/** @type {Event} */ event) => { event.stopPropagation(); open = !open; sync(); };
  main.forEach(button => button && container.appendChild(button));
  extra.forEach(button => button && group.appendChild(button));
  container.append(group, toggle);
  /** @param {boolean} aside */
  regenerateBtn._place = aside => {
    if (aside) group.appendChild(regenerateBtn); else container.insertBefore(regenerateBtn, group);
    sync();
  };
  sync();
}

/**
 * Creates a line favorite star toggle button.
 * @param {string} favKey
 * @param {any} ctx
 */
export function createFavoriteButton(favKey, ctx) {
  const { doc, favorites, state } = ctx;
  /** @type {any} */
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
  favBtn._sync = syncFav;
  favBtn.onclick = (e) => {
    e.stopPropagation();
    if (state.destroyed) return;
    favorites.toggle(favKey);
    syncFav();
    if (ctx.getLogFilter() === 'favorites') ctx.applyFilter();
  };
  return favBtn;
}

/** @param {any} msg @returns {number | null} */
export function extractPersistedMessageId(msg) {
  if (!msg || msg.failed) return null;
  if (Number.isSafeInteger(msg.serverMessageId) && msg.serverMessageId > 0) return msg.serverMessageId;
  const match = typeof msg.id === 'string' ? /^m_(\d+)$/.exec(msg.id) : null;
  if (match) {
    const id = Number(match[1]);
    if (Number.isSafeInteger(id) && id > 0) return id;
  }
  return null;
}

/**
 * 「换个回答」 on the last reply: asks the same question again and replaces this reply.
 * @param {any} msg
 * @param {any} ctx
 */
function createRedoButton(msg, { doc, deps, state }) {
  if (!deps.controller?.canRedo?.(msg)) return null;
  const button = doc.createElement('button');
  button.type = 'button';
  button.className = 'adv-log-fork';
  button.textContent = '换个回答';
  button.title = '让角色重新回答这一句，新回答会替换现在这条';
  button.onclick = (/** @type {Event} */ event) => {
    event.stopPropagation();
    if (!state.destroyed && deps.controller.redo(msg)) deps.onClose?.();
  };
  return button;
}

/**
 * 「换回上一个」 on a reply that replaced another one. The stage then shows the reply that came back.
 * @param {any} msg
 * @param {any} ctx
 */
function createSwapButton(msg, { doc, deps, state }) {
  if (!deps.controller?.canSwap?.(msg)) return null;
  const button = doc.createElement('button');
  button.type = 'button';
  button.className = 'adv-log-fork';
  button.textContent = '换回上一个';
  button.title = '还是原来那条好：换回被替换掉的回答，之后也能再换回来';
  button.onclick = async (/** @type {Event} */ event) => {
    event.stopPropagation();
    if (state.destroyed || button.disabled) return;
    button.disabled = true;
    const sessionId = deps.getSession?.()?.id;
    const restored = await deps.controller.swap(msg);
    button.disabled = false;
    if (!restored || deps.getSession?.()?.id !== sessionId) return;
    if (!state.destroyed) deps.onClose?.();
    deps.onJumpSession?.(sessionId);
  };
  return button;
}

/**
 * 「改这句」 on the player's last message: opens it for editing in place, then sends it again.
 * @param {any} msg
 * @param {HTMLElement} contentEl
 * @param {any} ctx
 */
function createEditButton(msg, contentEl, { doc, deps, state }) {
  const { controller } = deps;
  if (!controller?.canEdit?.(msg)) return null;
  const makeButton = (/** @type {string} */ label, /** @type {string} */ className, /** @type {() => void} */ run) => {
    const button = doc.createElement('button');
    button.type = 'button';
    button.className = className;
    button.textContent = label;
    button.onclick = (/** @type {Event} */ event) => { event.stopPropagation(); if (!state.destroyed) run(); };
    return button;
  };
  const editor = doc.createElement('div');
  editor.className = 'adv-log-edit';
  const input = doc.createElement('textarea');
  input.className = 'adv-player-textarea';
  input.rows = 3;
  input.maxLength = 4000;
  input.setAttribute('aria-label', '修改这句话');
  const close = () => {
    editor.remove();
    contentEl.hidden = false;
    editBtn.hidden = false;
    editBtn.focus?.();
  };
  const submit = () => { if (controller.edit(msg, input.value)) deps.onClose?.(); };
  input.onkeydown = (/** @type {KeyboardEvent} */ event) => {
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      close();
    } else if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      event.stopPropagation();
      submit();
    }
  };
  editor.append(input, makeButton('重新发出', 'adv-error-btn', submit), makeButton('取消', 'adv-error-btn', close));
  const editBtn = makeButton('改这句', 'adv-log-edit-btn', () => {
    input.value = controller.editText?.(msg) ?? msg.content;
    contentEl.hidden = true;
    contentEl.parentNode?.insertBefore(editor, contentEl);
    editBtn.hidden = true;
    input.focus?.();
  });
  editBtn.title = '改掉这句话重新发出，角色会重新回答';
  return editBtn;
}

/**
 * 「收回」 on the player's last message: a second click removes it and its reply for good.
 * @param {any} msg
 * @param {any} ctx
 */
function createTakeBackButton(msg, { doc, deps, state }) {
  if (!deps.controller?.canTakeBack?.(msg)) return null;
  const button = doc.createElement('button');
  button.type = 'button';
  button.className = 'adv-log-edit-btn';
  button.textContent = '收回';
  button.title = '删掉这句话和对方的回答，当作没说过';
  let sure = false;
  button.onblur = () => { sure = false; button.textContent = '收回'; };
  button.onclick = async (/** @type {Event} */ event) => {
    event.stopPropagation();
    if (state.destroyed || button.disabled) return;
    if (!sure) { sure = true; button.textContent = '确定收回？'; return; }
    button.disabled = true;
    const sessionId = deps.getSession?.()?.id;
    const taken = await deps.controller.takeBack(msg);
    button.disabled = false;
    if (!taken || deps.getSession?.()?.id !== sessionId) return;
    if (!state.destroyed) deps.onClose?.();
    deps.onTakenBack?.(msg);
  };
  return button;
}

/**
 * 「重温」 where an exchange begins: acts the chat out again from there, on a stage of its own.
 * @param {any} msg
 * @param {any} ctx
 */
function createRecallButton(msg, { doc, deps, state, isHiddenLine }) {
  if (!deps.onRecall) return null;
  /** @returns {any[]} */
  const stored = () => deps.getSession?.()?.messages || [];
  const at = stored().indexOf(msg);
  const answered = msg.role === 'user' ? !msg.failed && stored()[at + 1]?.role === 'assistant' : stored()[at - 1]?.role !== 'user';
  if (at < 0 || !answered) return null;
  const button = doc.createElement('button');
  button.type = 'button';
  button.className = 'adv-log-fork';
  button.textContent = '重温';
  button.title = '从这里开始，把后面的对话在画面上重演一遍';
  button.setAttribute('aria-label', '从这里开始重温');
  button.onclick = (/** @type {Event} */ event) => {
    event.stopPropagation();
    const from = stored().indexOf(msg);
    if (state.destroyed || from < 0) return;
    // Lines the player has not reached yet stay unseen here too.
    const messages = stored().flatMap(item => {
      if (!Array.isArray(item.lines) || !item.lines.length) return [item];
      const lines = item.lines.filter((/** @type {any} */ line) => !isHiddenLine(item, line));
      return lines.length ? [{ ...item, lines }] : [];
    });
    deps.onRecall({ messages, from, trigger: button });
  };
  return button;
}

/**
 * Creates a compact "branch from here" button for a persisted LOG entry.
 * @param {any} msg
 * @param {any} ctx
 */
export function createForkButton(msg, ctx) {
  const { doc, deps, state } = ctx;
  const messageId = extractPersistedMessageId(msg);
  if (!deps.onForkFromMessage || !messageId) return null;
  const forkBtn = doc.createElement('button');
  forkBtn.type = 'button';
  forkBtn.className = 'adv-log-fork';
  forkBtn.textContent = '分支';
  forkBtn.title = '从此处创建分支会话';
  forkBtn.setAttribute('aria-label', '从此处创建分支会话');
  forkBtn.onclick = (e) => {
    e.stopPropagation();
    if (state.destroyed || forkBtn.disabled) return;
    const sessionId = deps.getSession?.()?.id;
    if (!sessionId) return;
    forkBtn.disabled = true;
    deps.onClose?.();
    Promise.resolve(deps.onForkFromMessage({ sessionId, messageId, msg }))
      .catch(() => {})
      .finally(() => { forkBtn.disabled = false; });
  };
  return forkBtn;
}

/**
 * Renders a structured assistant line entry.
 * @param {any} line
 * @param {any} msg
 * @param {any} settings
 * @param {Set<any> | undefined} storedMessages
 * @param {any} ctx
 */
export function renderAssistantLineEntry(line, msg, settings, storedMessages, ctx) {
  const { doc, deps, state, favorites, failedAudio, loadNotes, regenerationFeedback } = ctx;
  const aside = Boolean(line.act?.aside);
  const entryEl = doc.createElement('div');
  entryEl.className = 'adv-log-entry is-assistant';
  entryEl.dataset.lineIndex = String(line.index);
  entryEl.dataset.msgId = String(msg.id || '');

  const header = doc.createElement('div');
  header.className = 'adv-log-entry-header';

  const speakerEl = doc.createElement('span');
  speakerEl.className = 'adv-log-speaker';
  speakerEl.textContent = speakerOf(line, deps.getCharacter?.()?.name || '角色');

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
  if (aside) speakerEl.textContent = '旁白';
  const hasVoice = !msg.noVoice && !line.noVoice && !aside;

  /** @param {Set<any>} [nextStoredMessages] */
  function refreshAudioState(nextStoredMessages) {
    if (!hasVoice) return;
    updateReplayButtonState(replayBtn, line, msg, statusSpan, ctx);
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
  }, ctx);

  refreshAudioState(storedMessages);

  if (hasVoice && (state.activeReplayKey === lineKey || (line.index === 0 && state.activeReplayKey === `legacy:${msg.id}`))) {
    state.activeReplayKey = lineKey;
    replayBtn.classList.add('is-playing');
    state.activeReplayButton = replayBtn;
  }

  replayBtn.onclick = async (e) => {
    e.stopPropagation();
    if (state.destroyed) return;
    const key = audioKey(line);
    const hadRetryNote = loadNotes.delete(key);
    updateReplayButtonState(replayBtn, line, msg, statusSpan, ctx);
    if (hadRetryNote) {
      ctx.refreshAllAudioStates();
    }
    if (replayBtn.disabled) return;
    ctx.stopReplay();
    const thisReplay = state.replaySequence;
    state.activeReplayKey = lineKey;
    state.activeReplayButton = replayBtn;
    state.activeReplayLiveIndex = msg === deps.getLiveMessage?.() ? line.index : null;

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

    if (state.destroyed) return;
    if (state.activeRegeneration?.key !== lineKey && (result === 'ended' || result === 'interrupted')) {
      regenerationFeedback.delete(lineKey);
    }

    if (state.replaySequence === thisReplay) {
      const currentBtn = state.activeReplayButton || replayBtn;
      currentBtn.classList.remove('is-playing');
      state.activeReplayButton = null;
      state.activeReplayKey = null;
      state.activeReplayLiveIndex = null;
      if (result === 'failed') {
        failedAudio.add(key);
        loadNotes.delete(key);
        regenerationFeedback.delete(lineKey);
      } else if (LOAD_RETRY_TEXT[result]) {
        loadNotes.set(key, LOAD_RETRY_TEXT[result]);
        regenerationFeedback.delete(lineKey);
      } else if (result === 'blocked') {
        refreshAudioState();
      }
      if (result === 'failed' || LOAD_RETRY_TEXT[result]) {
        updateReplayButtonState(currentBtn, line, msg, statusSpan, ctx);
        ctx.refreshAllAudioStates();
      }
    }
  };

  const favKey = makeLineFavoriteKey({
    sessionId: deps.getSession?.()?.id,
    serverId: extractPersistedMessageId(msg),
    messageId: msg.id,
    lineIndex: line.index,
    zh: line.zh,
    ja: line.ja,
  });
  const favBtn = createFavoriteButton(favKey, ctx);
  const isLastLine = !Array.isArray(msg.lines) || msg.lines[msg.lines.length - 1] === line;
  const forkBtn = isLastLine ? createForkButton(msg, ctx) : null;
  const redoBtn = isLastLine ? createRedoButton(msg, ctx) : null;
  const swapBtn = isLastLine ? createSwapButton(msg, ctx) : null;
  const recallBtn = !Array.isArray(msg.lines) || msg.lines[0] === line ? createRecallButton(msg, ctx) : null;

  const textWrap = doc.createElement('div');
  textWrap.className = 'adv-log-text-wrap';

  const wishBtn = isLastLine ? createRedoWishButton(msg, textWrap, ctx) : null;

  const { primary, subtitle } = resolveLogTexts(line, settings);
  const primaryEl = doc.createElement('div');
  const editBtn = createLineEditButton(msg, line, primaryEl, ctx);

  header.appendChild(speakerEl);
  arrangeControls(rightControls, regenerateBtn, {
    doc, main: [aside ? null : favBtn, hasVoice ? replayBtn : null, redoBtn, swapBtn], extra: [editBtn, wishBtn, forkBtn, recallBtn],
  });
  if (hasVoice) refreshRepairButton(storedMessages);
  header.appendChild(rightControls);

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

/**
 * Renders a legacy (non-structured) assistant message entry.
 * @param {any} msg
 * @param {any} settings
 * @param {Set<any> | undefined} storedMessages
 * @param {any} ctx
 */
export function renderAssistantLegacyEntry(msg, settings, storedMessages, ctx) {
  const { doc, deps, state, favorites, failedAudio, loadNotes, regenerationFeedback, assistantLineEntries } = ctx;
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
  }, ctx);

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
    updateReplayButtonState(replayBtn, targetLine, msg, statusSpan, ctx);
    refreshRepairButton(nextStoredMessages);
    const note = regenerationFeedback.get(lineKey);
    if (note) {
      statusSpan.hidden = false;
      statusSpan.textContent = note;
    }
  }

  const legacyReplayKey = `legacy:${msg.id}`;
  refreshAudioState(storedMessages);

  if (hasVoice && (state.activeReplayKey === legacyReplayKey || state.activeReplayKey === lineKey)) {
    replayBtn.classList.add('is-playing');
    state.activeReplayButton = replayBtn;
  }

  replayBtn.onclick = async event => {
    event.stopPropagation();
    if (state.destroyed || replayBtn.disabled) return;
    const targetLine = getTargetLine();
    if (!targetLine) return;

    const key = audioKey(targetLine);
    const hadRetryNote = loadNotes.delete(key);
    updateReplayButtonState(replayBtn, targetLine, msg, statusSpan, ctx);
    if (hadRetryNote) {
      ctx.refreshAllAudioStates();
    }
    if (replayBtn.disabled) return;

    ctx.stopReplay();
    const thisReplay = state.replaySequence;
    state.activeReplayKey = repairedLine ? lineKey : legacyReplayKey;
    state.activeReplayButton = replayBtn;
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

    if (state.destroyed) return;
    if (state.activeRegeneration?.key !== lineKey && (result === 'ended' || result === 'interrupted')) {
      regenerationFeedback.delete(lineKey);
    }

    if (state.replaySequence === thisReplay) {
      const currentBtn = state.activeReplayButton || replayBtn;
      currentBtn.classList.remove('is-playing');
      state.activeReplayButton = null;
      state.activeReplayKey = null;
      if (result === 'failed') {
        failedAudio.add(key);
        loadNotes.delete(key);
        regenerationFeedback.delete(lineKey);
      } else if (LOAD_RETRY_TEXT[result]) {
        loadNotes.set(key, LOAD_RETRY_TEXT[result]);
        regenerationFeedback.delete(lineKey);
      } else if (result === 'blocked') {
        refreshAudioState();
      }
      if (result === 'failed' || LOAD_RETRY_TEXT[result]) {
        updateReplayButtonState(currentBtn, targetLine, msg, statusSpan, ctx);
        ctx.refreshAllAudioStates();
      }
    }
  };

  const favKey = makeLineFavoriteKey({
    sessionId: deps.getSession?.()?.id,
    serverId: extractPersistedMessageId(msg),
    messageId: msg.id,
    lineIndex: null,
    zh: msg.content,
    ja: msg.japanese,
  });
  const favBtn = createFavoriteButton(favKey, ctx);
  const forkBtn = createForkButton(msg, ctx);
  const redoBtn = createRedoButton(msg, ctx);
  const swapBtn = createSwapButton(msg, ctx);
  const recallBtn = createRecallButton(msg, ctx);

  const textWrap = doc.createElement('div');
  textWrap.className = 'adv-log-text-wrap';

  const wishBtn = createRedoWishButton(msg, textWrap, ctx);

  header.appendChild(speakerEl);
  arrangeControls(rightControls, regenerateBtn, {
    doc, main: [favBtn, hasVoice ? replayBtn : null, redoBtn, swapBtn], extra: [wishBtn, forkBtn, recallBtn],
  });
  if (hasVoice) {
    refreshRepairButton(storedMessages);
  }
  header.appendChild(rightControls);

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

/**
 * Renders a user message entry (with optional recording playback & failure actions).
 * @param {any} msg
 * @param {any} settings
 * @param {any} ctx
 */
export function renderUserEntry(msg, settings, ctx) {
  const { doc, deps, state } = ctx;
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
    if (state.activeReplayKey === userReplayKey) {
      recBtn.classList.add('is-playing');
      state.activeReplayButton = recBtn;
    }
    recBtn.onclick = (e) => {
      e.stopPropagation();
      if (state.destroyed) return;
      ctx.stopReplay();
      const sequence = state.replaySequence;
      state.activeReplayKey = userReplayKey;
      state.activeReplayButton = recBtn;
      recBtn.classList.add('is-playing');
      deps.playUserVoice?.(msg, {
        setPlaying: (p) => {
          if (!state.destroyed && sequence === state.replaySequence) {
            const currentBtn = state.activeReplayButton || recBtn;
            currentBtn.classList.toggle('is-playing', Boolean(p));
            if (!p && state.activeReplayKey === userReplayKey) {
              state.activeReplayKey = null;
              state.activeReplayButton = null;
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
  if (msg.picture) {
    const link = doc.createElement('a');
    link.target = '_blank';
    const image = doc.createElement('img');
    image.alt = '发出去的照片';
    image.loading = 'lazy';
    image.style.cssText = 'display:block;height:120px;max-width:100%;margin-top:8px;border-radius:8px';
    showStoredPicture(image, msg.picture, { link, onGone: () => link.remove() });
    link.appendChild(image);
    textWrap.appendChild(link);
  }
  const buttons = [createEditButton(msg, contentEl, ctx), createTakeBackButton(msg, ctx), createRecallButton(msg, ctx)].filter(Boolean);
  if (buttons.length) {
    const controls = doc.createElement('div');
    controls.className = 'adv-log-entry-controls';
    controls.append(...buttons);
    header.appendChild(controls);
  }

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

/**
 * Builds all rendered LOG entries for a single message.
 * @param {any} msg
 * @param {any} settings
 * @param {Set<any>} storedMessages
 * @param {any} ctx
 */
export function buildEntriesForMessage(msg, settings, storedMessages, ctx) {
  if (msg.role === 'user') {
    return [renderUserEntry(msg, settings, ctx)];
  }
  if (msg.role === 'assistant') {
    if (Array.isArray(msg.lines) && msg.lines.length > 0) {
      return msg.lines
        .filter((line) => !ctx.isHiddenLine(msg, line))
        .map((line) => renderAssistantLineEntry(line, msg, settings, storedMessages, ctx));
    }
    return msg.content || msg.japanese ? [renderAssistantLegacyEntry(msg, settings, storedMessages, ctx)] : [];
  }
  return [];
}
