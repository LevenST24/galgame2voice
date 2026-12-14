// @ts-check
/**
 * line_player.js - DOM-free line state machine for the visual-novel (ADV) UI.
 */

import { countGraphemes, countAutoGraphemes } from './graphemes.js';

export const DEFAULT_SETTINGS = {
  revealMsPerGrapheme: 30,
  autoBaseMs: 1500,
  autoPerCharMs: 45,
  autoMode: 'voice-priority', // 'voice-priority' | 'normal'
  interruptVoice: true,
  voiceEnabled: true,
  reducedMotion: false,
  audioWaitMs: 1500,
  skipIntervalMs: 80,
  primary: 'zh', // 'zh' | 'ja'
};

/** How often a page of a voiced line checks whether the voice has reached the next page. */
const FOLLOW_POLL_MS = 100;

/** States where the stage is showing or about to show a line of the current turn. */
const PRESENTING_STATES = new Set(['waiting_line', 'waiting_audio', 'revealing', 'waiting_advance']);

/**
 * Creates a deterministic visual-novel line player state machine.
 *
 * @param {object} [params]
 * @param {any} [params.clock] { now(): number, setTimeout(fn, ms): id, clearTimeout(id) }
 * @param {any} [params.voice] { play(lineIndex, chunks): Promise<'ended'|'interrupted'|'failed'>, stop({ fadeMs }): void,
 *   progress?(): number|null } progress is the share of the playing line's voice already heard.
 * @param {object} [params.render] Render adapter (all methods optional)
 * @param {(line: object, primaryText: string) => string[]} [params.paginate] Split text into display pages
 * @param {object} [params.settings]
 * @returns {object} player
 */
