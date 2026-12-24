// @ts-check
/**
 * 会话逻辑不依赖 DOM；ADV 舞台订阅控制器事件。
 *
 * 控制器事件 (Controller Events):
 * - turnstart: ({ userMessage, assistantMessage, originId, retryOf })
 * - text: ({ delta, text })
 * - line: ({ messageId, line }) — 新单句台词到达，line 为 { index, zh, ja, emotion, act, audio: { status, chunks } }
 * - line_audio: ({ messageId, line, status, chunks }) — 某句台词的音频结果权威状态与切片
 * - audio_chunk: (chunk) — 逐句音频切片事件
 * - done: ({ message, error, kind, originId, failedInline, meta })
 * - cancelled: ({ message, error, kind, originId, failedInline, meta })
 * - error: ({ message, error, kind, originId, failedInline, meta, withdrawnText })
 */
import { streamChat } from './ai.js';
import { normalizeLines } from './session_data.js';
import { fetchSessionHistoryPage } from './session_api.js';
import { extractServerId } from './session_sync.js';
import { storageChangedByAnotherPage } from './store.js';

// A whole-reply response has no server-side line identity. Expose one line to
// the live presenter without adding synthetic lines to persisted history.
function wholeReplyLine(message, meta) {
  const chunks = message.audioUrls.map((url, index) => ({
    ...message.audioChunks[index], index, audio_url: url,
  }));
  return {
    index: 0, zh: message.content, ja: message.japanese,
    emotion: typeof meta.emotion === 'string' ? meta.emotion : '', act: {},
    audio: { status: meta.audioError ? 'failed' : chunks.length ? 'ready' : 'skipped', chunks },
  };
}

/**
 * Only tell the server to reuse its trailing unanswered user row when the
 * latest assistant reply before this retry is not an unpersisted local reply
 * to the same prompt (otherwise the server's trailing row belongs to that
 * earlier reply, not to this failed new question).
 * @param {any[]} messages
 * @param {Record<string, any> | null} target
 * @param {string} prompt
 */
function canReuseServerQuestion(messages, target, prompt) {
  if (!target) return false;
  const targetIdx = messages.lastIndexOf(target);
  const start = (targetIdx === -1 ? messages.length : targetIdx) - 1;
  for (let i = start; i >= 0; i--) {
    const msg = messages[i];
    if (!msg || msg.role !== 'assistant') continue;
    if (Number.isSafeInteger(msg.serverMessageId) && msg.serverMessageId > 0) return true;
    if (Number.isSafeInteger(msg.serverUserMessageId) && msg.serverUserMessageId > 0) {
      for (let j = i - 1; j >= 0; j--) {
        if (messages[j]?.role === 'user') {
          return String(messages[j].content || '').trim() !== prompt;
        }
      }
      return false;
    }
    if (typeof msg.id === 'string' && /^m_[1-9]\d*$/.test(msg.id)) return true;
  }
  return true;
}

const PREPARE_INTERVAL_MS = 20000;

