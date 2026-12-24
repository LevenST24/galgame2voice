// @ts-check
// 对接 Galgame2Voice 本地后端的流式聊天客户端
// SSE 事件：text（增量中文）→ audio_chunk（逐句 GPT-SoVITS 音频 URL）→ done / error
import { getErrorMessage, connectionMessage, openedFromAnotherDevice } from './request.js';

const MAX_VOICE_WAIT_MS = 600000;
// Chrome/Edge on Windows keep timers counting while the PC sleeps, so on wake a
// pending timer fires long overdue. Hidden-tab throttling delays one by at most
// a minute; a timer later than this means the machine was asleep.
const SLEEP_GAP_MS = 60000;
const KEPT_LINES = '已收到的台词保留在「对话记录」里。';

const pickText = value => (typeof value === 'string' ? value.trim() : '');

function extractChatErrorCode(data) {
  if (!data || typeof data !== 'object') return null;
  return pickText(data.error_code) || pickText(data.diagnostic_code).toLowerCase() || null;
}

function formatChatErrorPayload(data, fallback, receivedReply = false) {
  if (!data || typeof data !== 'object') return getErrorMessage(data, fallback);
  if (extractChatErrorCode(data) === 'turn_unavailable') {
    return '对话已被删除或清空，本次回复未保存。';
  }
  const summary = pickText(data.summary_zh).replace(/[。；;：:，,]+$/, '');
  const action = pickText(data.action_zh);
  if (summary && action) {
    if (!receivedReply) return `${summary}：${action}`;
    // Saved lines are not resent. Rewrite only a step that says 「重新发送」; a toast shown
    // while the kept lines are read has no 「继续」 button to name. A retryable rate limit
    // or billing note must keep its own next step.
    const nextStep = /重新发送/.test(action)
      ? '直接输入下一句即可继续对话。'
      : action;
    return `${summary}。${KEPT_LINES}${nextStep}`;
  }
  return getErrorMessage(data, fallback);
}
// Received reply text is saved with the turn. Do not tell the user to resend it.
const idleTimeoutMessage = receivedReply => (receivedReply
  ? `回复等待超时，${KEPT_LINES}请在「设置中心」检查网络、模型与语音服务。`
  : '回复等待超时，没有收到回复。请在「设置中心」检查网络、模型与语音服务，稍后重新发送上一条消息。');
const streamClosedMessage = receivedReply => (receivedReply
  ? `回复连接提前结束，${KEPT_LINES}请检查服务与网络。`
  : '回复连接提前结束，没有收到回复。请检查服务与网络，稍后重新发送上一条消息。');
// The launcher closed or the network dropped mid-reply. Without received lines,
// connectionMessage keeps its reconnect-and-retry guidance.
const droppedConnectionMessage = () => (openedFromAnotherDevice()
  ? `连接中断，${KEPT_LINES}请确认这台设备和电脑连着同一个 Wi-Fi，电脑上的启动窗口没有关、电脑没有睡眠，然后继续对话。`
  : `连接中断，${KEPT_LINES}请检查网络并保留启动窗口；若已关闭，请双击「启动.bat」重新打开后继续对话。`);

function isReplyProgress(event, data) {
  if (!data || typeof data !== 'object' || Array.isArray(data)) return false;
  const text = value => typeof value === 'string' && value.trim().length > 0;
  if (event === 'progress') return text(data.stage);
  if (event === 'text' || event === 'message') return text(data.delta_chinese);
  if (event === 'line') return Number.isInteger(data.index) && data.index >= 0 && (text(data.zh) || text(data.ja));
  if (event === 'audio_chunk') return text(data.audio_url);
  if (event === 'audio_chunk_error') return text(data.error);
  return event === 'line_audio' && Number.isInteger(data.line) && data.line >= 0
    && ['ready', 'failed', 'skipped'].includes(data.status);
}

/**
 * 流式请求本地后端
 * @returns {() => void} cancel
 */