export function createLinePlayer({
  clock,
  voice,
  render,
  paginate = (line, primaryText) => [primaryText],
  settings: initialSettings = {},
} = {}) {
  let settings = { ...DEFAULT_SETTINGS, ...initialSettings };

  // Core state
  let state = 'idle'; // 'idle' | 'waiting_line' | 'waiting_audio' | 'revealing' | 'waiting_advance' | 'input' | 'suspended' | 'error'
  let currentTurnId = null;
  let currentIndex = null;
  let page = 0;
  let pages = [];
  /** @type {number[]} */
  let pageCumulativeGraphemes = [];
  let totalPageGraphemes = 0;
  let lines = [];
  const lineAudio = new Map(); // index -> { status, chunks }
  let turnSettled = false;
  let isPlayerEditing = false;
  // The server said the reply text is final and only voice is still being made.
  let textDone = false;
  let voicePlaying = false;
  let voiceEnded = false;
  /** @type {false | 'manual' | 'auto'} who asked to advance once the voice ends */
  let pendingAdvance = false;
  let suspendedFrom = null;
  const pauseReasons = new Set();
  // The stage is voicing a replay of the current line itself (see replay()).
  let replaying = false;
  // The page on screen when the replay began, put back if the replay plays no sound.
  let replayFromPage = 0;
  // The current line's first voice arrived while an overlay held its shown text.
  let heldVoice = false;

  // Track play calls with unique token to avoid stale voice promise resolutions
  let playSequence = 0;
  let currentVoiceToken = null;
  /** @type {AbortController | null} */
  let prefetchController = null;
  /** @type {Set<string>} */
  const prefetchedUrls = new Set();

  let auto = false;
  let skip = false;
  let hidden = false;

  // Active timers managed through clock
  let revealTimerId = null;
  let audioWaitTimerId = null;
  let autoTimerId = null;
  let skipTimerId = null;
  let followTimerId = null;

  // Event listeners
  const listeners = new Map();

  function on(event, fn) {
    if (!listeners.has(event)) {
      listeners.set(event, new Set());
    }
    listeners.get(event).add(fn);
    return () => {
      listeners.get(event)?.delete(fn);
    };
  }

  function emit(event, ...args) {
    const set = listeners.get(event);
    if (!set) return;
    for (const fn of Array.from(set)) {
      try {
        fn(...args);
      } catch (err) {
        console.error(err);
      }
    }
  }

  function changeState(newState) {
    if (state === newState) return;
    if (newState === 'input' || newState === 'error') {
      auto = false; skip = false; clearAllTimers();
    }
    state = newState;
    render?.waitingForAudio?.(newState === 'waiting_audio');
    emit('state', newState);
  }

  function clearAllTimers() {
    if (revealTimerId !== null) {
      clock.clearTimeout(revealTimerId);
      revealTimerId = null;
    }
    if (audioWaitTimerId !== null) {
      clock.clearTimeout(audioWaitTimerId);
      audioWaitTimerId = null;
    }
    if (autoTimerId !== null) {
      clock.clearTimeout(autoTimerId);
      autoTimerId = null;
    }
    if (skipTimerId !== null) {
      clock.clearTimeout(skipTimerId);
      skipTimerId = null;
    }
    clearFollowTimer();
  }

  function clearFollowTimer() {
    if (followTimerId !== null) {
      clock.clearTimeout(followTimerId);
      followTimerId = null;
    }
  }

  function setPages(nextPages) {
    pages = nextPages;
    pageCumulativeGraphemes = new Array(pages.length);
    let cumulative = 0;
    for (let i = 0; i < pages.length; i++) {
      cumulative += countGraphemes(pages[i] ?? '');
      pageCumulativeGraphemes[i] = cumulative;
    }
    totalPageGraphemes = cumulative;
  }

  function getPagesForLine(line) {
    const primaryField = settings.primary || 'zh';
    const selected = line?.[primaryField] || '';
    const primaryText = selected.trim() ? selected : (line?.[primaryField === 'zh' ? 'ja' : 'zh'] || '');
    let result = paginate(line, primaryText);
    if (!Array.isArray(result) || result.length === 0) {
      result = [primaryText];
    }
    return result;
  }

  function isAudioPlayable(status, chunks) {
    return (status === 'ready' || status === 'failed') && Array.isArray(chunks) && chunks.length > 0;
  }

  function extractChunkUrls(chunks) {
    if (!Array.isArray(chunks)) return [];
    /** @type {string[]} */
    const urls = [];
    for (const c of chunks) {
      const u = typeof c === 'string' ? c : (c?.audio_url || c?.url || '');
      if (u) urls.push(u);
    }
    return urls;
  }

  function clearPrefetch() {
    if (prefetchController) {
      prefetchController.abort();
      prefetchController = null;
    }
    prefetchedUrls.clear();
    voice?.cancelPrefetch?.();
  }

  function maybePrefetchNextAudio() {
    const prefetchFn = typeof voice?.prefetchAudio === 'function'
      ? voice.prefetchAudio.bind(voice)
      : (typeof voice?.prefetch === 'function' ? voice.prefetch.bind(voice) : null);
    if (!prefetchFn || !settings.voiceEnabled || skip || hidden || isPlayerEditing) return;
    if (currentIndex === null) return;
    if (!voicePlaying && state !== 'revealing' && state !== 'waiting_advance') return;
    const nextAudio = lineAudio.get(currentIndex + 1);
    if (!nextAudio || nextAudio.status !== 'ready') return;
    const urls = extractChunkUrls(nextAudio.chunks);
    if (!urls.length) return;
    if (!prefetchController || prefetchController.signal.aborted) {
      prefetchController = new AbortController();
    }
    const { signal } = prefetchController;
    for (const url of urls) {
      if (prefetchedUrls.has(url)) continue;
      prefetchedUrls.add(url);
      try {
        Promise.resolve(prefetchFn(url, { signal })).catch(() => {});
      } catch (_) {}
    }
  }

  function playVoice(lineIndex, chunks, onStart) {
    playSequence++;
    const token = {
      turnId: currentTurnId,
      lineIndex,
      seq: playSequence,
    };
    currentVoiceToken = token;
    voicePlaying = true;
    voiceEnded = false;
    followVoice();
    maybePrefetchNextAudio();

    let playPromise;
    try {
      playPromise = Promise.resolve(voice?.play?.(lineIndex, chunks || [], { onStart: () => {
        if (currentVoiceToken === token) onStart?.();
      } }));
    } catch (err) {
      playPromise = Promise.reject(err);
    }
    playPromise
      .then((result) => {
        onVoiceEnd(token, result);
      })
      .catch(() => {
        onVoiceEnd(token, 'failed');
      });
  }

  // A line wider than the text window is split into pages, but its voice is one
  // recording. While it plays, turn to the next page once the voice has played
  // that page's share of the text, so nobody has to click to keep up with it.
  function followVoice() {
    clearFollowTimer();
    if (skip || hidden || page >= pages.length - 1) return;
    if (!voiceEnded && (!(voicePlaying || replaying) || typeof voice?.progress !== 'function')) return;
    followTimerId = clock.setTimeout(() => {
      followTimerId = null;
      if (skip || hidden || page >= pages.length - 1 || (!voicePlaying && !replaying && !voiceEnded)) return;
      const heard = voiceEnded ? 1 : voice.progress();
      const before = pageCumulativeGraphemes[page] ?? 0;
      const reached = typeof heard === 'number' && heard * totalPageGraphemes >= before;
      if (reached && replaying) showPage(page + 1);
      else if (reached && state === 'waiting_advance') advance();
      if (page >= pages.length - 1) voiceEnded = false;
      followVoice();
    }, FOLLOW_POLL_MS);
  }

  function onVoiceEnd(token, result) {
    if (
      !currentVoiceToken ||
      currentVoiceToken.turnId !== token.turnId ||
      currentVoiceToken.lineIndex !== token.lineIndex ||
      currentVoiceToken.seq !== token.seq
    ) {
      // Stale resolution from superseded or stopped playback
      return;
    }
    currentVoiceToken = null;
    voicePlaying = false;
    clearFollowTimer();

    // Download/decode or AudioContext activation can fail before playback starts.
    // Text must remain accessible even when there was no start notification.
    const wasWaitingAudio = state === 'waiting_audio';
    if (wasWaitingAudio) revealPage(page);

    if (pendingAdvance) {
      pendingAdvance = false;
      advance();
      return;
    }

    if (result === 'ended' && !hidden && !skip && settings.voiceEnabled && page < pages.length - 1) {
      voiceEnded = true;
      if (!wasWaitingAudio && state === 'waiting_advance') {
        advance();
      }
      if (page < pages.length - 1) {
        followVoice();
      } else {
        voiceEnded = false;
      }
    }

    if (auto && !hidden && state === 'waiting_advance' && autoTimerId === null
      && settings.autoMode === 'voice-priority') {
      startAutoTimer();
    }
  }

  function playAndReveal(index, chunks, pageIndex = 0) {
    // Only voice-priority holds the text until the sound starts. Reading mode
    // shows it as soon as playable audio is known, however long decoding takes.
    if (voice?.supportsStartNotification === true && settings.autoMode === 'voice-priority') {
      changeState('waiting_audio');
      playVoice(index, chunks, () => {
        if (state === 'waiting_audio') revealPage(pageIndex);
      });
    } else {
      playVoice(index, chunks);
      revealPage(pageIndex);
    }
  }

  function activateLine(index) {
    currentIndex = index;
    page = 0;
    heldVoice = false;
    voiceEnded = false;
    pendingAdvance = false;
    clearFollowTimer();
    const line = lines[index];
    setPages(getPagesForLine(line));

    const skipping = !!skip;
    const reducedMotion = !!settings.reducedMotion;

    render?.activate?.(line, { skipping, reducedMotion });
    emit('activate', line, { skipping, reducedMotion });

    if (skipping || !settings.voiceEnabled) {
      revealPage(0);
      return;
    }

    const audioInfo = lineAudio.get(index);
    if (audioInfo) {
      if (isAudioPlayable(audioInfo.status, audioInfo.chunks)) {
        playAndReveal(index, audioInfo.chunks);
      } else {
        // skipped, or failed without playable chunks: reveal immediately
        revealPage(0);
        maybePrefetchNextAudio();
      }
    } else {
      waitForAudio();
    }
  }

  function waitForAudio() {
    if (turnSettled) {
      revealPage(page);
      return;
    }
    changeState('waiting_audio');
    // A preview deadline is useful in reading mode, but breaks voice sync when
    // synthesis takes longer. Stream completion/failure bounds the synced wait;
    // manual advance and disabling voice always remain available.
    if (settings.autoMode !== 'voice-priority') {
      audioWaitTimerId = clock.setTimeout(() => {
        audioWaitTimerId = null;
        revealPage(page);
      }, settings.audioWaitMs);
    }
  }

  function revealPage(pageIndex) {
    page = pageIndex;
    const pageText = pages[pageIndex] ?? '';
    const pageCount = pages.length;
    if (pageIndex >= pageCount - 1) {
      voiceEnded = false;
      clearFollowTimer();
    }

    render?.glyph?.(false);

    if (skip) {
      changeState('waiting_advance');
      render?.reveal?.(pageText, { durationMs: 0, pageIndex, pageCount });
      render?.completeReveal?.();
      scheduleSkipAdvance();
      return;
    }

    const isInstant = settings.reducedMotion || settings.revealMsPerGrapheme === 0;
    const pageGraphemes = pageIndex < pageCumulativeGraphemes.length
      ? pageCumulativeGraphemes[pageIndex] - (pageIndex > 0 ? pageCumulativeGraphemes[pageIndex - 1] : 0)
      : countGraphemes(pageText);
    const durationMs = isInstant ? 0 : pageGraphemes * settings.revealMsPerGrapheme;

    if (durationMs === 0) {
      changeState('revealing');
      render?.reveal?.(pageText, { durationMs: 0, pageIndex, pageCount });
      render?.completeReveal?.();
      changeState('waiting_advance');
      onRevealComplete();
    } else {
      changeState('revealing');
      render?.reveal?.(pageText, { durationMs, pageIndex, pageCount });
      revealTimerId = clock.setTimeout(() => {
        revealTimerId = null;
        render?.completeReveal?.();
        changeState('waiting_advance');
        onRevealComplete();
      }, durationMs);
    }
  }

  function onRevealComplete() {
    if (revealTimerId !== null) {
      clock.clearTimeout(revealTimerId);
      revealTimerId = null;
    }
    if (!skip) {
      render?.glyph?.(true);
    }
    if (auto && !hidden && state !== 'suspended') {
      startAutoTimer();
    }
  }

  function startAutoTimer() {
    if (autoTimerId !== null) {
      clock.clearTimeout(autoTimerId);
      autoTimerId = null;
    }
    if (!auto || hidden || state === 'suspended' || state === 'error' || state === 'input') {
      return;
    }

    const isFinalPage = page === pages.length - 1;
    if (settings.autoMode === 'voice-priority' && voicePlaying
      && (isFinalPage || typeof voice?.progress === 'function')) {
      // In voice-priority mode the final page's delay starts after the voice
      // ends, and earlier pages turn when the voice reaches them (followVoice).
      return;
    }
    if (isFinalPage && settings.autoMode === 'voice-priority' && settings.voiceEnabled
      && !turnSettled && !lineAudio.has(currentIndex)) {
      // The text preview deadline is not an audio failure. Do not AUTO past a
      // sentence whose synthesis is still pending, discarding its late audio.
      return;
    }

    const pageText = pages[page] ?? '';
    const count = countAutoGraphemes(pageText);
    const D = Math.min(6000, Math.max(1200, settings.autoBaseMs + settings.autoPerCharMs * count));

    autoTimerId = clock.setTimeout(() => {
      autoTimerId = null;
      advance(true);
    }, D);
  }

  function scheduleSkipAdvance() {
    if (skipTimerId !== null) {
      clock.clearTimeout(skipTimerId);
      skipTimerId = null;
    }
    if (!skip) return;

    skipTimerId = clock.setTimeout(() => {
      skipTimerId = null;
      advance();
    }, settings.skipIntervalMs);
  }

  function moveToNextLine() {
    render?.glyph?.(false);
    const nextIndex = currentIndex + 1;
    if (lines[nextIndex]) {
      activateLine(nextIndex);
    } else {
      // Out of lines
      if (turnSettled) {
        if (skip) {
          skip = false;
          if (skipTimerId !== null) {
            clock.clearTimeout(skipTimerId);
            skipTimerId = null;
          }
        }
        changeState('input');
        render?.enterInput?.({ canSend: true });
        emit('input', { canSend: true });
      } else if (textDone) {
        enterVoiceTail();
      } else {
        changeState('waiting_line');
        render?.thinking?.(true);
      }
    }
  }

  // Every line is shown and no more text is coming, but the reply is not settled
  // because its last voice lines are still being made. Let the player write and
  // send right away (sending skips the remaining voice tail).
  function enterVoiceTail() {
    isPlayerEditing = true;
    render?.glyph?.(false);
    render?.thinking?.(false);
    changeState('input');
    render?.enterInput?.({ canSend: true, voicePending: true });
    emit('input', { canSend: true, voicePending: true });
  }

  function textComplete(turnId) {
    if (turnId !== currentTurnId || turnSettled || textDone) return;
    textDone = true;
    if (isPlayerEditing) {
      if (!pauseReasons.size) {
        render?.enterInput?.({ canSend: true, voicePending: true });
        emit('input', { canSend: true, voicePending: true });
      }
      return;
    }
    if (state !== 'waiting_line' || hidden || currentIndex === null) return;
    if (!lines[currentIndex + 1]) enterVoiceTail();
  }

  function advance(fromAuto = false) {
    if (state === 'error' || state === 'input' || state === 'idle' || state === 'suspended') {
      return;
    }

    if (state === 'waiting_line') {
      return;
    }

    if (state === 'waiting_audio') {
      if (audioWaitTimerId !== null) {
        clock.clearTimeout(audioWaitTimerId);
        audioWaitTimerId = null;
      }
      revealPage(0);
      return;
    }

    if (state === 'revealing') {
      if (revealTimerId !== null) {
        clock.clearTimeout(revealTimerId);
        revealTimerId = null;
      }
      render?.completeReveal?.();
      changeState('waiting_advance');
      onRevealComplete();
      return;
    }

    if (state === 'waiting_advance') {
      if (autoTimerId !== null) {
        clock.clearTimeout(autoTimerId);
        autoTimerId = null;
      }

      if (page < pages.length - 1) {
        revealPage(page + 1);
        return;
      }

      // Final page: moving to next line
      if (voicePlaying && !skip) {
        if (settings.interruptVoice) {
          currentVoiceToken = null;
          voicePlaying = false;
          const hasNextLine = Boolean(lines[currentIndex + 1]);
          voice?.stop?.(hasNextLine ? { fadeMs: 40, keepPrefetch: true } : { fadeMs: 40 });
        } else {
          pendingAdvance = pendingAdvance === 'manual' || !fromAuto ? 'manual' : 'auto';
          return;
        }
      }

      moveToNextLine();
    }
  }

  function setAuto(on) {
    const next = !!on;
    if (auto === next) return;
    auto = next;
    if (auto) {
      if (skip) {
        setSkip(false);
      }
      if (state === 'waiting_advance' && !hidden) {
        startAutoTimer();
      }
    } else {
      if (autoTimerId !== null) {
        clock.clearTimeout(autoTimerId);
        autoTimerId = null;
      }
      if (pendingAdvance === 'auto') pendingAdvance = false;
    }
  }

  function setSkip(on) {
    const next = !!on;
    if (skip === next || (next && hidden)) return;
    skip = next;
    if (skip) {
      if (auto) {
        setAuto(false);
      }
      voiceEnded = false;
      clearFollowTimer();
      clearPrefetch();
      if (voicePlaying) {
        currentVoiceToken = null;
        voicePlaying = false;
        voice?.stop?.({ fadeMs: 40 });
      }
      if (state === 'waiting_audio') {
        if (audioWaitTimerId !== null) {
          clock.clearTimeout(audioWaitTimerId);
          audioWaitTimerId = null;
        }
        revealPage(page);
      } else if (state === 'revealing') {
        if (revealTimerId !== null) {
          clock.clearTimeout(revealTimerId);
          revealTimerId = null;
        }
        render?.completeReveal?.();
        changeState('waiting_advance');
        scheduleSkipAdvance();
      } else if (state === 'waiting_advance') {
        scheduleSkipAdvance();
      }
    } else {
      if (skipTimerId !== null) {
        clock.clearTimeout(skipTimerId);
        skipTimerId = null;
      }
      if (state === 'waiting_advance') {
        render?.glyph?.(true);
        if (auto && !hidden) {
          startAutoTimer();
        }
      }
    }
  }

  function hide() {
    if (hidden) return;
    hidden = true;
    pendingAdvance = false;
    voiceEnded = false;
    clearFollowTimer();
    setSkip(false);
    if (autoTimerId !== null) {
      clock.clearTimeout(autoTimerId);
      autoTimerId = null;
    }
  }

  function unhide() {
    if (!hidden) return;
    hidden = false;
    if ((voicePlaying || replaying) && !skip && page < pages.length - 1) {
      followVoice();
    }
    if (state === 'waiting_line' && !hidden) {
      const nextIndex = currentIndex === null ? 0 : currentIndex + 1;
      if (lines[nextIndex]) {
        render?.thinking?.(false);
        activateLine(nextIndex);
      } else if (turnSettled) {
        render?.thinking?.(false);
        changeState('input');
        render?.enterInput?.({ canSend: true });
        emit('input', { canSend: true });
      } else if (textDone && currentIndex !== null) {
        enterVoiceTail();
      }
    } else if (auto && state === 'waiting_advance') {
      startAutoTimer();
    }
    maybePrefetchNextAudio();
  }

  function suspend(reason = 'default') {
    pauseReasons.add(reason);
    if (state === 'suspended') return;
    suspendedFrom = state;
    // Clearing pendingAdvance explicitly on suspend: after resume the user advances again
    pendingAdvance = false;
    voiceEnded = false;
    clearFollowTimer();
    if (skip) {
      setSkip(false);
    }
    if (autoTimerId !== null) {
      clock.clearTimeout(autoTimerId);
      autoTimerId = null;
    }
    if (voicePlaying) {
      currentVoiceToken = null;
      voicePlaying = false;
      voice?.stop?.({ fadeMs: 40 });
    }
    if (revealTimerId !== null) {
      clock.clearTimeout(revealTimerId);
      revealTimerId = null;
    }
    if (audioWaitTimerId !== null) {
      clock.clearTimeout(audioWaitTimerId);
      audioWaitTimerId = null;
    }
    changeState('suspended');
  }

  // The stage replays the current line's voice itself while the player stays suspended.
  // The line starts again from its first page and its pages follow that voice like the
  // first play; resume('replay') ends it.
  function replay() {
    if (!replaying) replayFromPage = page;
    suspend('replay');
    replaying = true;
    heldVoice = false;
    showPage(0);
    followVoice();
  }

  function showPage(pageIndex) {
    if (pageIndex === page) return;
    page = pageIndex;
    render?.reveal?.(pages[page] ?? '', { durationMs: 0, pageIndex: page, pageCount: pages.length });
  }

  function resume(reason = 'default', { ended = false, silent = false } = {}) {
    if (reason === 'replay' && replaying) {
      replaying = false;
      clearFollowTimer();
      // A replay heard to its end leaves the last page on screen, as the first play does.
      if (ended) showPage(pages.length - 1);
      // One that could not play at all (load failure, blocked audio) turned no page
      // with its voice: go back to the page the player was reading.
      else if (silent) showPage(Math.min(replayFromPage, pages.length - 1));
    }
    pauseReasons.delete(reason);
    if (pauseReasons.size) return;
    if (state !== 'suspended') return;
    const restoreTo = suspendedFrom;
    suspendedFrom = null;

    if (restoreTo === 'waiting_advance' || restoreTo === 'revealing') {
      changeState('waiting_advance');
      render?.completeReveal?.();
      render?.glyph?.(true);
      // Play a voice that arrived behind the overlay, as it would have played on screen.
      const audioInfo = heldVoice ? lineAudio.get(currentIndex) : null;
      heldVoice = false;
      if (audioInfo && isAudioPlayable(audioInfo.status, audioInfo.chunks)
        && !skip && settings.voiceEnabled && !voicePlaying) {
        playVoice(currentIndex, audioInfo.chunks);
      }
      if (auto && !hidden) {
        startAutoTimer();
      }
      maybePrefetchNextAudio();
    } else if (restoreTo === 'waiting_audio') {
      const audioInfo = lineAudio.get(currentIndex);
      if (!settings.voiceEnabled) {
        // Voice may have been disabled while the settings overlay was open.
        // Do not keep waiting for synthesis when the user returns to the line.
        revealPage(page);
      } else if (audioInfo) {
        if (isAudioPlayable(audioInfo.status, audioInfo.chunks)) {
          if (!skip && settings.voiceEnabled) {
            playAndReveal(currentIndex, audioInfo.chunks, page);
          } else revealPage(page);
        } else {
          revealPage(page);
        }
      } else {
        waitForAudio();
      }
    } else if (restoreTo === 'waiting_line') {
      // Re-evaluate line queue and settlement that may have arrived while suspended
      const nextIndex = currentIndex === null ? 0 : currentIndex + 1;
      if (hidden) {
        changeState('waiting_line');
        // Entering waiting_line hides the dots; put them back so unhiding shows the reply is coming.
        render?.thinking?.(true);
      } else if (lines[nextIndex]) {
        render?.thinking?.(false);
        activateLine(nextIndex);
      } else if (turnSettled) {
        render?.thinking?.(false);
        changeState('input');
        render?.enterInput?.({ canSend: true });
        emit('input', { canSend: true });
      } else if (textDone && currentIndex !== null) {
        enterVoiceTail();
      } else {
        changeState('waiting_line');
        render?.thinking?.(true);
      }
    } else {
      changeState(restoreTo || 'idle');
      if (restoreTo === 'input') {
        const canSend = Boolean(turnSettled || textDone);
        const voicePending = Boolean(textDone && !turnSettled);
        render?.enterInput?.({ canSend, voicePending });
        emit('input', voicePending ? { canSend, voicePending } : { canSend });
      }
    }
  }

  function beginPlayerEdit() {
    if (isPlayerEditing) return;
    isPlayerEditing = true;

    auto = false;
    skip = false;
    voiceEnded = false;
    pendingAdvance = false;
    clearAllTimers();
    clearPrefetch();

    if (voicePlaying) {
      currentVoiceToken = null;
      voicePlaying = false;
      voice?.stop?.({ fadeMs: 40 });
    }

    render?.completeReveal?.();
    render?.glyph?.(false);
    render?.thinking?.(false);

    const startLogIdx = currentIndex === null ? 0 : currentIndex + 1;
    for (let i = startLogIdx; i < lines.length; i++) {
      const l = lines[i];
      if (l) {
        render?.logOnly?.(l);
        emit('logged', l);
      }
    }

    changeState('input');
    const canSend = Boolean(turnSettled || textDone);
    const voicePending = Boolean(textDone && !turnSettled);
    render?.enterInput?.({ canSend, voicePending });
    emit('input', voicePending ? { canSend, voicePending } : { canSend });
  }

  function dismissError() {
    if (state !== 'error') return;
    changeState('input');
    render?.enterInput?.({ canSend: true });
    emit('input', { canSend: true });
  }

  function reset() {
    pauseReasons.clear();
    replaying = false;
    currentTurnId = null;
    currentVoiceToken = null;
    clearAllTimers();
    clearPrefetch();
    if (voicePlaying) {
      voicePlaying = false;
      voice?.stop?.({ fadeMs: 40 });
    }
    auto = false;
    skip = false;
    hidden = false;
    isPlayerEditing = false;
    textDone = false;
    turnSettled = false;
    voiceEnded = false;
    pendingAdvance = false;
    suspendedFrom = null;
    currentIndex = null;
    page = 0;
    setPages([]);
    lines = [];
    lineAudio.clear();

    render?.glyph?.(false);
    render?.thinking?.(false);
    changeState('idle');
  }

  function startTurn(turnId) {
    pauseReasons.clear();
    replaying = false;
    clearAllTimers();
    clearPrefetch();
    currentVoiceToken = null;
    if (voicePlaying) {
      voicePlaying = false;
      voice?.stop?.({ fadeMs: 40 });
    }
    currentTurnId = turnId;
    currentIndex = null;
    page = 0;
    setPages([]);
    lines = [];
    lineAudio.clear();
    turnSettled = false;
    isPlayerEditing = false;
    textDone = false;
    voiceEnded = false;
    pendingAdvance = false;
    suspendedFrom = null;

    render?.glyph?.(false);
    changeState('waiting_line');
    render?.thinking?.(true);
  }

  function pushLine(turnId, line) {
    if (turnId !== currentTurnId) return;
    if (line.index === 0 && lines.length > 0) {
      clearAllTimers();
      clearPrefetch();
      currentVoiceToken = null;
      if (voicePlaying) {
        voicePlaying = false;
        voice?.stop?.({ fadeMs: 40 });
      }
      currentIndex = null;
      page = 0;
      setPages([]);
      lines = [];
      lineAudio.clear();
      textDone = false;
      voiceEnded = false;
      pendingAdvance = false;
      if (!isPlayerEditing) {
        render?.glyph?.(false);
        if (state === 'suspended') {
          suspendedFrom = 'waiting_line';
        } else {
          changeState('waiting_line');
        }
      }
    }
    lines[line.index] = line;

    if (isPlayerEditing) {
      render?.logOnly?.(line);
      emit('logged', line);
      return;
    }

    if (state === 'waiting_line' && !hidden) {
      if (currentIndex === null && line.index === 0) {
        render?.thinking?.(false);
        activateLine(0);
      } else if (currentIndex !== null && line.index === currentIndex + 1) {
        render?.thinking?.(false);
        activateLine(currentIndex + 1);
      }
    }
  }

  function setLineAudio(turnId, index, { status, chunks }) {
    if (turnId !== currentTurnId) return;
    const chunkList = chunks || [];
    const firstArrival = !lineAudio.has(index);
    lineAudio.set(index, { status, chunks: chunkList });

    if (index === currentIndex) {
      const playable = isAudioPlayable(status, chunkList);
      if (state === 'waiting_audio') {
        if (audioWaitTimerId !== null) {
          clock.clearTimeout(audioWaitTimerId);
          audioWaitTimerId = null;
        }
        if (playable) {
          if (!skip && settings.voiceEnabled) {
            playAndReveal(index, chunkList);
          } else revealPage(0);
        } else {
          // skipped or failed without chunks
          revealPage(0);
        }
      } else {
        // Late audio while line is still current and on screen; never while
        // suspended under an overlay, typing in input mode, or in an error.
        const onScreen = state === 'revealing' || state === 'waiting_advance';
        if (onScreen && playable && !skip && settings.voiceEnabled && !voicePlaying) {
          playVoice(index, chunkList);
          if (auto && autoTimerId !== null && settings.autoMode === 'voice-priority'
            && (page === pages.length - 1 || typeof voice?.progress === 'function')) {
            clock.clearTimeout(autoTimerId);
            autoTimerId = null;
          }
        } else if (state === 'waiting_advance' && !playable && auto) {
          startAutoTimer();
        } else if (state === 'suspended' && firstArrival && playable
          && (suspendedFrom === 'waiting_advance' || suspendedFrom === 'revealing')) {
          heldVoice = true;
        }
      }
    } else if (currentIndex !== null && index === currentIndex + 1) {
      maybePrefetchNextAudio();
    }
  }

  function settle(turnId, result) {
    if (turnId !== currentTurnId) return;

    if (result.ok === true) {
      turnSettled = true;
      if (state === 'waiting_audio' && !voicePlaying) {
        if (audioWaitTimerId !== null) clock.clearTimeout(audioWaitTimerId);
        audioWaitTimerId = null;
        revealPage(page);
      }
      if (isPlayerEditing) {
        if (pauseReasons.size) {
          suspendedFrom = 'input';
          changeState('suspended');
        } else {
          render?.enterInput?.({ canSend: true });
          emit('input', { canSend: true });
        }
        return;
      }
      if (state === 'waiting_line') {
        render?.thinking?.(false);
        if (hidden) return;
        const nextIndex = currentIndex === null ? 0 : currentIndex + 1;
        if (lines[nextIndex]) {
          activateLine(nextIndex);
          return;
        }
        if (skip) {
          skip = false;
          if (skipTimerId !== null) {
            clock.clearTimeout(skipTimerId);
            skipTimerId = null;
          }
        }
        changeState('input');
        render?.enterInput?.({ canSend: true });
        emit('input', { canSend: true });
        return;
      }
      // Otherwise unread lines are still current; do not jump over them
      if (state === 'waiting_advance' && auto && autoTimerId === null) startAutoTimer();
    } else {
      turnSettled = true;
      voiceEnded = false;
      pendingAdvance = false;
      clearAllTimers();
      clearPrefetch();
      if (voicePlaying) {
        currentVoiceToken = null;
        voicePlaying = false;
        voice?.stop?.({ fadeMs: 40 });
      }
      if (skip) {
        skip = false;
      }
      render?.glyph?.(false);
      render?.thinking?.(false);

      if (result.kind === 'error') {
        if (pauseReasons.size) {
          suspendedFrom = 'error';
          changeState('suspended');
        } else changeState('error');
        render?.showError?.(result.error);
      } else if (result.kind === 'cancelled') {
        if (pauseReasons.size) {
          suspendedFrom = 'input';
          changeState('suspended');
        } else {
          changeState('input');
          render?.enterInput?.({ canSend: true });
          emit('input', { canSend: true });
        }
      }
    }
  }

  function setSettings(patch) {
    const previousVoice = settings.voiceEnabled;
    const previousMode = settings.autoMode;
    settings = { ...settings, ...patch };
    if (state === 'waiting_audio' && !voicePlaying && previousMode !== settings.autoMode) {
      if (audioWaitTimerId !== null) clock.clearTimeout(audioWaitTimerId);
      audioWaitTimerId = null;
      waitForAudio();
    }
    if (!settings.voiceEnabled) {
      voiceEnded = false;
      clearFollowTimer();
      clearPrefetch();
    }
    if (!settings.voiceEnabled && voicePlaying) {
      currentVoiceToken = null;
      voicePlaying = false;
      voice?.stop?.({ fadeMs: 40 });
      if (pendingAdvance && state === 'waiting_advance') {
        pendingAdvance = false;
        advance();
      }
    }
    if (!settings.voiceEnabled && state === 'waiting_audio') {
      if (audioWaitTimerId !== null) clock.clearTimeout(audioWaitTimerId);
      audioWaitTimerId = null;
      revealPage(page);
    }
    if (settings.reducedMotion && state === 'revealing') {
      if (revealTimerId !== null) {
        clock.clearTimeout(revealTimerId);
        revealTimerId = null;
      }
      render?.completeReveal?.();
      changeState('waiting_advance');
      onRevealComplete();
    }
    if (state === 'waiting_advance' && auto
      && (previousVoice !== settings.voiceEnabled || previousMode !== settings.autoMode)) startAutoTimer();
  }

  function repaginate() {
    if (currentIndex === null || !lines[currentIndex]) return null;
    const before = pages.join('');
    let offset = pages.slice(0, page).join('').length;
    const middle = offset + (pages[page]?.length ?? 0) / 2;
    setPages(getPagesForLine(lines[currentIndex]));
    const after = pages.join('');
    if (after !== before && before.length > 0) {
      // The other language is now primary, so a text offset of the old one points
      // elsewhere in this one. Both are paired to turn at the same points of the
      // line: open the page holding the middle of the old page at the same share.
      offset = middle / before.length * after.length;
    }
    let start = 0;
    page = pages.findIndex(text => { start += text.length; return start > offset; });
    if (page < 0) page = Math.max(0, pages.length - 1);
    if (page >= pages.length - 1) {
      voiceEnded = false;
      clearFollowTimer();
    } else if (voicePlaying || voiceEnded) {
      // A wider window can leave one page, a narrower one can need more.
      followVoice();
    }
    return pages;
  }

  function isPresenting() {
    return PRESENTING_STATES.has(state === 'suspended' ? suspendedFrom : state);
  }

  return {
    // Stream input
    startTurn,
    pushLine,
    setLineAudio,
    settle,
    textComplete,

    // User input
    advance,
    setAuto,
    setSkip,
    hide,
    unhide,
    suspend,
    resume,
    replay,
    beginPlayerEdit,
    dismissError,
    reset,
    repaginate,

    // Settings
    setSettings,

    // Introspection
    isPresenting,
    get state() { return state; },
    get currentIndex() { return currentIndex; },
    get page() { return page; },
    get auto() { return auto; },
    get skip() { return skip; },
    get hidden() { return hidden; },
    get settings() { return { ...settings }; },
    get canSend() { return turnSettled || textDone; },
    get inVoiceTail() { return textDone && !turnSettled; },

    // Subscription
    on,
  };
}