export function createConversation({
  state, getActive, getSession, addMessage, uid, saveState, persistSession,
  isSessionDeleting, audioStore, putCachedAudioBlob, fetchAndCacheAudio,
  audioPlayer, getCurrentVoice, stopCurrentVoice,
  clearMicTimers, takePendingVoice, deferMicSend, beforeSend, onBlocked,
  fetch: fetchRequest = (...args) => /** @type {any} */ (globalThis.fetch)(...args),
  fetchHistory = fetchSessionHistoryPage,
}) {
  const listeners = new Map();
  /** The reply that the last one replaced, by the last one's server id, for 「换回上一个」. */
  const replacedReplies = new Map();
  let swapping = false;
  /** Edits that got no reply, by the message they were for, so the words are not lost. */
  const unsentEdits = new WeakMap();
  let busy = false;
  /** @type {(() => void) | null} */
  let cancelStream = null;
  /** @type {Record<string, any> | null} */
  let turn = null;
  const emit = (type, event) => {
    for (const fn of [...(listeners.get(type) || [])]) {
      try {
        fn(event);
      } catch (error) {
        console.error('[conversation] event listener failed:', type, error);
      }
    }
  };
  const on = (type, fn) => {
    if (!listeners.has(type)) listeners.set(type, new Set());
    listeners.get(type).add(fn);
    return () => listeners.get(type)?.delete(fn);
  };
  const busyReason = () => {
    if (busy) return 'replying';
    const session = getActive();
    if (session?.loadingOlder) return 'loading_older';
    if (session && isSessionDeleting(session.id)) return 'deleting';
    return null;
  };
  const isBusy = () => busyReason() !== null;
  const isVoiceTailInterruptible = () => {
    if (!busy || !turn || turn.settled || !turn.textComplete) return false;
    const session = getActive();
    if (!session) return false;
    if (session.loadingOlder || isSessionDeleting(session.id)) return false;
    return true;
  };
  const canSend = () => {
    const session = getActive();
    if (!session || session.loadingOlder || isSessionDeleting(session.id)) return false;
    return !busy || isVoiceTailInterruptible();
  };
  // Warm the cache one clip at a time, in line order, so a warm-up does not take
  // bandwidth from the line on stage and its deadline starts only when it runs.
  // The stage loads its own clip directly and shares a download already running.
  /** @type {{ url: string, line: number, turn: Record<string, any> | null }[]} */
  const warmQueue = [];
  let warming = false;
  /** @type {AbortController | null} */
  let warmAbort = null;
  const clearWarmQueue = () => {
    warmQueue.length = 0;
    const active = warmAbort;
    warmAbort = null;
    warming = false;
    active?.abort();
  };
  const warmNext = () => {
    while (!warming && warmQueue.length) {
      const next = /** @type {typeof warmQueue[number]} */ (warmQueue.shift());
      if (next.turn !== turn) continue;
      warming = true;
      const controller = new AbortController();
      warmAbort = controller;
      Promise.resolve(fetchAndCacheAudio(next.url, { signal: controller.signal })).catch(() => {}).finally(() => {
        if (warmAbort !== controller) return;
        warmAbort = null;
        warming = false;
        warmNext();
      });
    }
  };
  /** @param {string} url @param {unknown} line */
  const warmAudio = (url, line) => {
    const order = typeof line === 'number' ? line : Infinity;
    const at = warmQueue.findIndex(item => item.line > order);
    warmQueue.splice(at < 0 ? warmQueue.length : at, 0, { url, line: order, turn });
    warmNext();
  };

  /**
   * @param {string} [rawText]
   * @param {any} [voiceMeta]
   * @param {{ retryOf?: Record<string, any> | null, redoOf?: Record<string, any> | null, editOf?: Record<string, any> | null, redoWish?: string, picture?: string }} [options]
   */
  function send(rawText = '', voiceMeta, { retryOf = null, redoOf = null, editOf = null, redoWish = '', picture = '' } = {}) {
    const text = rawText.trim();
    const interruptingTail = isVoiceTailInterruptible();
    // An empty or busy send must not drop a recording already claimed by the previous message.
    // During active LLM generation busy ignores extra sends; once only tail voice remains,
    // sending cleanly interrupts the tail and starts the next turn.
    if (!text || (busy && !interruptingTail)) return false;
    const session = getActive();
    if (!session) { clearMicTimers?.(); return false; }
    if (session.loadingOlder) {
      clearMicTimers?.();
      onBlocked?.('正在加载更早的聊天记录，完成后即可发送。');
      return false;
    }
    if (isSessionDeleting(session.id)) {
      clearMicTimers?.();
      onBlocked?.('正在删除这个对话，请稍候或切换到其他对话。');
      return false;
    }
    if (text.length > 4000) {
      clearMicTimers?.();
      onBlocked?.('单次发送内容不能超过 4000 字，请删减后再发送。');
      return false;
    }
    /** @type {((meta: { url: string, dur: number, blob: Blob }) => void) | null} */
    let deliverLateVoice = null;
    if (!retryOf && voiceMeta === undefined && deferMicSend?.()) return false;
    if (audioPlayer.isPlaying || getCurrentVoice()) {
      stopCurrentVoice();
      if (audioPlayer.isPlaying) audioPlayer.stopLine?.({ fadeMs: 0 });
    }
    let interruptVoiceTailForSession = false;
    if (interruptingTail) {
      interruptVoiceTailForSession = turn?.originId === session.id;
      stop();
    }
    if (!retryOf && voiceMeta === undefined && takePendingVoice) {
      voiceMeta = takePendingVoice((meta) => deliverLateVoice?.(meta));
    } else {
      clearMicTimers?.();
    }
    const attachVoice = (message, meta) => {
      if (!message || !meta) return;
      audioStore.set(message.id, { url: meta.url, dur: meta.dur });
      message.dur = meta.dur;
      if (meta.blob) {
        const voiceKey = `user_${message.id}`;
        putCachedAudioBlob(voiceKey, meta.blob);
        message.voiceKey = voiceKey;
        saveState();
      }
    };
    const originId = session.id;
    beforeSend?.();
    /** @type {Record<string, any> | null} */
    let userMessage = retryOf;
    if (userMessage) {
      // 重试保留消息的位置和录音，只清除失败说明。
      delete userMessage.failed;
      if (redoOf) session.messages.splice(session.messages.indexOf(redoOf), 1);
      if (editOf) session.messages.splice(session.messages.indexOf(editOf), 1, userMessage);
      saveState();
    } else {
      const prevTitle = session.title;
      userMessage = addMessage('user', text, undefined, picture ? { picture } : undefined);
      // addMessage 已经写过本地。另一网页改过记录时，本页内存是旧的，不能提交整份会话。
      if (session.title !== prevTitle && !storageChangedByAnotherPage()) persistSession(session).catch(() => {});
      if (voiceMeta && userMessage) attachVoice(userMessage, voiceMeta);
      const sentMessage = userMessage;
      deliverLateVoice = (meta) => attachVoice(sentMessage, meta);
    }
    /** @type {Record<string, any>} */
    const assistantMessage = { id: uid('m_stream'), role: 'assistant', content: '', ts: Date.now() };
    /** @type {Record<string, any>} */
    const current = {
      originId,
      bufferedChunksByLine: new Map(),
      linesByLineIndex: new Map(),
      announcedLineAudio: new Set(),
      hasReceivedLineEvents: false,
      textComplete: false,
      settled: false,
      serverUserMessageId: null,
      turnConflict: false,
    };
    turn = current;
    clearWarmQueue();
    busy = true;
    let lastFull = '';
    cancelStream = () => finish('', { cancelled: true });
    emit('turnstart', { userMessage, assistantMessage, originId, retryOf });
    // A listener may stop the turn before the request starts.
    if (!busy || turn !== current) return true;
    const askedId = redoOf ? null : retryOf?.serverQuestionId;
    const startStream = () => streamChat({
      prompt: text, picture: userMessage?.picture, sessionId: session.id, settings: session.settings,
      preset: state.global.ttsPreset || '', redoReplyId: redoOf && extractServerId(redoOf), redoEdited: Boolean(editOf), redoWish,
      resend: !redoOf && canReuseServerQuestion(session.messages, retryOf, text),
      interruptVoiceTail: interruptVoiceTailForSession, fetch: fetchRequest,
      ...(Number.isSafeInteger(askedId) && askedId > 0 ? { retryOfMessageId: askedId } : {}),
      onChunk: (full, delta) => {
        lastFull = full;
        assistantMessage.content = full;
        emit('text', { delta, text: full });
      },
      onEvent: (type, payload) => {
        if (turn !== current || current.settled) return;
        if (type === 'turn_started') {
          if (payload && payload.session_id === current.originId
              && Number.isSafeInteger(payload.user_message_id) && payload.user_message_id > 0) {
            if (current.serverUserMessageId === null && !current.turnConflict) {
              current.serverUserMessageId = payload.user_message_id;
              assistantMessage.serverUserMessageId = payload.user_message_id;
            } else if (current.serverUserMessageId !== null && current.serverUserMessageId !== payload.user_message_id) {
              current.turnConflict = true;
              assistantMessage.turnConflict = true;
            }
          }
          emit('turn_started', payload);
        } else if (type === 'line') {
          if (!Number.isInteger(payload?.index) || payload.index < 0) return;
          if (payload.index === 0 && current.linesByLineIndex.size > 0) {
            current.bufferedChunksByLine.clear();
            current.linesByLineIndex.clear();
            current.announcedLineAudio.clear();
            assistantMessage.lines = [];
            clearWarmQueue();
          }
          current.hasReceivedLineEvents = true;
          if (!assistantMessage.lines) assistantMessage.lines = [];
          const earlyChunks = current.bufferedChunksByLine.get(payload.index) || [];
          const lineRecord = {
            index: payload.index,
            zh: typeof payload.zh === 'string' ? payload.zh : '',
            ja: typeof payload.ja === 'string' ? payload.ja : '',
            emotion: typeof payload.emotion === 'string' ? payload.emotion : '',
            act: (payload.act && typeof payload.act === 'object' && !Array.isArray(payload.act)) ? { ...payload.act } : {},
            audio: {
              status: 'pending',
              chunks: [...earlyChunks],
            },
          };
          current.linesByLineIndex.set(payload.index, lineRecord);
          const existingIdx = assistantMessage.lines.findIndex((l) => l.index === payload.index);
          if (existingIdx !== -1) {
            assistantMessage.lines[existingIdx] = lineRecord;
          } else {
            assistantMessage.lines.push(lineRecord);
            assistantMessage.lines.sort((a, b) => a.index - b.index);
          }
          emit('line', { messageId: assistantMessage.id, line: lineRecord });
        } else if (type === 'line_audio') {
          current.announcedLineAudio.add(payload.line);
          const lineRecord = current.linesByLineIndex.get(payload.line);
          const chunks = Array.isArray(payload.chunks) ? payload.chunks : (lineRecord?.audio?.chunks || []);
          if (lineRecord) {
            lineRecord.audio = { status: payload.status, chunks };
          }
          emit('line_audio', {
            messageId: assistantMessage.id,
            line: payload.line,
            status: payload.status,
            chunks,
          });
        } else if (type === 'audio_chunk') {
          if (payload && typeof payload.line === 'number') {
            const lineRecord = current.linesByLineIndex.get(payload.line);
            const chunkObj = {
              index: payload.index,
              line: payload.line,
              audio_url: payload.audio_url,
              sentence: payload.sentence || '',
              emotion: payload.emotion || '',
            };
            if (lineRecord) {
              if (!lineRecord.audio.chunks.some((c) => c.index === payload.index)) {
                lineRecord.audio.chunks.push(chunkObj);
              }
            } else {
              if (!current.bufferedChunksByLine.has(payload.line)) {
                current.bufferedChunksByLine.set(payload.line, []);
              }
              current.bufferedChunksByLine.get(payload.line).push(chunkObj);
            }
          }
          emit('audio_chunk', payload);
        } else if (type === 'progress' && payload?.stage === 'voice') {
          // The reply text is final; only its voice is still being made.
          current.textComplete = true;
          emit('text_complete', { messageId: assistantMessage.id });
        } else {
          emit(type, payload);
        }
      },
      // ADV owns playback per line; arrival only warms the cache.
      onAudio: (url, _position, _sentence, meta) => {
        if (turn !== current || current.settled) return;
        if (typeof url === 'string' && url.startsWith('/audio/')) warmAudio(url, meta?.line);
      },
      onEnd: (finalText, meta = {}) => finish(finalText, meta),
    });
    // The server may have saved a reply to this question after the connection
    // dropped. Adopt that reply instead of asking the question a second time.
    if (Number.isSafeInteger(askedId) && askedId > 0) {
      const reading = new AbortController();
      cancelStream = () => { reading.abort(); finish('', { cancelled: true }); };
      fetchHistory(session.id, { limit: 100, signal: reading.signal }).then((data) => {
        if (turn !== current || current.settled) return;
        const saved = (Array.isArray(data?.messages) ? data.messages : [])
          .find(m => m?.role === 'assistant' && m.reply_to_message_id === askedId);
        if (saved) {
          finish(saved.content_chinese || '', {
            japanese: saved.content_japanese || '', audioUrls: saved.audio_url ? [saved.audio_url] : [],
            lines: Array.isArray(saved.lines) ? saved.lines : null, messageId: saved.id,
          });
          return;
        }
        const cancel = startStream();
        if (busy && turn === current) cancelStream = cancel;
      }, (error) => {
        if (turn !== current || current.settled) return;
        finish('', { error: error?.message || '连接中断，请检查服务与网络后再试。' });
      });
      return true;
    }
    const cancel = startStream();
    if (busy && turn === current) cancelStream = cancel;
    return true;

    function finish(finalText, meta = {}) {
      if (current.settled) return;
      current.settled = true;
      const { cancelled = false, audioUrls = [] } = meta;
      let { error = null, errorCode = null } = meta;
      cancelStream = null;
      const textToSave = (finalText || lastFull || '').trim();
      /** @type {Record<string, any>} */
      const message = {
        id: uid('m'), role: 'assistant', content: textToSave,
        japanese: meta.japanese || '', audioUrls, audioChunks: meta.chunks || [],
        ts: Date.now(), ttsParams: meta.ttsParams || null,
        ...(Number.isSafeInteger(meta.messageId) && meta.messageId > 0 ? { serverMessageId: meta.messageId } : {}),
        ...(Number.isSafeInteger(current.serverUserMessageId) && current.serverUserMessageId > 0
          ? { serverUserMessageId: current.serverUserMessageId } : {}),
        ...(current.turnConflict ? { turnConflict: true } : {}),
      };

      if (Array.isArray(meta.lines)) {
        message.lines = /** @type {any[]} */ (normalizeLines(meta.lines)).sort((a, b) => a.index - b.index);
        assistantMessage.lines = message.lines;
      } else if (current.hasReceivedLineEvents && assistantMessage.lines && meta.replyFormat !== 'unknown') {
        message.lines = assistantMessage.lines;
      }

      // The turn is over, so no line_audio can still arrive.
      for (const lines of [message.lines, assistantMessage.lines]) {
        for (const line of lines || []) {
          if (line.audio && line.audio.status === 'pending') line.audio.status = 'failed';
        }
      }

      // Keep only reply text delivered by the stream, including final corrections.
      const meaningfulLines = message.lines?.some(line => line.zh.trim() || line.ja.trim());
      if (meaningfulLines) {
        if (!message.content) message.content = message.lines.map(line => line.zh).join('');
        if (!message.japanese) message.japanese = message.lines.map(line => line.ja).join('');
      }
      const stored = Boolean(textToSave || message.japanese.trim() || meaningfulLines);
      if (!cancelled && !error && !textToSave && !message.japanese.trim() && !meaningfulLines) {
        error = '模型这次没有返回内容。请点「重新发送」再试；仍失败请检查「对话模型」设置。';
        errorCode = 'empty_reply';
      }
      const origin = getSession(originId);
      // No new reply: the server puts the old one back too.
      const restored = Boolean(redoOf && !stored && origin?.messages.at(-1) === userMessage);
      if (restored) {
        const messages = /** @type {any} */ (origin).messages;
        if (editOf) {
          messages[messages.length - 1] = editOf;
          unsentEdits.set(editOf, text);
        }
        messages.push(redoOf);
        if (error) error = `没有拿到新的回答，原来那条还在。${error.replace('「重新发送」', editOf ? '「记录」里的「改这句」' : '「记录」里的「换个回答」')}`;
      }
      if (origin && stored) {
        origin.messages.push(message);
        origin.updatedAt = Date.now();
        const newId = extractServerId(message);
        if (redoOf && !editOf && newId !== null) replacedReplies.set(newId, redoOf);
      }
      // Deleted on another device or tab: this question can never be answered here, so take it back.
      /** @type {string | null} The player's question, to put back in the input box. */
      let withdrawnText = null;
      if (errorCode === 'session_deleted' && !stored && !restored && origin?.messages.includes(userMessage)) {
        origin.messages.splice(origin.messages.indexOf(userMessage), 1);
        withdrawnText = text;
      }
      let failedInline = Boolean(error && !stored && !restored && origin?.messages.includes(userMessage));
      if (failedInline) {
        /** @type {Record<string, any>} */ (userMessage).failed = { error, code: errorCode };
        // The server's id for this question. Retry checks it for a saved reply before asking again.
        if (current.serverUserMessageId) /** @type {Record<string, any>} */ (userMessage).serverQuestionId = current.serverUserMessageId;
      } else if (cancelled && !stored && !restored && origin?.messages.includes(userMessage)) {
        delete /** @type {Record<string, any>} */ (userMessage).serverMessageId;
        /** @type {Record<string, any>} */ (userMessage).failed = { error: '对话已中断，未收到回复', code: 'cancelled' };
        failedInline = true;
      }
      if (!cancelled && !error && stored) {
        const finalLines = message.lines?.length ? message.lines
          : current.hasReceivedLineEvents ? [] : [wholeReplyLine(message, meta)];
        for (const line of finalLines) {
          const announced = current.linesByLineIndex.get(line.index);
          if (announced) announced.audio = line.audio;
          else {
            current.linesByLineIndex.set(line.index, line);
            emit('line', { messageId: assistantMessage.id, line });
          }
          // Completion fills missing events; it never replays an already
          // delivered audio result while its download or playback is active.
          if (!current.announcedLineAudio.has(line.index)) {
            current.announcedLineAudio.add(line.index);
            emit('line_audio', { messageId: assistantMessage.id, line: line.index,
              status: line.audio.status, chunks: line.audio.chunks });
          }
        }
      }
      saveState();
      busy = false;
      emit(error ? 'error' : cancelled ? 'cancelled' : 'done', {
        message: stored ? message : null, error, kind: errorCode,
        originId, failedInline, meta, withdrawnText,
      });
    }
  }

  function stop() {
    clearWarmQueue();
    if (cancelStream) {
      const cancel = cancelStream;
      cancelStream = null;
      cancel();
    }
  }

  // While the player types, the server opens its connection to the model, so the reply does not
  // wait for that. Best effort: a failure shows up on the message itself.
  let preparedAt = -Infinity;
  function prepare() {
    const now = performance.now();
    if (now - preparedAt < PREPARE_INTERVAL_MS) return;
    preparedAt = now;
    Promise.resolve().then(() => fetchRequest('/api/chat/prepare', { method: 'POST' })).catch(() => {});
  }

  function canRetry(message) {
    const session = getActive();
    return Boolean(session && message?.failed && session.messages.at(-1) === message && !isBusy());
  }

  function retry(message) {
    if (!canRetry(message)) {
      if (isBusy() && message?.failed && getActive()?.messages.at(-1) === message) {
        onBlocked?.('当前回复完成后即可重新发送。');
      }
      return false;
    }
    return send(message.content, null, { retryOf: message });
  }

  /** The last reply, saved on the server and answering a question, can be asked for again. */
  function canRedo(message) {
    const messages = getActive()?.messages;
    return Boolean(message?.role === 'assistant' && messages?.at(-1) === message
      && messages.at(-2)?.role === 'user' && extractServerId(message) !== null);
  }

  /** @param {any} message @param {string} [redoWish] how the player wants the new answer to be */
  function redo(message, redoWish = '') {
    if (!canRedo(message)) return false;
    if (isBusy()) {
      onBlocked?.('当前回复完成后即可换个回答。');
      return false;
    }
    const question = getActive().messages.at(-2);
    return send(question.content, null, { retryOf: question, redoOf: message, redoWish });
  }

  /** The last reply took the place of another one, which can come back. */
  function canSwap(message) {
    return canRedo(message) && replacedReplies.has(extractServerId(message));
  }

  /**
   * Puts the replaced reply back; the one it changes places with can be swapped in again.
   * @returns {Promise<any | null>} the reply now in the chat, or null
   */
  async function swap(message) {
    if (!canSwap(message) || swapping) return null;
    if (isBusy()) {
      onBlocked?.('当前回复完成后即可换回。');
      return null;
    }
    const session = getActive(), id = extractServerId(message), previous = replacedReplies.get(id);
    swapping = true;
    try {
      const res = await fetchRequest(`/api/chat/sessions/${encodeURIComponent(session.id)}/swap-reply`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ reply_id: id }),
      });
      if (!res.ok) throw new Error(res.status === 409 ? '那条回答已经找不到了，现在这条还在。' : '');
      const previousId = (await res.json()).message_id;
      replacedReplies.delete(id);
      replacedReplies.set(previousId, message);
      const index = session.messages.findIndex(m => extractServerId(m) === id && m.role === 'assistant');
      if (index === -1) return null;
      session.messages[index] = previous;
      session.updatedAt = Date.now();
      saveState();
      return previous;
    } catch (error) {
      onBlocked?.(/** @type {Error} */ (error).message || '没有换回来，请检查服务后再试。');
      return null;
    } finally {
      swapping = false;
    }
  }

  /** The player's last message, answered by a stored reply, can be taken back together with it. */
  function canTakeBack(message) {
    return Boolean(message) && getActive()?.messages.at(-2) === message && canRedo(getActive().messages.at(-1));
  }

  /**
   * Removes the last exchange from the chat and from the server.
   * @returns {Promise<boolean>}
   */
  async function takeBack(message) {
    if (!canTakeBack(message) || swapping) return false;
    if (isBusy()) {
      onBlocked?.('当前回复完成后即可收回。');
      return false;
    }
    const session = getActive(), reply = session.messages.at(-1);
    swapping = true;
    try {
      const res = await fetchRequest(`/api/chat/sessions/${encodeURIComponent(session.id)}/take-back`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ reply_id: extractServerId(reply) }),
      });
      if (!res.ok) throw new Error(res.status === 409 ? '这已经不是最后一句了，请刷新页面后再试。' : '');
      session.messages = session.messages.filter(m => m !== message && m !== reply);
      session.updatedAt = Date.now();
      saveState();
      return true;
    } catch (error) {
      onBlocked?.(/** @type {Error} */ (error).message || '没有收回，请检查服务后再试。');
      return false;
    } finally {
      swapping = false;
    }
  }

  /** Any stored reply that is kept line by line can have a line reworded. */
  function canEditLine(message) {
    return message?.role === 'assistant' && Boolean(message.lines?.length) && extractServerId(message) !== null
      && Boolean(getActive()?.messages.includes(message));
  }

  /**
   * Gives a line of a stored reply other words; the server has the Japanese follow. Its voice is gone with the old words.
   * @returns {Promise<any | null>} the new line, or null
   */
  async function editLine(message, lineIndex, text) {
    const session = getActive(), line = message?.lines?.find(item => item.index === lineIndex);
    if (!canEditLine(message) || !line) return null;
    if (isBusy()) {
      onBlocked?.('当前回复完成后即可改台词。');
      return null;
    }
    try {
      const res = await fetchRequest(`/api/chat/sessions/${encodeURIComponent(session.id)}/messages/${extractServerId(message)}/lines/${lineIndex}`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ old_text: line.zh, text }),
      });
      const result = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '');
      message.lines = message.lines.map(item => (item.index === lineIndex ? result.line : item));
      message.content = result.content_chinese;
      message.japanese = result.content_japanese;
      message.audioChunks = (message.audioChunks || []).filter(chunk => chunk.line !== lineIndex).map((chunk, index) => ({ ...chunk, index }));
      message.audioUrls = message.audioChunks.map(chunk => chunk.url);
      saveState();
      return result.line;
    } catch (error) {
      onBlocked?.(/** @type {Error} */ (error).message || '台词没有改，请检查服务后再试。');
      return null;
    }
  }

  /** The player's last message: answered by a reply that can be redone, or left without one. */
  function canEdit(message) {
    if (message?.role !== 'user') return false;
    return canRetry(message) || (getActive()?.messages.at(-2) === message && canRedo(getActive().messages.at(-1)));
  }

  /** Sends the player's last message again with other words; its reply is replaced. */
  function edit(message, text) {
    if (!canEdit(message)) return false;
    if (isBusy()) {
      onBlocked?.('当前回复完成后即可修改。');
      return false;
    }
    // A recording, a failure and the server's id for the question all belong to the old words.
    const { id, role, ts, serverMessageId } = message;
    const reply = getActive().messages.at(-1);
    // A picture the model would not take is left out, so that the words can still be sent.
    const picture = message.failed?.code === 'PICTURE_UNSUPPORTED' ? '' : message.picture;
    const changed = { id, role, ts, content: text.trim(), ...(picture ? { picture } : {}), ...(serverMessageId && reply !== message ? { serverMessageId } : {}) };
    return send(text, null, { retryOf: changed, redoOf: reply === message ? null : reply, editOf: message });
  }

  return {
    on, send, stop, retry, canRetry, redo, canRedo, swap, canSwap, edit, canEdit, takeBack, canTakeBack, editLine, canEditLine, prepare,
    /** What to start an edit from: the last try that got no reply, or the message itself. */
    editText: message => unsentEdits.get(message) ?? message.content,
    get busy() { return isBusy(); },
    get busyReason() { return busyReason(); },
    get inVoiceTail() { return isVoiceTailInterruptible(); },
    get canSend() { return canSend(); },
    /** Session whose reply is streaming, or null. */
    get originId() { return busy && turn ? turn.originId : null; },
  };
}
