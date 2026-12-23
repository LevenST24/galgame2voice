// @ts-check
/// <reference types="vite/client" />
/**
 * StreamAudioController — 单句 Web Audio 播放。
 *
 * 1. AudioContext 惰性初始化。单句播放自己做有时限的 resume，不在这里空等。
 * 2. 采样级排期（currentTime + source.start）。当前排期已经落到现在或更早时，首切片加上 currentBufferLeadSec。
 * 3. 12ms 微渐变包络，减轻切片衔接爆音。
 * 4. stopLine / interrupt 通过单句增益做平滑渐出。
 * 5. 一句里坏掉的切片会被跳过，后面的切片继续排期。
 */

import { loadAudioBuffer, isDemoAudioKey, getAudioCacheToken } from './cache.js';
import { withAudioDeadline } from './audio_request.js';

/** @param {string} [state] */
const isContextHalted = state => state === 'suspended' || state === 'interrupted';

/**
 * 页面可见时立即返回；被隐藏时等到页面回来，或等到这句被取消。
 * @param {AbortSignal} signal
 * @returns {Promise<void>}
 */
function waitUntilVisible(signal) {
  if (typeof document === 'undefined' || !document.hidden || signal.aborted || !document.addEventListener) {
    return Promise.resolve();
  }
  return new Promise((resolve) => {
    const done = () => {
      document.removeEventListener('visibilitychange', onChange);
      signal.removeEventListener('abort', done);
      resolve();
    };
    const onChange = () => { if (!document.hidden) done(); };
    document.addEventListener('visibilitychange', onChange);
    signal.addEventListener('abort', done, { once: true });
  });
}

// 整句没有开声时，只有确认丢失或损坏才返回 'failed'。超时和连接问题下次还能再点。
function loadFailureOutcome(errors) {
  const confirmed = errors.some(error =>
    error?.code === 'AUDIO_DECODE_FAILED' || error?.status === 404 || error?.status === 410);
  if (confirmed || errors.length === 0) return 'failed';
  if (errors.every(error => error?.code === 'AUDIO_TIMEOUT')) return 'timeout';
  return 'network';
}

export class StreamAudioController {
  constructor(options = {}) {
    this.crossFadeMs = options.crossFadeMs || 0.012; // 12ms micro-fade 消除瞬态爆音
    this.fetchTimeoutMs = options.fetchTimeoutMs || 15000;
    this.now = typeof options.now === 'function'
      ? options.now
      : () => (typeof performance !== 'undefined' && typeof performance.now === 'function' ? performance.now() : Date.now());

    this.ctx = null;
    this.masterGain = null;
    this.analyser = null;
    /** @type {GainNode | null} 音量放在分析器之后，口型不受音量影响 */
    this.outputGain = null;
    /** @type {DynamicsCompressorNode | null} */
    this._limiter = null;
    /** @type {(() => number) | null} 每句开播时读取当前角色的音量（1 为原声） */
    this.getVolume = null;

    this.nextStartTime = 0;
    this.isPaused = false;
    this._reportedError = false;
    this._linePlayState = null;
    this.supportsStartNotification = true;

    this.currentBufferLeadSec = 0.02;

    this.onError = options.onError || null;
    /** @type {Map<string, { controller: AbortController, promise: Promise<AudioBuffer | null> }>} */
    this._prefetches = new Map();
    /** @type {Map<string, { ctx: AudioContext, buffer: AudioBuffer, token: string }>} */
    this._prefetchedBuffers = new Map();
    this._maxPrefetchedBuffers = 8;

    /** @type {(() => void) | null} */
    this._onVisibilityChange = () => {
      if (typeof document !== 'undefined' && !document.hidden && this.ctx) {
        if (this.ctx.state === 'running') {
          if (this.nextStartTime < this.ctx.currentTime) {
            this.nextStartTime = this.ctx.currentTime + this.currentBufferLeadSec;
          }
        } else if (isContextHalted(this.ctx.state) && !this.isPaused) {
          this.ctx.resume().catch(() => {});
        }
      }
    };
    if (typeof document !== 'undefined' && document.addEventListener) {
      document.addEventListener('visibilitychange', this._onVisibilityChange);
    }
  }