export function streamChat({ prompt, picture = '', sessionId, settings, preset, retryOfMessageId = /** @type {number | null | undefined} */ (undefined), resend = false, redoReplyId = /** @type {number | null} */ (null), redoEdited = false, redoWish = '', interruptVoiceTail = false, onChunk, onAudio, onEnd, onEvent, fetch: fetchRequest = globalThis.fetch, idleTimeoutMs = 120000 }) {
  const controller = new AbortController();
  let acc = '';
  const audioUrls = [];
  // 分句元数据（url + 句子 + 情绪）：流式切片时与 audioUrls 同步追加，done 事件的整段音频兜底只填 audioUrls；重播时靠它逐句切换立绘
  const audioChunks = [];
  const jaSentences = [];
  let fullJapanese = '';
  /** @type {Record<string, any> | null} */
  let doneMeta = null;
  let settled = false;
  /** @type {ReadableStreamDefaultReader<Uint8Array> | null} */
  let reader = null;
  let timedOut = false;
  /** @type {string | null} */
  let audioError = null;
  /** @type {string | null} */
  let errorCode = null;
  let receivedReply = false;
  let seenLineZero = false;
  let seenLine = false;
  // Old servers cannot announce slow voice work. Keep a finite compatibility
  // window while retaining the original transport idle timeout per read.
  let progressPolicy = false;
  let voiceBudgetMs = MAX_VOICE_WAIT_MS;
  let progressDeadline = performance.now() + Math.max(idleTimeoutMs, MAX_VOICE_WAIT_MS);
  const voiceJobs = new Map();
  const seenVoiceJobs = new Set();
  const progressBudget = () => progressPolicy ? idleTimeoutMs : Math.max(idleTimeoutMs, MAX_VOICE_WAIT_MS);
  const updateVoiceJob = data => {
    if (!progressPolicy || !Number.isInteger(data?.index) || data.index < 0) return;
    if (data.status === 'started' && !seenVoiceJobs.has(data.index)) {
      seenVoiceJobs.add(data.index);
      voiceJobs.set(data.index, performance.now() + voiceBudgetMs);
      progressDeadline = performance.now() + idleTimeoutMs;
    } else if (data.status === 'finished' && voiceJobs.delete(data.index)) {
      progressDeadline = performance.now() + idleTimeoutMs;
    }
  };
  const idleTimeoutError = () => {
    timedOut = true;
    errorCode = 'stream_idle_timeout';
    return new Error(idleTimeoutMessage(receivedReply));
  };
  const withDeadline = async (operation) => {
    if (controller.signal.aborted) throw new DOMException('操作已取消', 'AbortError');
    const deadline = Math.max(progressDeadline, ...voiceJobs.values());
    const remaining = Math.min(idleTimeoutMs, deadline - performance.now());
    if (remaining <= 0) {
      const error = idleTimeoutError();
      controller.abort();
      throw error;
    }
    let timer;
    let armedAt = performance.now();
    /** @type {any} */
    let abort;
    const cancelled = new Promise((_, reject) => {
      abort = () => reject(new DOMException('操作已取消', 'AbortError'));
      if (controller.signal.aborted) abort();
      else controller.signal.addEventListener('abort', abort, { once: true });
    });
    /** @param {number} elapsed */
    const shiftDeadlines = (elapsed) => {
      progressDeadline += elapsed;
      for (const [index, due] of voiceJobs) voiceJobs.set(index, due + elapsed);
    };
    try {
      const result = await Promise.race([operation(), cancelled, new Promise((_, reject) => {
        const arm = () => {
          armedAt = performance.now();
          timer = setTimeout(() => {
            const elapsed = performance.now() - armedAt;
            if (elapsed - remaining > SLEEP_GAP_MS) {
              // Slept, not stalled: the backend slept too. Move the deadlines past
              // the gap and give the stream the same window again after wake.
              shiftDeadlines(elapsed);
              arm();
              return;
            }
            reject(idleTimeoutError());
            controller.abort();
          }, remaining);
        };
        arm();
      })]);
      const elapsed = performance.now() - armedAt;
      if (elapsed - remaining > SLEEP_GAP_MS) {
        // A wake-up keep-alive can resolve the read before the overdue timer
        // runs; shift the deadlines here too so the next read stays alive.
        shiftDeadlines(elapsed);
      }
      return result;
    } finally {
      clearTimeout(timer);
      controller.signal.removeEventListener('abort', abort);
    }
  };

  const finish = (cancelled, error) => {
    if (settled) return;
    settled = true;
    // 统一用一个对象回传。之前是位置参数 onEnd(acc, cancelled, error, urls, meta)，
    // 而调用方按 (finalText, meta, error, cancelled) 接，meta 实际收到布尔值，
    // 日文原文/情绪/音频列表整批静默丢失，cancelled 恒为真导致收尾逻辑不执行。
    onEnd(acc, {
      cancelled: Boolean(cancelled),
      truncated: Boolean(doneMeta && doneMeta.truncated),
      error: error || null,
      errorCode: error ? errorCode : null,
      audioError,
      // Without a final done, voiced sentences cover only part of a line reply.
      // Leave it empty so the caller rebuilds it from every received line, as the server saves it.
      japanese: fullJapanese || (seenLine && !doneMeta ? '' : jaSentences.join('')),
      audioUrls: [...audioUrls],
      chunks: audioChunks.map((c) => ({ ...c })),
      emotion: (doneMeta && doneMeta.emotion) || null,
      affection: (doneMeta && doneMeta.affection) || null,
      storyEvent: (doneMeta && doneMeta.story_event) || null,
      remembered: Array.isArray(doneMeta?.remembered) ? doneMeta.remembered : null,
      choices: Array.isArray(doneMeta?.choices) ? doneMeta.choices : null,
      ttsParams: (doneMeta && doneMeta.tts_params) || null,
      ...(Number.isSafeInteger(doneMeta?.message_id) && /** @type {Record<string, any>} */ (doneMeta).message_id > 0 ? { messageId: /** @type {Record<string, any>} */ (doneMeta).message_id } : {}),
      ...(doneMeta?.telemetry ? { telemetry: doneMeta.telemetry } : {}),
      ...(Number.isFinite(doneMeta?.latency_ms) ? { latencyMs: /** @type {Record<string, any>} */ (doneMeta).latency_ms } : {}),
      lines: (doneMeta && Array.isArray(doneMeta.lines)) ? doneMeta.lines : null,
      ...(typeof doneMeta?.reply_format === 'string' ? { replyFormat: doneMeta.reply_format } : {}),
    });
  };

  // 服务可能跑在 Docker 里，时区和玩家不一样；角色说「早上好」「晚安」要看玩家这边的时间。
  const body = { prompt, session_id: sessionId, stream: true, utc_offset_minutes: 0 - new Date().getTimezoneOffset() };
  if (typeof retryOfMessageId === 'number' && Number.isSafeInteger(retryOfMessageId) && retryOfMessageId > 0) {
    body.retry_of_message_id = retryOfMessageId;
  }
  if (settings) {
    if (settings.voiceProfileId) {
      body.voice_profile_id = settings.voiceProfileId;
    }
    // 人设提示词由后端按当前角色解析（权威源是角色包），前端不再随请求带上
    // 一份会话私有副本 —— 那份副本会压过角色值，造成同一角色设定不一致。
    if (typeof settings.temperature === 'number') body.temperature = settings.temperature;
    if (typeof settings.maxContext === 'number') body.max_context = Math.round(settings.maxContext);
    if (typeof settings.topP === 'number') body.top_p = settings.topP;
    if (typeof settings.maxTokens === 'number') body.max_tokens = Math.round(settings.maxTokens);
    if (typeof settings.freqPenalty === 'number') body.frequency_penalty = settings.freqPenalty;
    if (typeof settings.presPenalty === 'number') body.presence_penalty = settings.presPenalty;
    body.reply_format = 'lines';
    if (typeof settings.advOutfit === 'string' && settings.advOutfit) {
      body.outfit = settings.advOutfit;
    }
    const ttsOpts = {};
    // voice_profile_id 走 ChatRequest 顶层字段；塞进 tts_options 会被后端
    // ChatTtsOptions(extra="forbid") 的白名单判为非法参数并返回 422。
    if (settings.aiAdaptiveVoice === false) {
      if (typeof settings.ttsSpeed === 'number') ttsOpts.speed = settings.ttsSpeed;
      if (typeof settings.ttsTopK === 'number') ttsOpts.top_k = Math.round(settings.ttsTopK);
      if (typeof settings.ttsTopP === 'number') ttsOpts.top_p = settings.ttsTopP;
      if (typeof settings.ttsTemperature === 'number') ttsOpts.temperature = settings.ttsTemperature;
    }
    if (typeof settings.aiAdaptiveVoice === 'boolean') {
      ttsOpts.ai_adaptive_voice = settings.aiAdaptiveVoice;
      body.ai_adaptive_voice = settings.aiAdaptiveVoice;
    }
    if (Object.keys(ttsOpts).length) body.tts_options = ttsOpts;
  }
  if (preset) body.preset = preset;
  if (picture) body.picture = picture;
  // 只有「重新发送」才让服务端回答那条没有回复的提问；同样文字的新消息是新提问。
  if (resend) body.resend = true;
  // 「换个回答」：服务端拿到新回复后才替换这一条，没拿到就放回去。
  if (redoReplyId) body.redo_reply_id = redoReplyId;
  // 「改这句」：提问也换成新写的这句。
  if (redoReplyId && redoEdited) body.redo_edited = true;
  // 「提个要求」：玩家说了新回答该是什么样。
  if (redoReplyId && redoWish) body.redo_wish = redoWish;
  // 上一轮正文已完整生成、仅剩尾句语音时，通知后端收束上一轮尾句合成再衔接本轮。
  if (interruptVoiceTail) body.interrupt_voice_tail = true;

  (async () => {
    try {
      const res = await withDeadline(() => fetchRequest('/api/chat/stream', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
        signal: controller.signal,
      }));
      if (settled) return;
      if (!res.ok) {
        let msg = getErrorMessage(null, `HTTP ${res.status}`);
        try {
          const data = await withDeadline(() => res.json());
          errorCode = extractChatErrorCode(data);
          msg = formatChatErrorPayload(data, `HTTP ${res.status}`);
        } catch (error) {
          if (timedOut || controller.signal.aborted) throw error;
          /* 忽略非 JSON 错误体 */
        }
        finish(false, msg);
        return;
      }
      if (!res.body) {
        finish(false, '当前环境不支持流式响应');
        return;
      }
      const advertisedBudget = Number(res.headers?.get('X-G2V-Voice-Job-Timeout-Ms'));
      progressPolicy = res.headers?.get('X-G2V-Progress-Policy') === '1'
        && Number.isFinite(advertisedBudget) && advertisedBudget > 0 && advertisedBudget <= MAX_VOICE_WAIT_MS;
      if (progressPolicy) {
        voiceBudgetMs = advertisedBudget;
        progressDeadline = performance.now() + idleTimeoutMs;
      }
      reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      let eventName = 'text';
      while (!settled) {
        const { done, value } = await withDeadline(() => /** @type {ReadableStreamDefaultReader<Uint8Array>} */ (reader).read());
        if (done) {
          buffer += decoder.decode();
        } else {
          buffer += decoder.decode(value, { stream: true });
        }
        const lines = buffer.split(/\r?\n/);
        buffer = done ? '' : (lines.pop() || '');
        for (const rawLine of lines) {
          if (settled) return;
          const line = rawLine.replace(/\r$/, '');
          if (!line.trim()) {
            eventName = 'text';
            continue;
          }
          const eventMatch = line.match(/^event:\s*(.*)$/);
          if (eventMatch) {
            eventName = eventMatch[1].trim() || 'text';
            continue;
          }
          const dataMatch = line.match(/^data:\s*(.*)$/);
          if (!dataMatch) continue;
          const payload = dataMatch[1];
          let json;
          try {
            json = JSON.parse(payload);
          } catch {
            eventName = 'text';
            continue;
          }
          const currentEvent = eventName;
          eventName = 'text';
          // Transport heartbeats and partial/malformed frames do not prove
          // that the model or an audio job has made progress.
          if (currentEvent === 'voice_job') updateVoiceJob(json);
          if (isReplyProgress(currentEvent, json)) {
            if (currentEvent === 'text' || currentEvent === 'message' || currentEvent === 'line') receivedReply = true;
            progressDeadline = performance.now() + progressBudget();
          }
          if (currentEvent === 'text' || currentEvent === 'message') {
            const delta = json.delta_chinese || '';
            if (delta) {
              acc += delta;
              onChunk?.(acc, delta);
            }
          } else if (currentEvent === 'audio_chunk') {
            onEvent?.(currentEvent, json);
            if (settled) return;
            if (json.sentence) {
              jaSentences.push(json.sentence);
            }
            if (json.audio_url) {
              audioUrls.push(json.audio_url);
              const chunkObj = {
                url: json.audio_url,
                sentence: json.sentence || '',
                emotion: json.emotion || '',
              };
              if (typeof json.line === 'number') chunkObj.line = json.line;
              if (typeof json.index === 'number') chunkObj.index = json.index;
              audioChunks.push(chunkObj);
              if (typeof onAudio === 'function') {
                onAudio(json.audio_url, audioUrls.length - 1, json.sentence || '', {
                  emotion: json.emotion || '',
                  line: json.line,
                  chunkIndex: json.index,
                });
              }
            }
          } else if (currentEvent === 'audio_chunk_error') {
            onEvent?.(currentEvent, json);
            audioError ||= getErrorMessage(json, '本轮角色语音暂不可用，文字回复已保留。请在「设置中心 → 运行状态」启动引擎；显存不够时，可在「设置中心 → 语音服务 → 计算方式」改选「CPU 模式」后重试。');
            console.warn('[streamChat] audio chunk error:', json.error, json.sentence);
          } else if (currentEvent === 'error') {
            errorCode = extractChatErrorCode(json);
            const fallback = receivedReply
              ? `对话暂时未完成，${KEPT_LINES}请检查「设置中心」中的模型地址、密钥与模型名称。`
              : '对话暂时未完成，请检查「设置中心」中的模型地址、密钥与模型名称，再重新发送消息。';
            finish(false, formatChatErrorPayload(json, fallback, receivedReply));
            return;
          } else if (currentEvent === 'done') {
            doneMeta = json;
            if (json.japanese) {
              fullJapanese = json.japanese;
            }
            // Voice spoken before an unmatched </think> is not in the final list.
            if (Array.isArray(json.chunks) && (json.chunks.length < audioUrls.length
              || audioUrls.some((url, idx) => json.chunks[idx]?.audio_url !== url))) {
              audioUrls.length = 0;
              audioChunks.length = 0;
            }
            if (Array.isArray(json.chunks) && json.chunks.length > audioUrls.length) {
              // The final list is ordered. Repeated sentences share cache URLs
              // but still occupy separate positions in the reply.
              for (const c of json.chunks.slice(audioUrls.length)) {
                if (c && c.audio_url) {
                  audioUrls.push(c.audio_url);
                  const chunkObj = {
                    url: c.audio_url,
                    sentence: c.sentence || '',
                    emotion: c.emotion || '',
                  };
                  if (typeof c.line === 'number') chunkObj.line = c.line;
                  if (typeof c.index === 'number') chunkObj.index = c.index;
                  audioChunks.push(chunkObj);
                }
              }
            } else if (audioUrls.length === 0) {
              if (json.audio_url || json.total_audio_url) {
                audioUrls.push(json.audio_url || json.total_audio_url);
              }
            }
            // 以服务器保存的终稿为准：流式阶段的开场白或解析残片不能留在气泡和本地记录里。
            if (typeof json.chinese === 'string' && json.chinese && json.chinese !== acc) {
              acc = json.chinese;
              onChunk?.(acc, '');
            }
            finish(false, null);
            return;
          } else if (currentEvent === 'line') {
            seenLine = true;
            if (json && json.index === 0) {
              if (seenLineZero) {
                const keptChunks = audioChunks.filter((c) => typeof c.line !== 'number');
                audioChunks.length = 0;
                audioChunks.push(...keptChunks);
                audioUrls.length = 0;
                audioUrls.push(...keptChunks.map((c) => c.url));
                jaSentences.length = 0;
                jaSentences.push(...keptChunks.map((c) => c.sentence).filter(Boolean));
                audioError = null;
                if (typeof json.zh === 'string') {
                  acc = json.zh;
                  onChunk?.(acc, '');
                }
              }
              seenLineZero = true;
            }
            onEvent?.(currentEvent, json);
          } else {
            onEvent?.(currentEvent, json);
          }
        }
        if (done) break;
      }
      finish(false, streamClosedMessage(receivedReply));
    } catch (err) {
      if (timedOut) {
        finish(false, idleTimeoutMessage(receivedReply));
        return;
      }
      if (err && err.name === 'AbortError' && !timedOut) {
        finish(true, null);
        return;
      }
      finish(false, receivedReply ? droppedConnectionMessage() : connectionMessage(err));
    } finally {
      if (reader) {
        try { await reader.cancel(); } catch { /* Already closed by abort. */ }
        try { reader.releaseLock(); } catch { /* Pending native cancellation. */ }
      }
    }
  })();

  return () => { controller.abort(); finish(true, null); };
}