  /**
   * 初始化 AudioContext 与 MasterGainNode。可安全重复调用。
   * 单句播放禁用隐式 resume，由已登记的播放任务负责限时唤醒与取消。
   * @returns {AudioContext|null}
   */
  ensureContext({ resumeIfSuspended = true } = {}) {
    if (!this.ctx) {
      const AudioContextClass = window.AudioContext || /** @type {any} */ (window).webkitAudioContext;
      if (!AudioContextClass) {
        console.error('[StreamAudioController] 当前浏览器不支持 Web Audio API');
        return null;
      }
      this.ctx = new AudioContextClass();
      const ctx = this.ctx;
      ctx.addEventListener?.('statechange', () => this._resumeHaltedLine(ctx));
      this.masterGain = this.ctx.createGain();
      this.masterGain.gain.setValueAtTime(1.0, this.ctx.currentTime);
      this.outputGain = null;
      this._limiter = null;
      this.analyser = null;
      if (typeof this.ctx.createAnalyser === 'function') {
        try {
          const analyser = this.ctx.createAnalyser();
          analyser.fftSize = 256;
          analyser.smoothingTimeConstant = 0.6;
          this.masterGain.connect(analyser);
          analyser.connect(this.ctx.destination);
          this.analyser = analyser;
        } catch (_) {
          this.analyser = null;
          this.masterGain.connect(this.ctx.destination);
        }
      } else {
        this.masterGain.connect(this.ctx.destination);
      }
    }
    if (resumeIfSuspended && isContextHalted(this.ctx.state) && !this.isPaused) {
      this.ctx.resume().catch(() => {});
    }
    return this.ctx;
  }

  /**
   * 当前是否处于暂停状态
   */
  get paused() {
    return this.isPaused || (this.ctx && isContextHalted(this.ctx.state));
  }

  get isPlaying() {
    return Boolean(this._linePlayState && !this._linePlayState.settled);
  }

  /**
   * 当前单句已经播出的比例（0–1），按音频时钟计算，暂停时不前进。
   * 还有切片在下载或解码、总长未定时返回 null。
   * @returns {number|null}
   */
  lineProgress() {
    const line = this._linePlayState;
    if (!line || line.settled || line.queue.length || !line.timeline.length) return null;
    const now = /** @type {AudioContext} */ (this.ctx).currentTime;
    let total = 0, played = 0;
    for (const { startTime, duration } of line.timeline) {
      total += duration;
      played += Math.min(duration, Math.max(0, now - startTime));
    }
    return total > 0 ? played / total : null;
  }

  /**
   * 返回当前时域振幅均方根 (RMS)，用于驱动口型同步 (Lip Sync)。
   * 采样缓冲区复用，口型轮询每秒最多 30 次，不必每次分配。
   * @returns {number}
   */
  getRms() {
    const analyser = this.analyser;
    if (!analyser) return 0;
    const size = analyser.fftSize || 256;
    if (this._rmsBuffer?.length !== size) this._rmsBuffer = new Float32Array(size);
    const buffer = this._rmsBuffer;
    if (typeof analyser.getFloatTimeDomainData === 'function') {
      analyser.getFloatTimeDomainData(buffer);
    } else if (typeof analyser.getByteTimeDomainData === 'function') {
      if (this._rmsBytes?.length !== size) this._rmsBytes = new Uint8Array(size);
      analyser.getByteTimeDomainData(this._rmsBytes);
      for (let i = 0; i < size; i++) buffer[i] = (this._rmsBytes[i] - 128) / 128;
    } else {
      return 0;
    }
    let sum = 0;
    for (let i = 0; i < size; i++) sum += buffer[i] * buffer[i];
    return Math.sqrt(sum / size);
  }

  /**
   * 暂停当前播放
   */
  pause() {
    this.isPaused = true;
    if (this.ctx && this.ctx.state === 'running') {
      this.ctx.suspend().catch(() => {});
    }
  }

  /**
   * 恢复当前播放
   */
  resume() {
    this.isPaused = false;
    if (this.ctx && isContextHalted(this.ctx.state)) {
      withAudioDeadline(() => /** @type {AudioContext} */ (this.ctx).resume(), { timeoutMs: 1500 }).catch(() => {});
    }
  }

  /**
   * @param {string} url
   * @param {AudioContext} ctx
   * @param {AudioBuffer} buffer
   * @param {string} token
   */
  _rememberPrefetchedBuffer(url, ctx, buffer, token) {
    if (!url || !buffer) return;
    if (this._prefetchedBuffers.has(url)) this._prefetchedBuffers.delete(url);
    this._prefetchedBuffers.set(url, { ctx, buffer, token });
    if (this._prefetchedBuffers.size > this._maxPrefetchedBuffers) {
      const oldest = this._prefetchedBuffers.keys().next().value;
      if (oldest !== undefined) this._prefetchedBuffers.delete(oldest);
    }
  }

  /**
   * @param {string} url
   * @param {AudioContext} ctx
   * @returns {AudioBuffer | null}
   */
  _takePrefetchedBuffer(url, ctx) {
    const entry = this._prefetchedBuffers.get(url);
    if (!entry) return null;
    this._prefetchedBuffers.delete(url);
    if (entry.ctx !== ctx || entry.token !== getAudioCacheToken(url)) return null;
    return entry.buffer;
  }

  /**
   * 后台预取并预解码音频，填充 cache.js 的 LRU 缓存与预解码缓冲。
   * 跳过离线演示音频、按 URL 去重、静默吞掉所有预取错误，且仅在 AudioContext 已可用时执行。
   * @param {string} url
   * @param {{ signal?: AbortSignal | null }} [options]
   * @returns {Promise<AudioBuffer | null>}
   */
  prefetchAudio(url, { signal = null } = {}) {
    if (!url || typeof url !== 'string' || isDemoAudioKey(url) || signal?.aborted) {
      return Promise.resolve(null);
    }
    const ctx = this.ctx;
    if (!ctx || ctx.state === 'closed') {
      return Promise.resolve(null);
    }
    const cached = this._prefetchedBuffers.get(url);
    if (cached) {
      if (cached.ctx === ctx && cached.token === getAudioCacheToken(url)) {
        this._prefetchedBuffers.delete(url);
        this._prefetchedBuffers.set(url, cached);
        return Promise.resolve(cached.buffer);
      }
      this._prefetchedBuffers.delete(url);
    }
    const existing = this._prefetches.get(url);
    if (existing) {
      return existing.promise;
    }
    const controller = new AbortController();
    const onExternalAbort = () => controller.abort();
    if (signal) signal.addEventListener('abort', onExternalAbort, { once: true });
    const promise = (async () => {
      try {
        if (controller.signal.aborted || this.ctx !== ctx || /** @type {string} */ (ctx.state) === 'closed') return null;
        const audioBuffer = await loadAudioBuffer(
          (buffer) => ctx.decodeAudioData(buffer),
          { url, cacheResult: true, signal: controller.signal, timeoutMs: this.fetchTimeoutMs },
        );
        if (controller.signal.aborted || this.ctx !== ctx || /** @type {string} */ (ctx.state) === 'closed') return null;
        this._rememberPrefetchedBuffer(url, ctx, audioBuffer, getAudioCacheToken(url));
        return audioBuffer;
      } catch (_) {
        return null;
      } finally {
        if (signal) signal.removeEventListener('abort', onExternalAbort);
        if (this._prefetches.get(url)?.controller === controller) {
          this._prefetches.delete(url);
        }
      }
    })();
    this._prefetches.set(url, { controller, promise });
    return promise;
  }

  /**
   * 取消进行中的音频预取。传入 keepUrls 时仅保留该集合内的 URL。
   * @param {Set<string> | null} [keepUrls]
   */
  cancelPrefetch(keepUrls = null) {
    for (const [url, entry] of [...this._prefetches.entries()]) {
      if (keepUrls && keepUrls.has(url)) continue;
      this._prefetches.delete(url);
      entry.controller.abort();
    }
  }

  /**
   * 设置语音音量。原声不接任何节点；调大时经过限幅器，避免破音。
   * @param {number} volume 1 为原声
   */
  setVolume(volume) {
    const ctx = this.ctx;
    const last = this.analyser || this.masterGain;
    if (!ctx || !last || (volume === 1 && !this.outputGain)) return;
    if (!this.outputGain) {
      this.outputGain = ctx.createGain();
      last.disconnect();
      last.connect(this.outputGain);
    }
    const wantsLimiter = volume > 1 && typeof ctx.createDynamicsCompressor === 'function';
    this.outputGain.disconnect();
    if (wantsLimiter && !this._limiter) {
      this._limiter = ctx.createDynamicsCompressor();
      this._limiter.threshold.value = -3;
      this._limiter.knee.value = 0;
      this._limiter.ratio.value = 20;
      this._limiter.attack.value = 0.002;
      this._limiter.release.value = 0.1;
      this._limiter.connect(ctx.destination);
    }
    this.outputGain.connect(wantsLimiter && this._limiter ? this._limiter : ctx.destination);
    this.outputGain.gain.setValueAtTime(volume, ctx.currentTime);
  }

  /**
   * 按单句台词播放切片列表
   * @param {number} lineIndex
   * @param {Array<string|Object>} chunks
   * @param {Object} [options]
   * @param {string | null} [options.msgId]
   * @param {((info?: { fetchDecodeMs: number | null }) => void) | null} [options.onStart] 首个切片进入排定播放时刻时触发一次
   * @param {boolean} [options.cacheResult] 是否将下载的音频写入持久化 Cache Storage
   * @param {number} [options.volume] 这一句的音量，不填用当前角色的
   * @returns {Promise<'ended'|'interrupted'|'failed'|'timeout'|'network'|'blocked'>}
   * `'timeout'` 与 `'network'` 表示这次没有播出声音，且还不能确定文件已损坏或丢失。
   */
  async playLine(lineIndex, chunks, { msgId = null, onStart = null, cacheResult = true, volume = this.getVolume?.() ?? 1 } = {}) {
    // 上一句的解码错误不能把后面单句的提示一起吞掉。
    this._reportedError = false;
    const chunkUrls = Array.isArray(chunks)
      ? new Set(chunks.map((c) => (typeof c === 'string' ? c : (c?.audio_url || c?.url || ''))).filter(Boolean))
      : new Set();
    if (this._linePlayState) {
      this.stopLine({ fadeMs: 0, keepPrefetch: chunkUrls });
    } else {
      this.cancelPrefetch(chunkUrls);
    }

    if (!Array.isArray(chunks) || chunks.length === 0) {
      return 'failed';
    }

    const ctx = this.ensureContext({ resumeIfSuspended: false });
    if (!ctx) return 'failed';
    this.setVolume(volume);
    try {
      if (typeof navigator !== 'undefined' && /** @type {any} */ (navigator).audioSession) /** @type {any} */ (navigator).audioSession.type = 'playback';
    } catch (_) {}
    const abortController = new AbortController();
    const lineGain = ctx.createGain();
    lineGain.gain.setValueAtTime(1.0, ctx.currentTime);
    lineGain.connect(/** @type {GainNode} */ (this.masterGain));

    let lineResolve;
    const linePromise = new Promise((resolve) => {
      lineResolve = resolve;
    });

    const self = this;
    /** @type {any} */
    const lineState = {
      lineIndex,
      msgId,
      abortController,
      lineGain,
      settled: false,
      startTimer: null,
      started: false,
      resumeAttempt: 0,
      resolve(outcome, { fadeMs = 0 } = {}) {
        if (lineState.settled) return;
        lineState.settled = true;
        clearTimeout(/** @type {any} */ (lineState.startTimer));
        abortController.abort();
        const sources = lineState.activeSources.splice(0);
        lineState.queue = [];
        const cleanup = () => {
          for (const { source, chunkGain } of sources) {
            source.onended = null;
            try { source.stop(); } catch (_) {}
            try { source.disconnect(); } catch (_) {}
            try { chunkGain.disconnect(); } catch (_) {}
          }
          try { lineGain.disconnect(); } catch (_) {}
        };
        if (fadeMs > 0 && sources.length) {
          const now = ctx.currentTime;
          try {
            lineGain.gain.cancelScheduledValues(now);
            lineGain.gain.setValueAtTime(lineGain.gain.value, now);
            lineGain.gain.linearRampToValueAtTime(0.0001, now + fadeMs / 1000);
          } catch (_) {}
          setTimeout(cleanup, fadeMs + 10);
        } else cleanup();
        if (self._linePlayState === lineState) {
          self._linePlayState = null;
        }
        lineResolve(outcome);
      },
      queue: [],
      activeSources: [],
      timeline: [],
      errors: [],
      playedCount: 0,
      totalChunks: chunks.length,
    };
    this._linePlayState = lineState;

    // Register ownership before the first await. A stop/session change must
    // cancel preparation even while the browser is waiting for an audio gesture.
    if (isContextHalted(ctx.state) && !this.isPaused) {
      // iOS will not wake audio while the screen is off or another app is in front, which is no
      // refusal: wait for the page to come back rather than skip the line and blame the browser.
      if (typeof document !== 'undefined' && document.hidden) {
        await waitUntilVisible(abortController.signal);
        if (lineState.settled) return linePromise;
      }
      try {
        await withAudioDeadline(() => ctx.resume(), { signal: abortController.signal, timeoutMs: 1500 });
      } catch (_) {}
      if (lineState.settled) return linePromise;
      if (/** @type {string} */ (ctx.state) !== 'running') {
        const halted = isContextHalted(ctx.state);
        lineState.resolve(halted ? 'blocked' : 'failed');
        if (halted) {
          this._reportError(new Error('浏览器尚未允许播放语音，请点「记录」，在这句旁边再点一次「语音」。文字聊天可继续使用。'));
        }
        return linePromise;
      }
    }

    for (let i = 0; i < chunks.length; i++) {
      const c = chunks[i];
      const url = typeof c === 'string' ? c : (c?.audio_url || c?.url || '');
      const sentence = typeof c === 'object' ? (c?.sentence || '') : '';
      const emotion = typeof c === 'object' ? (c?.emotion || '') : '';
      const blob = typeof c === 'object' ? (c?.blob || null) : null;
      lineState.queue.push({
        index: i,
        url,
        sentence,
        emotion,
        blob,
        status: 'fetching',
        audioBuffer: null,
        fetchDecodeMs: null,
      });
    }

    function checkCompletion() {
      if (lineState.settled) return;
      if (lineState.queue.length === 0 && lineState.activeSources.length === 0) {
        if (lineState.playedCount > 0) {
          lineState.resolve('ended');
        } else {
          lineState.resolve(loadFailureOutcome(lineState.errors));
        }
      }
    }

    function scheduleLineNext() {
      if (lineState.settled) return;

      const now = /** @type {AudioContext} */ (ctx).currentTime;
      if (self.nextStartTime <= now) {
        self.nextStartTime = now + self.currentBufferLeadSec;
      }

      while (lineState.queue.length > 0) {
        const head = lineState.queue[0];
        if (head.status === 'fetching') {
          break;
        }
        lineState.queue.shift();
        if (head.status === 'failed' || !head.audioBuffer) {
          continue;
        }

        const buffer = head.audioBuffer;
        head.audioBuffer = null;
        const startTime = self.nextStartTime;
        const duration = buffer.duration || 0;
        const fadeDur = Math.min(self.crossFadeMs, duration / 4);

        const source = /** @type {AudioContext} */ (ctx).createBufferSource();
        source.buffer = buffer;

        const chunkGain = /** @type {AudioContext} */ (ctx).createGain();
        chunkGain.gain.setValueAtTime(0.0001, startTime);
        chunkGain.gain.linearRampToValueAtTime(1.0, startTime + fadeDur);

        const fadeOutStart = Math.max(startTime + fadeDur, startTime + duration - fadeDur);
        chunkGain.gain.setValueAtTime(1.0, fadeOutStart);
        chunkGain.gain.linearRampToValueAtTime(0.0001, startTime + duration);

        source.connect(chunkGain);
        chunkGain.connect(lineGain);

        source.start(startTime);
        if (typeof onStart === 'function' && !lineState.started && lineState.startTimer === null) {
          const firstFetchDecodeMs = typeof head.fetchDecodeMs === 'number' && Number.isFinite(head.fetchDecodeMs)
            ? head.fetchDecodeMs : null;
          const notifyStart = () => {
            lineState.startTimer = null;
            if (lineState.settled || self._linePlayState !== lineState) return;
            // Browser timers keep advancing while an interrupted/suspended
            // AudioContext does not. Only its running clock can release text.
            const remainingMs = (startTime - /** @type {AudioContext} */ (ctx).currentTime) * 1000;
            if (/** @type {AudioContext} */ (ctx).state !== 'running' || self.isPaused || remainingMs > 0) {
              const delay = /** @type {AudioContext} */ (ctx).state === 'running' && !self.isPaused
                ? Math.max(10, Math.min(50, remainingMs)) : 50;
              lineState.startTimer = setTimeout(notifyStart, delay);
              return;
            }
            lineState.started = true;
            try { onStart({ fetchDecodeMs: firstFetchDecodeMs }); } catch (error) { console.error('Audio start notification failed:', error); }
          };
          lineState.startTimer = setTimeout(notifyStart, Math.max(0, (startTime - /** @type {AudioContext} */ (ctx).currentTime) * 1000));
        }
        self.nextStartTime = startTime + duration - (fadeDur / 2);

        const entry = { source, chunkGain, startTime, duration };
        lineState.activeSources.push(entry);
        lineState.timeline.push({ startTime, duration });
        lineState.playedCount++;

        source.onended = () => {
          lineState.activeSources = lineState.activeSources.filter((s) => s !== entry);
          try {
            source.disconnect();
            chunkGain.disconnect();
          } catch (_) {}
          checkCompletion();
        };
      }

      checkCompletion();
    }

    for (const item of [...lineState.queue]) {
      if (!item.url && !item.blob) {
        item.status = 'failed';
        scheduleLineNext();
        continue;
      }
      (async () => {
        try {
          if (!ctx) throw new Error('Web Audio not supported');
          const prefetched = (!item.blob && cacheResult && item.url)
            ? self._takePrefetchedBuffer(item.url, ctx)
            : null;
          let audioBuffer;
          let fetchDecodeMs;
          if (prefetched) {
            audioBuffer = prefetched;
            fetchDecodeMs = 0;
          } else {
            const loadStartMs = self.now();
            audioBuffer = await loadAudioBuffer(buffer => ctx.decodeAudioData(buffer), {
              url: item.url, blob: item.blob, cacheResult, signal: abortController.signal, timeoutMs: self.fetchTimeoutMs,
            });
            fetchDecodeMs = Math.max(0, Math.round(self.now() - loadStartMs));
          }

          if (lineState.settled) return;
          item.fetchDecodeMs = fetchDecodeMs;
          item.audioBuffer = audioBuffer;
          item.status = 'ready';
          scheduleLineNext();
        } catch (err) {
          if (lineState.settled) return;
          if (err.code === 'AUDIO_DECODE_FAILED') self._reportError(err);
          lineState.errors.push(err);
          item.status = 'failed';
          scheduleLineNext();
        }
      })();
    }

    return linePromise;
  }

  /**
   * 停止当前句的播放
   * @param {Object} [options]
   * @param {number} [options.fadeMs=40]
   * @param {boolean | Set<string>} [options.keepPrefetch=false]
   */
  stopLine({ fadeMs = 40, keepPrefetch = false } = {}) {
    if (keepPrefetch instanceof Set) {
      this.cancelPrefetch(keepPrefetch);
    } else if (!keepPrefetch) {
      this.cancelPrefetch();
    }
    const state = this._linePlayState;
    if (!state || state.settled) return;

    if (this.ctx) {
      this.nextStartTime = this.ctx.currentTime;
    }
    state.resolve('interrupted', { fadeMs });
  }

  /**
   * 停掉当前单句播放并重置暂停、排期与错误状态。
   * @param {number} [fadeMs=40]
   */
  interrupt(fadeMs = 40) {
    this.stopLine({ fadeMs });
    this._prefetchedBuffers.clear();
    this.isPaused = false;
    this._reportedError = false;
    this.nextStartTime = 0;
  }

  /**
   * iOS 的打断（Siri、闹钟、来电横幅等）结束后，页面一直可见时 WebKit 会把 AudioContext 留在
   * suspended，没有人再唤醒它，这句语音就停住了。这里限时唤醒一次；仍然不行就按 'blocked'
   * 结束这句，让文字显示出来、AUTO 继续。
   * @param {AudioContext} ctx
   */
  async _resumeHaltedLine(ctx) {
    const line = this._linePlayState;
    const hidden = () => typeof document !== 'undefined' && document.hidden;
    if (this.ctx !== ctx || ctx.state !== 'suspended' || this.isPaused || !line || line.settled || hidden()) return;
    const attempt = ++line.resumeAttempt;
    try {
      await withAudioDeadline(() => ctx.resume(), { signal: line.abortController.signal, timeoutMs: 1500 });
    } catch (_) {}
    if (this._linePlayState !== line || line.settled || line.resumeAttempt !== attempt || this.isPaused || hidden()) return;
    if (/** @type {string} */ (ctx.state) !== 'suspended') return;
    line.resolve('blocked');
    this._reportError(new Error('浏览器尚未允许播放语音，请点「记录」，在这句旁边再点一次「语音」。文字聊天可继续使用。'));
  }

  _reportError(error) {
    if (this._reportedError) return;
    this._reportedError = true;
    this.onError?.(error);
  }

  /**
   * 释放所有资源
   */
  async close() {
    if (typeof document !== 'undefined' && document.removeEventListener && this._onVisibilityChange) {
      document.removeEventListener('visibilitychange', this._onVisibilityChange);
      this._onVisibilityChange = null;
    }
    this.interrupt(10);
    if (this.ctx) {
      try {
        await this.ctx.close();
      } catch (_) {}
      this.ctx = null;
      this.masterGain = null;
      this.analyser = null;
      this.outputGain = null;
      this._limiter = null;
    }
  }
}

export const streamAudioController = new StreamAudioController();
export default streamAudioController;

// Vite HMR：模块热更新/失效时释放单例，移除 visibilitychange 监听避免重复注册与泄漏
if (import.meta.hot) {
  import.meta.hot.dispose(() => {
    streamAudioController.close().catch(() => {});
  });
}
